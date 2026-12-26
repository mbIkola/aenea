import sqlite3
import tempfile
import unittest
from pathlib import Path

from aenea_contracts.delivery import SendText, TelegramDestination
from aenea_telegram.inbox import SCHEMA_VERSION, SQLiteInbox
from test_inbox import remove_case_tables


def action(action_id="reply-1", text="Ответ", **kwargs):
    return SendText(action_id, "raid", TelegramDestination(42, "channel", 123), text, **kwargs)


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "inbox.sqlite"
        self.inbox = SQLiteInbox(self.path)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lambda: self.inbox.close())

    def test_enqueue_commits_and_repeated_id_is_immutable(self):
        with self.inbox.transaction():
            self.assertTrue(self.inbox.outbox.enqueue(action()))
        self.assertFalse(self.inbox.outbox.put(action()))
        with self.assertRaises(ValueError):
            self.inbox.outbox.put(action(text="different"))
        row = self.inbox.outbox.get("reply-1")
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.action, action())
        self.assertNotEqual(row.random_id, 0)

    def test_rollback_state_and_send_together(self):
        with self.assertRaises(RuntimeError):
            with self.inbox.transaction() as tx:
                tx.execute("CREATE TABLE temporary_state (value INTEGER)")
                self.inbox.outbox.enqueue(action())
                raise RuntimeError("rollback")
        self.assertIsNone(self.inbox.outbox.get("reply-1"))
        with self.assertRaises(sqlite3.OperationalError):
            self.inbox._connection.execute("SELECT * FROM temporary_state")
        with self.assertRaises(RuntimeError):
            self.inbox.outbox.enqueue(action())

    def test_exclusive_claim_and_recovery_never_resend(self):
        self.inbox.outbox.put(action())
        with SQLiteInbox(self.path) as other:
            first = self.inbox.outbox.claim("reply-1", now=100)
            self.assertIsNotNone(first)
            self.assertIsNone(other.outbox.claim("reply-1", now=100))
            self.assertEqual(first.attempts, 1)
            self.assertTrue(other.outbox.mark_uncertain("reply-1"))
            self.assertIsNone(self.inbox.outbox.claim("reply-1", now=999))
            self.assertFalse(self.inbox.outbox.finish(first, "sent", message_id=9))

    def test_migrate_v2_preserves_messages_and_reopens(self):
        self.inbox.close()
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE outbox")
            remove_case_tables(db)
            db.execute("PRAGMA user_version=2")
        self.inbox = SQLiteInbox(self.path)
        self.addCleanup(self.inbox.close)
        self.assertEqual(
            self.inbox._connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
        )
        self.inbox.outbox.put(action())

    def test_migrate_v3_blocks_unknown_raidsl_origin_but_preserves_other_commands(self):
        raidsl_id = "raidsl:v1:42:-100123:5:0"
        self.inbox.outbox.put(action(raidsl_id))
        self.inbox.outbox.put(action("manual"))
        original = self.inbox.outbox.get(raidsl_id)
        self.inbox.close()
        with sqlite3.connect(self.path) as db:
            db.execute("DROP INDEX outbox_cooldown")
            db.execute("ALTER TABLE outbox DROP COLUMN dry_run_only")
            remove_case_tables(db)
            db.execute("PRAGMA user_version=3")
        self.inbox = SQLiteInbox(self.path)
        row = self.inbox.outbox.get(raidsl_id)
        self.assertEqual(row.random_id, original.random_id)
        self.assertEqual(row.action, original.action)
        self.assertTrue(row.dry_run_only)
        self.assertIsNone(self.inbox.outbox.claim(raidsl_id, now=100))
        self.assertEqual(
            [row.action.action_id for row in self.inbox.outbox.due(now=100, send=True, limit=1)],
            ["manual"],
        )

    def test_due_scope_is_filtered_before_limit(self):
        from aenea_telegram.writer import DeliveryScope

        self.inbox.outbox.put(action("first"))
        target = SendText("target", "raid", TelegramDestination(42, "user", 77), "reply")
        self.inbox.outbox.put(target)
        rows = self.inbox.outbox.due(now=100, limit=1, scope=DeliveryScope(42, "raid", "user", 77))
        self.assertEqual([row.action.action_id for row in rows], ["target"])

    def test_payload_and_destination_validation(self):
        for destination in (
            lambda: TelegramDestination(42, "channel", -100123),
            lambda: TelegramDestination(True, "user", 1),
            lambda: TelegramDestination(42, "user", 1, thread_id=2),
        ):
            with self.assertRaises(ValueError):
                destination()
        for text in ("", "😀" * 2049):
            with self.assertRaises(ValueError):
                action(text=text)
        with self.assertRaises(ValueError):
            SendText.from_dict({**action().to_dict(), "extra": 1})


class AtomicDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_migrate_v4_keeps_old_non_ready_replies_out_of_live_delivery(self):
        from test_inbox import message

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with SQLiteInbox(path) as inbox:
                for message_id, status in enumerate(
                    ("not_found", "needs_clarification", "ready"), 1
                ):
                    item = message(message_id=message_id)
                    await inbox.accept(item)
                    action_id = f"raidsl:v1:42:-100123:{message_id}:0"
                    inbox.record_dispatch(
                        item.key,
                        {"type": "raidsl_e2e", "status": status, "action_ids": [action_id]},
                        actions=(action(action_id),),
                    )
                remove_case_tables(inbox._connection)
                inbox._connection.execute("PRAGMA user_version=4")
            with SQLiteInbox(path) as inbox:
                self.assertEqual(len(inbox.outbox.due()), 3)
                self.assertEqual(
                    [row.action.action_id for row in inbox.outbox.due(send=True)],
                    ["raidsl:v1:42:-100123:3:0"],
                )

    async def test_dispatch_and_commands_commit_or_rollback_together(self):
        from test_inbox import message

        with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
            item = message()
            await inbox.accept(item)
            inbox.outbox.put(action("existing"))
            with self.assertRaises(ValueError):
                inbox.record_dispatch(
                    item.key,
                    {"handled": True},
                    actions=(
                        action("new"),
                        action("existing", text="conflict"),
                    ),
                )
            self.assertIsNone(inbox.outbox.get("new"))
            self.assertEqual(
                inbox._connection.execute("SELECT COUNT(*) FROM agent_dispatches").fetchone()[0], 0
            )
            self.assertTrue(
                inbox.record_dispatch(item.key, {"handled": True}, actions=(action("new"),))
            )
            self.assertFalse(
                inbox.record_dispatch(item.key, {"handled": True}, actions=(action("unexpected"),))
            )
            self.assertIsNone(inbox.outbox.get("unexpected"))
            self.assertEqual(inbox.outbox.get("new").status, "pending")
