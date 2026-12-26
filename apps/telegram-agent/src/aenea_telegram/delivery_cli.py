"""Explicit producer and bounded Writer commands. Dry-run never needs credentials."""

import asyncio
import json
import logging
from pathlib import Path

from aenea_contracts.delivery import SendText
from telethon import TelegramClient
from telethon.sessions import StringSession

from .config import AppError, load_config
from .inbox import SQLiteInbox
from .telegram_writer import TelegramWriter
from .writer import DeliveryScope, DeliveryWorker


def add_commands(commands) -> None:
    enqueue = commands.add_parser("outbox-enqueue", help="Сохранить JSON-команду текста offline")
    enqueue.add_argument("--db", type=Path, required=True)
    enqueue.add_argument("--request-file", type=Path, required=True)
    show = commands.add_parser("outbox-show", help="Показать статус без текста и адресата")
    show.add_argument("--db", type=Path, required=True)
    show.add_argument("--action-id", required=True)
    recover = commands.add_parser(
        "outbox-recover", help="После остановки worker: processing → uncertain"
    )
    recover.add_argument("--db", type=Path, required=True)
    recover.add_argument("--action-id", required=True)
    run = commands.add_parser("outbox-run", help="Один batch: dry-run или явная отправка --send")
    run.add_argument("--db", type=Path, required=True)
    run.add_argument("--account-id", type=int, required=True)
    run.add_argument("--scenario", required=True)
    run.add_argument("--peer-kind", choices=["user", "chat", "channel"], required=True)
    run.add_argument("--peer-id", type=int, required=True)
    run.add_argument("--thread-id", type=int)
    run.add_argument("--limit", type=int, default=100)
    run.add_argument("--send", action="store_true")


def handle(args, env, emit) -> None:
    if args.command == "outbox-enqueue":
        try:
            if args.request_file.stat().st_size > 65536:
                raise ValueError
            action = SendText.from_dict(json.loads(args.request_file.read_text()))
        except (OSError, ValueError, TypeError, UnicodeError):
            raise AppError("Некорректный JSON-файл команды текста v1.") from None
        with SQLiteInbox(args.db) as inbox:
            inserted = inbox.outbox.put(action)
            row = inbox.outbox.get(action.action_id)
            status = "queued" if row.status in ("pending", "retry_wait") else row.status
        emit({"action_id": action.action_id, "status": status, "inserted": inserted})
        return
    if not args.db.is_file():
        raise AppError("Требуется существующая SQLite Inbox/Outbox.")
    with SQLiteInbox(args.db) as inbox:
        if args.command == "outbox-show":
            row = inbox.outbox.get(args.action_id)
            if row is None:
                raise AppError("Действие не найдено.")
            emit(
                {
                    "action_id": row.action.action_id,
                    "status": row.status,
                    "attempts": row.attempts,
                    "next_attempt_at": row.next_attempt_at,
                    "message_id": row.message_id,
                    "error_code": row.error_code,
                }
            )
        elif args.command == "outbox-recover":
            emit(
                {
                    "action_id": args.action_id,
                    "changed": inbox.outbox.mark_uncertain(args.action_id),
                }
            )
        else:
            scope = DeliveryScope(
                args.account_id, args.scenario, args.peer_kind, args.peer_id, args.thread_id
            )
            rows = inbox.outbox.due(limit=args.limit, scope=scope, send=args.send)
            if not args.send:
                for row in rows:
                    emit({"action_id": row.action.action_id, "status": "dry_run"})
            elif rows:
                config = load_config(env, session_required=True)
                asyncio.run(_send_batch(inbox.outbox, rows, scope, config, emit))


async def _send_batch(outbox, rows, scope, config, emit) -> None:
    logger = logging.getLogger("aenea.telegram.writer.transport")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    logger.disabled = True
    session = StringSession(config.session)
    client = TelegramClient(
        session,
        config.api_id,
        config.api_hash,
        receive_updates=False,
        catch_up=False,
        request_retries=0,
        auto_reconnect=False,
        connection_retries=1,
        flood_sleep_threshold=0,
        base_logger=logger,
        raise_last_call_error=True,
    )
    try:
        async with asyncio.timeout(30):
            await client.connect()
            if not await client.is_user_authorized():
                raise AppError("Сессия Writer не авторизована. Автоматического входа нет.")
            writer = TelegramWriter(client, account_id=scope.account_id)
            await writer.prepare()
        worker = DeliveryWorker(outbox, writer, scope)
        statuses = []
        for row in rows:
            status = await worker.process(row.action.action_id, send=True)
            statuses.append(status)
            emit({"action_id": row.action.action_id, "status": status})
            if status in ("retry_wait", "uncertain", "failed"):
                break
        return statuses
    finally:
        await client.disconnect()
