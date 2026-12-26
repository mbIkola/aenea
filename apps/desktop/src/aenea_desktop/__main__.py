"""JSON Lines adapter for the existing Case Engine."""

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from aenea_auto_service.llm import ClassificationResult
from aenea_telegram.auto_case_engine import AutoCaseEngine, CaseStatus
from aenea_telegram.config import AppError
from aenea_telegram.inbox import InboxError, SQLiteInbox

from .demo import DEMO_GROUPS, seed
from .monitor import Monitor

OPERATOR_STATUSES = {CaseStatus.REVIEWED, CaseStatus.NOT_SUITABLE}


class NoClassifier:
    def classify(self, text: str, *, context: str | None = None) -> ClassificationResult:
        raise RuntimeError("Классификация в рабочем окне отключена.")


def view(case: dict, *, demo: bool, groups: dict) -> dict:
    group = case["chat_id"]
    title, channel = groups.get((case["source_account_id"], group), (None, None))
    original = None
    if channel:
        topic = case.get("topic_id")
        base = f"https://t.me/c/{channel}/{topic}" if topic else f"https://t.me/c/{channel}"
        original = f"{base}/{case['origin_message_id']}"
    fields = ("status", "priority", "text", "sent_at")
    result = {key: case[key] for key in fields}
    result.update(
        id=str(case["case_id"]),
        group=(DEMO_GROUPS.get(group) if demo else None) or title or f"Группа {group}",
        original=original,
        decision=case["decision"],
    )
    if "messages" in case:
        result["messages"] = [
            {
                "id": str(message["message_id"]),
                "sender": str(message["sender_id"]) if message["sender_id"] is not None else None,
                "text": message["text"],
                "sent_at": message["sent_at"],
            }
            for message in case["messages"]
        ]
    return result


def dispatch(
    engine: AutoCaseEngine, request: dict, *, demo: bool, monitor: Monitor | None
) -> object:
    operation = request.get("op")
    if operation in {"sources", "connect_telegram", "save_sources", "start_reader", "stop_reader"}:
        if monitor is None:
            raise AppError("Источники Telegram доступны в рабочем режиме.")
        if operation == "connect_telegram":
            monitor.launch(read=False)
        elif operation == "save_sources":
            monitor.save(request)
        elif operation == "start_reader":
            monitor.launch(read=True)
        elif operation == "stop_reader":
            monitor.stop()
        return monitor.status()
    groups = monitor.store.metadata() if monitor and operation != "set_status" else {}
    if operation == "list_cases":
        return {
            "demo": demo,
            "cases": [view(case, demo=demo, groups=groups) for case in engine.list_cases()],
        }
    if operation not in {"get_case", "set_status"}:
        raise ValueError("Неизвестная команда.")
    raw_id = request.get("case_id")
    if not isinstance(raw_id, str) or not raw_id.isascii() or not raw_id.isdecimal():
        raise ValueError("Некорректный номер кейса.")
    case_id = int(raw_id)
    if not 0 < case_id < 2**63:
        raise ValueError("Некорректный номер кейса.")
    if operation == "set_status":
        status = request.get("status")
        if not isinstance(status, str) or status not in OPERATOR_STATUSES:
            raise ValueError("Недопустимое решение оператора.")
        engine.set_status(case_id, CaseStatus(status))
        return None
    case = engine.get_case(case_id)
    if case is None:
        raise KeyError(case_id)
    return view(case, demo=demo, groups=groups)


async def serve(engine: AutoCaseEngine, *, demo: bool, monitor: Monitor | None) -> None:
    while line := await asyncio.to_thread(sys.stdin.readline):
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                raise ValueError("Ожидается команда JSON.")
            response = {"ok": True, "data": dispatch(engine, request, demo=demo, monitor=monitor)}
        except json.JSONDecodeError:
            response = {"ok": False, "error": "Некорректный JSON."}
        except KeyError:
            response = {"ok": False, "error": "Кейс не найден."}
        except (AppError, ValueError) as error:
            response = {"ok": False, "error": str(error)}
        except sqlite3.Error:
            response = {"ok": False, "error": "Ошибка SQLite. Проверьте доступ к базе."}
        print(json.dumps(response, ensure_ascii=False), flush=True)


async def run_queue(inbox: SQLiteInbox, *, demo: bool) -> None:
    monitor = None if demo else Monitor(inbox)
    print(json.dumps({"ok": True, "data": None}), flush=True)
    try:
        await serve(AutoCaseEngine(inbox, NoClassifier()), demo=demo, monitor=monitor)
    finally:
        if monitor is not None:
            await monitor.close()


def open_queue(path: Path, *, demo: bool, create: bool) -> int:
    try:
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        elif not path.is_file():
            raise FileNotFoundError("База очереди не найдена.")
        inbox = SQLiteInbox(path)
    except (OSError, InboxError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        print(
            json.dumps({"ok": False, "error": "Не удалось открыть совместимую базу SQLite."}),
            flush=True,
        )
        return 1
    with inbox:
        with inbox.transaction(immediate=False) as db:
            seeded_demo = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_demo'"
            ).fetchone()
            work = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_groups'"
            ).fetchone()
            # Also recognize the demo shipped before the mode marker existed.
            legacy_demo = db.execute(
                """SELECT 1 FROM messages WHERE source='telegram' AND source_account_id=1
                   AND chat_id IN (-10001, -10002) LIMIT 1"""
            ).fetchone()
        demo_data = bool(seeded_demo or legacy_demo)
        if demo != demo_data or (demo and work):
            print(
                json.dumps({"ok": False, "error": "База принадлежит другому режиму."}), flush=True
            )
            return 1
        asyncio.run(run_queue(inbox, demo=demo))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("serve", "seed-demo", "init-empty"))
    parser.add_argument("db", type=Path)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--create-work-db", action="store_true")
    args = parser.parse_args()
    if args.command == "serve":
        return open_queue(args.db, demo=args.demo, create=args.create_work_db and not args.demo)
    try:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        args.db.touch(exist_ok=False)
        try:
            with SQLiteInbox(args.db) as inbox:
                if args.command == "seed-demo":
                    asyncio.run(seed(inbox))
                    with inbox.transaction() as db:
                        db.execute("CREATE TABLE desktop_demo (marker INTEGER)")
        except BaseException:
            args.db.unlink()
            raise
    except FileExistsError:
        print("Файл базы уже существует.", file=sys.stderr)
        return 1
    except (OSError, InboxError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
