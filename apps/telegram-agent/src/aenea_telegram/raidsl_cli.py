"""Explicit single-scope scenario worker. No model call in Telegram callbacks."""

import asyncio
import time
from pathlib import Path

from aenea_raidsl.bootstrap import load_agent

from .config import AppError, load_config
from .delivery_cli import _send_batch
from .inbox import SQLiteInbox
from .raidsl_pipeline import RaidSLProcessor, group_scope


def add_command(commands):
    command = commands.add_parser(
        "raidsl-work", help="Inbox → реальный RaidSL → Outbox; --send для доставки"
    )
    command.add_argument("--db", type=Path, required=True)
    command.add_argument("--account-id", type=int, required=True)
    command.add_argument("--chat-id", type=int, required=True)
    command.add_argument("--sender-id", type=int, required=True)
    command.add_argument("--thread-id", type=int)
    command.add_argument("--allow-llm", action="store_true")
    command.add_argument("--send", action="store_true")
    command.add_argument("--once", action="store_true")
    command.add_argument("--limit", type=int, default=20)
    command.add_argument("--poll-seconds", type=float, default=1)


def handle(args, env, emit):
    if not args.allow_llm:
        raise AppError("Для обработки сообщений выбранного sender нужен явный --allow-llm.")
    if not args.db.is_file():
        raise AppError("Сначала создайте Inbox через watch без --route.")
    if not 1 <= args.limit <= 100 or not 0.2 <= args.poll_seconds <= 60:
        raise AppError("Допустимы limit=1..100 и poll-seconds=0.2..60.")
    if args.send and env.get("RAIDSL_CATALOG_BACKEND") != "cli":
        raise AppError("Для live E2E выберите реальный RAIDSL_CATALOG_BACKEND=cli.")
    scope = group_scope(args.account_id, args.chat_id, args.thread_id)
    agent = load_agent(env)
    with SQLiteInbox(args.db) as inbox:
        processor = RaidSLProcessor(inbox, agent, scope, sender_id=args.sender_id)
        asyncio.run(_work(inbox, processor, args, env, emit))


async def _work(inbox, processor, args, env, emit):
    scope = processor.scope
    while True:
        if args.send and processor._own_delivery_unsettled():
            raise AppError("Есть processing/uncertain доставка: проверьте Telegram и Outbox.")
        results = await processor.process_batch(limit=args.limit)
        for result in results:
            emit({"type": "raidsl_result", **result})
        rows = inbox.outbox.due(scope=scope)
        if args.send:
            if processor._own_delivery_unsettled():
                raise AppError(
                    "Есть processing/uncertain доставка: остановите worker и проверьте Telegram."
                )
            # Respect the scope's persisted rate limit, including after a restart.
            retry_at = inbox._connection.execute(
                """SELECT MAX(next_attempt_at) FROM outbox WHERE status='retry_wait'
                   AND json_extract(command_json,'$.destination.account_id')=?
                   AND json_extract(command_json,'$.destination.peer.kind')=?
                   AND json_extract(command_json,'$.destination.peer.id')=?""",
                (scope.account_id, scope.peer_kind, scope.peer_id),
            ).fetchone()[0]
            if rows and (retry_at is None or retry_at <= time.time()):
                cfg = load_config(env, session_required=True)
                statuses = await _send_batch(inbox.outbox, rows, scope, cfg, emit)
                if any(status in ("failed", "uncertain") for status in statuses):
                    raise AppError(
                        "Доставка остановлена: проверьте статус Outbox перед продолжением."
                    )
        elif results:
            for row in rows:
                emit({"type": "delivery", "action_id": row.action.action_id, "status": "dry_run"})
        if args.once:
            return
        await asyncio.sleep(args.poll_seconds)
