import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aenea_auto_service.llm import LLMClassifier
from aenea_telegram.auto_case_engine import AutoCaseEngine, CaseStatus
from aenea_telegram.inbox import SCHEMA_VERSION, SQLiteInbox
from test_auto_service_llm import DECISION, OLLAMA, ollama_response
from test_inbox import message, remove_case_tables

PROBLEM = "Машина не заводится"
REPLY = "Кто может приехать и починить?"
DIRECT = "Кто возьмётся заменить сцепление?"
OTHER = "Продаю колёса"

ORDINARY = {
    **DECISION,
    "priority": "ordinary",
    "intent": "vehicle_problem",
    "language": "ru",
    "summary": "Машина не заводится.",
    "reason": "Автор описывает поломку.",
    "vehicle": None,
    "location": None,
}
HIGH = {
    **DECISION,
    "language": "ru",
    "vehicle": None,
    "location": None,
}
SKIP = {
    **ORDINARY,
    "priority": "skip",
    "intent": "other",
    "summary": "Продаёт колёса.",
    "reason": "Запроса на сервис нет.",
}


class CaseEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "inbox.sqlite"
        self.calls = []
        self.responses = {PROBLEM: ORDINARY, REPLY: SKIP, DIRECT: HIGH, OTHER: SKIP}
        self.hook = None
        self.inbox = SQLiteInbox(self.path)
        self.addCleanup(lambda: self.inbox.close())
        self.engine = AutoCaseEngine(self.inbox, LLMClassifier(OLLAMA, post=self.post))

    def post(self, request, timeout):
        content = json.loads(request.data)["messages"][1]["content"]
        payload = json.loads(content) if content.startswith("{") else {"current": content}
        self.calls.append(payload)
        if self.hook:
            self.hook()
        if payload == {"current": REPLY, "earlier": PROBLEM}:
            response = HIGH
        else:
            response = self.responses[payload["current"]]
        if isinstance(response, Exception):
            raise response
        return ollama_response(json.dumps(response))

    def reopen(self):
        self.inbox.close()
        self.inbox = SQLiteInbox(self.path)
        self.engine = AutoCaseEngine(self.inbox, LLMClassifier(OLLAMA, post=self.post))

    async def save(self, message_id, text, *, reply=None, **overrides):
        item = message(message_id=message_id, text=text, reply_to_message_id=reply, **overrides)
        return await self.inbox.accept(item)

    def process(self, *, account=11, chat=-10022, limit=100):
        return self.engine.process_batch(account, chat, limit=limit)

    async def test_open_queue_priority_and_silent_skip(self):
        await self.save(1, DIRECT)
        await self.save(2, PROBLEM)
        await self.save(3, OTHER)
        self.assertEqual([r["outcome"] for r in self.process()], ["opened", "opened", "skipped"])
        high, ordinary = self.engine.list_cases()
        self.assertEqual((high["priority"], ordinary["priority"]), ("high", "ordinary"))
        self.assertEqual(high["text"], DIRECT)
        self.assertEqual(high["decision"], HIGH)
        self.assertEqual(high["chat_id"], -10022)
        self.assertEqual(high["status"], CaseStatus.NEW)
        card = self.engine.get_case(high["case_id"])
        self.assertEqual(
            [(e["kind"], e["message_id"]) for e in card["events"]], [("high_priority", 1)]
        )
        self.assertEqual(self.engine.get_case(ordinary["case_id"])["events"], [])
        self.assertEqual(self.process(), [])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.inbox.outbox.due(), [])

    async def test_existing_reply_chain_promotes_once_and_keeps_operator_status(self):
        await self.save(1, PROBLEM)
        case_id = self.process()[0]["case_id"]
        self.engine.set_status(case_id, CaseStatus.REVIEWED)
        await self.save(2, "Стартер крутит?", reply=1, sender_id=93)
        self.assertEqual(self.process()[0]["outcome"], "linked")
        self.reopen()
        await self.save(3, REPLY, reply=2)
        await self.save(4, REPLY, reply=1)
        self.assertEqual([r["outcome"] for r in self.process()], ["promoted", "linked"])
        self.assertEqual(self.calls, [{"current": PROBLEM}, {"current": REPLY, "earlier": PROBLEM}])
        self.assertEqual((await self.save(3, REPLY, reply=2)).status, "duplicate")
        self.reopen()
        self.assertEqual(self.process(), [])
        [card] = self.engine.list_cases(status=CaseStatus.REVIEWED)
        self.assertEqual((card["case_id"], card["priority"]), (case_id, "high"))
        card = self.engine.get_case(case_id)
        self.assertEqual([row["message_id"] for row in card["messages"]], [1, 2, 3, 4])
        self.assertEqual(card["decision"], HIGH)
        self.assertEqual([e["kind"] for e in card["events"]], ["status_changed", "high_priority"])
        self.engine.set_status(case_id, CaseStatus.NOT_SUITABLE)
        self.engine.set_status(case_id, CaseStatus.NOT_SUITABLE)
        self.reopen()
        self.assertEqual(self.engine.list_cases(status=CaseStatus.REVIEWED), [])
        [card] = self.engine.list_cases(status=CaseStatus.NOT_SUITABLE)
        self.assertEqual(card["case_id"], case_id)
        self.assertEqual(
            [e["status"] for e in self.engine.get_case(case_id)["events"]],
            ["reviewed", None, "not_suitable"],
        )

    async def test_matching_is_strictly_local_and_does_not_use_author_or_topic(self):
        await self.save(1, PROBLEM)
        self.process()
        await self.save(2, DIRECT, reply=None)
        await self.save(3, REPLY, reply=1, reply_to_peer_id=-123)
        await self.save(2, REPLY, reply=1, chat_id=-123)
        await self.save(2, REPLY, reply=1, source_account_id=12)
        self.assertEqual([r["outcome"] for r in self.process()], ["opened", "skipped"])
        self.assertEqual(self.process(chat=-123)[0]["outcome"], "skipped")
        self.assertEqual(self.process(account=12)[0]["outcome"], "skipped")
        self.assertEqual(len(self.engine.list_cases()), 2)
        self.assertEqual([p for p in self.calls if "earlier" in p], [])

    async def test_model_failure_differs_from_skip_and_reply_waits_for_retry(self):
        self.responses[PROBLEM] = TimeoutError()
        await self.save(2, REPLY, reply=1)
        await self.save(1, PROBLEM)
        await self.save(3, OTHER)
        first, second = self.process()
        self.assertEqual((first["outcome"], first["error_kind"]), ("model_error", "timeout"))
        self.assertEqual((second["outcome"], second["error_kind"]), ("skipped", None))
        self.assertEqual(self.engine.list_cases(), [])
        self.reopen()
        self.responses[PROBLEM] = ORDINARY
        self.assertEqual([r["outcome"] for r in self.process()], ["opened", "promoted"])
        self.assertEqual(self.process(), [])
        self.assertEqual(len(self.engine.list_cases()), 1)

    async def test_alert_insert_failure_rolls_back_promotion_and_recovers(self):
        await self.save(1, PROBLEM)
        case_id = self.process()[0]["case_id"]
        await self.save(2, REPLY, reply=1)
        self.inbox._connection.execute(
            """CREATE TRIGGER fail_event BEFORE INSERT ON auto_case_events
               BEGIN SELECT RAISE(ABORT, 'event insert failed'); END"""
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "event insert failed"):
            self.process()
        self.reopen()
        card = self.engine.get_case(case_id)
        self.assertEqual(card["priority"], "ordinary")
        self.assertEqual(card["events"], [])
        self.assertEqual([row["message_id"] for row in card["messages"]], [1])
        self.inbox._connection.execute("DROP TRIGGER fail_event")
        self.assertEqual(self.process()[0]["outcome"], "promoted")
        self.assertEqual(self.process(), [])
        self.assertEqual(len(self.engine.get_case(case_id)["events"]), 1)

    async def test_overlapping_workers_commit_only_one_result_and_event(self):
        await self.save(1, DIRECT)
        with SQLiteInbox(self.path) as other:
            other_engine = AutoCaseEngine(other, LLMClassifier(OLLAMA, post=self.post))

            def finish_while_classifying():
                self.hook = None
                self.assertEqual(other_engine.process_batch(11, -10022)[0]["outcome"], "opened")

            self.hook = finish_while_classifying
            self.assertEqual(self.process(), [])
        [card] = self.engine.list_cases()
        self.assertEqual(len(self.engine.get_case(card["case_id"])["events"]), 1)

    async def test_batch_work_does_not_scale_with_completed_chat_history(self):
        with self.inbox.transaction() as db:
            db.execute("DROP TRIGGER IF EXISTS auto_case_enqueue")
            db.execute("DROP TABLE IF EXISTS auto_case_pending")
            db.execute(
                """WITH RECURSIVE history(id) AS (
                       VALUES (1) UNION ALL SELECT id+1 FROM history WHERE id<5000
                   )
                   INSERT INTO messages (source, source_account_id, chat_id, message_id, text,
                                         sent_at, received_at, metadata_version, metadata_json)
                   SELECT 'telegram', 11, -10022, id, ?, '', '', 1, '{}' FROM history""",
                (OTHER,),
            )
            db.execute(
                """INSERT INTO auto_service_results (source, source_account_id, chat_id,
                          message_id, outcome, processed_at)
                   SELECT source, source_account_id, chat_id, message_id, 'skipped', ''
                   FROM messages"""
            )
            db.execute("PRAGMA user_version=6")
        self.reopen()
        await self.save(5001, DIRECT)
        steps = 0

        def count_steps():
            nonlocal steps
            steps += 100
            return 0

        db = self.inbox._connection
        db.set_progress_handler(count_steps, 100)
        try:
            results = self.process()
        finally:
            db.set_progress_handler(None, 0)
        self.assertEqual([r["message_id"] for r in results], [5001])
        self.assertLess(steps, 5000)

    async def test_version_six_migration_preserves_retries_and_reply_dependencies(self):
        self.responses[PROBLEM] = TimeoutError()
        await self.save(1, PROBLEM)
        self.assertEqual(self.process()[0]["outcome"], "model_error")
        await self.save(2, REPLY, reply=1)
        await self.save(3, OTHER)
        with self.inbox.transaction() as db:
            db.execute("DROP TRIGGER auto_case_enqueue")
            db.execute("DROP TABLE auto_case_pending")
            db.execute("PRAGMA user_version=6")
        self.reopen()
        self.responses[PROBLEM] = ORDINARY
        results = self.process()
        self.assertEqual(
            [(r["message_id"], r["outcome"]) for r in results],
            [(3, "skipped"), (1, "opened"), (2, "promoted")],
        )
        self.assertEqual(self.process(), [])
        [case] = self.engine.list_cases()
        [event] = self.engine.get_case(case["case_id"])["events"]
        self.assertEqual((event["kind"], event["message_id"]), ("high_priority", 2))

    async def test_version_five_migration_preserves_saved_messages_and_dispatches(self):
        item = message(message_id=1, text=DIRECT)
        await self.inbox.accept(item)
        self.inbox.record_dispatch(item.key, {"old": True})
        with self.inbox.transaction() as db:
            remove_case_tables(db)
            db.execute("PRAGMA user_version=5")
        self.reopen()
        self.assertEqual(
            self.inbox._connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
        )
        self.assertEqual(self.inbox.pending_dispatches(11, -10022), [])
        self.assertEqual(self.process()[0]["outcome"], "opened")
