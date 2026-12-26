import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aenea_contracts.delivery import SendText, TelegramDestination
from aenea_telegram.inbox import SQLiteInbox
from aenea_telegram.telegram_writer import TelegramWriter
from aenea_telegram.writer import DeliveryScope, DeliveryWorker, PermanentFailure, RetryLater
from telethon import types


def command(key="a", **destination):
    return SendText(key, "raid", TelegramDestination(42, "channel", 123, **destination), "**text**")


class Transport:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def send(self, delivery):
        self.calls.append(delivery)
        if self.error:
            raise self.error
        return 99


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inbox = SQLiteInbox(Path(self.tmp.name) / "db")
        self.scope = DeliveryScope(42, "raid", "channel", 123)
        self.inbox.outbox.put(command())

    async def asyncTearDown(self):
        self.inbox.close()
        self.tmp.cleanup()

    async def test_dry_run_and_policy_never_call_transport_or_claim(self):
        transport = Transport()
        worker = DeliveryWorker(self.inbox.outbox, transport, self.scope)
        self.assertEqual(await worker.process("a"), "dry_run")
        denied = DeliveryWorker(
            self.inbox.outbox, transport, DeliveryScope(42, "other", "channel", 123)
        )
        self.assertEqual(await denied.process("a", send=True), "denied")
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.inbox.outbox.get("a").attempts, 0)

    async def test_success_is_not_repeated(self):
        transport = Transport()
        worker = DeliveryWorker(self.inbox.outbox, transport, self.scope)
        self.assertEqual(await worker.process("a", send=True), "sent")
        self.assertEqual(await worker.process("a", send=True), "skipped")
        row = self.inbox.outbox.get("a")
        self.assertEqual(row.message_id, 99)
        self.assertEqual(len(transport.calls), 1)

    async def test_retry_only_known_rejection_and_bounded_attempts(self):
        worker = DeliveryWorker(self.inbox.outbox, Transport(RetryLater(10)), self.scope)
        self.assertEqual(await worker.process("a", send=True, now=100), "retry_wait")
        self.assertEqual(await worker.process("a", send=True, now=101), "skipped")
        self.assertEqual(await worker.process("a", send=True, now=110), "retry_wait")
        self.assertEqual(await worker.process("a", send=True, now=120), "failed")
        self.assertEqual(self.inbox.outbox.get("a").attempts, 3)

    async def test_persisted_cooldown_blocks_same_peer_across_scopes_and_keeps_order(self):
        outbox = self.inbox.outbox
        outbox.put(command("part-2"))
        topic = SendText("topic", "other", TelegramDestination(42, "channel", 123, 3), "topic")
        outbox.put(topic)
        outbox.put(
            SendText("different-chat", "raid", TelegramDestination(42, "channel", 124), "ok")
        )
        outbox.put(
            SendText("different-account", "raid", TelegramDestination(43, "channel", 123), "ok")
        )
        topic_scope = DeliveryScope(42, "other", "channel", 123, 3)
        for now, status in ((100, "retry_wait"), (110, "failed")):
            worker = DeliveryWorker(outbox, Transport(RetryLater(10)), self.scope, max_attempts=2)
            self.assertEqual(await worker.process("a", send=True, now=now), status)
            with SQLiteInbox(self.inbox.path) as reopened:
                live_rows = reopened.outbox.due(now=now + 9, send=True)
                self.assertEqual(
                    [row.action.action_id for row in live_rows],
                    ["different-chat", "different-account"],
                )
                transport = Transport()
                topic_worker = DeliveryWorker(reopened.outbox, transport, topic_scope)
                self.assertEqual(
                    await topic_worker.process("topic", send=True, now=now + 9), "skipped"
                )
                self.assertEqual(transport.calls, [])
                due = reopened.outbox.due(now=now + 10, scope=self.scope, send=True)
                expected = ["a", "part-2"] if status == "retry_wait" else ["part-2"]
                self.assertEqual([row.action.action_id for row in due], expected)
                self.assertEqual(
                    [
                        row.action.action_id
                        for row in reopened.outbox.due(now=now + 10, scope=topic_scope, send=True)
                    ],
                    ["topic"],
                )

    async def test_timeout_cancellation_and_unknown_errors_are_uncertain(self):
        for index, error in enumerate(
            (TimeoutError(), OSError("private"), asyncio.CancelledError())
        ):
            key = str(index)
            self.inbox.outbox.put(command(key))
            worker = DeliveryWorker(self.inbox.outbox, Transport(error), self.scope)
            if isinstance(error, asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await worker.process(key, send=True)
            else:
                self.assertEqual(await worker.process(key, send=True), "uncertain")
            row = self.inbox.outbox.get(key)
            self.assertEqual(row.status, "uncertain")
            self.assertNotIn("private", row.error_code)

    async def test_scope_includes_topic(self):
        self.inbox.outbox.put(command("topic", thread_id=3))
        worker = DeliveryWorker(self.inbox.outbox, Transport(), self.scope)
        self.assertEqual(await worker.process("topic", send=True), "denied")


class FakeClient:
    def __init__(self, account=42):
        self._auto_reconnect = False
        self._request_retries = 0
        self.flood_sleep_threshold = 0
        self._sender = SimpleNamespace(_auto_reconnect=False)
        self.account = account
        self.requests = []

    async def get_me(self):
        return SimpleNamespace(id=self.account)

    async def get_input_entity(self, peer):
        self.peer = peer
        return types.InputPeerChannel(123, 456)

    async def get_entity(self, peer):
        return SimpleNamespace(forum=True)

    async def get_messages(self, peer, ids):
        return SimpleNamespace(
            id=ids,
            peer_id=types.PeerChannel(123),
            action=None,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=3, forum_topic=True),
        )

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(updates=[types.UpdateMessageID(77, request.random_id)])


class TelegramWriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_request_stable_random_id_plaintext_and_topic_reply(self):
        with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
            inbox.outbox.put(command(thread_id=3, reply_to_message_id=5))
            row = inbox.outbox.claim("a", now=100)
            client = FakeClient()
            writer = TelegramWriter(client, account_id=42)
            self.assertEqual(await writer.send(row), 77)
            request = client.requests[0]
            self.assertEqual(request.random_id, row.random_id)
            self.assertEqual(request.message, "**text**")
            self.assertEqual(request.entities, [])
            self.assertTrue(request.no_webpage)
            self.assertEqual(request.reply_to.reply_to_msg_id, 5)
            self.assertEqual(request.reply_to.top_msg_id, 3)

    async def test_wrong_account_never_sends(self):
        with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
            inbox.outbox.put(command())
            client = FakeClient(account=7)
            writer = TelegramWriter(client, account_id=42)
            with self.assertRaises(PermanentFailure):
                await writer.send(inbox.outbox.claim("a", now=0))
            self.assertEqual(client.requests, [])


class TelegramBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsafe_shared_client_cannot_send(self):
        with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
            inbox.outbox.put(command())
            client = FakeClient()
            client._auto_reconnect = True
            with self.assertRaises(PermanentFailure):
                await TelegramWriter(client, account_id=42).send(inbox.outbox.claim("a", now=0))
            self.assertEqual(client.requests, [])

    async def test_actual_reply_topic_must_match_destination(self):
        for topic in (None, 9):
            with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
                inbox.outbox.put(command(thread_id=topic, reply_to_message_id=5))
                client = FakeClient()
                with self.assertRaises(PermanentFailure):
                    await TelegramWriter(client, account_id=42).send(inbox.outbox.claim("a", now=0))
                self.assertEqual(client.requests, [])


class TelegramRPCOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_known_rejection_retry_and_uncertain_rpc(self):
        from telethon import errors

        for failure, expected in (
            (errors.FloodWaitError(request=None, capture=12), "retry_wait"),
            (errors.ChatWriteForbiddenError(request=None), "failed"),
            (errors.RandomIdDuplicateError(request=None), "uncertain"),
            (OSError("private transport details"), "uncertain"),
        ):
            with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
                inbox.outbox.put(command())

                class BrokenClient(FakeClient):
                    async def __call__(self, request, error=failure):
                        raise error

                worker = DeliveryWorker(
                    inbox.outbox,
                    TelegramWriter(BrokenClient(), account_id=42),
                    DeliveryScope(42, "raid", "channel", 123),
                )
                self.assertEqual(await worker.process("a", send=True, now=0), expected)

    async def test_bounded_worker_timeout_marks_uncertain(self):
        class Stalled:
            async def send(self, delivery):
                await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
            inbox.outbox.put(command())
            worker = DeliveryWorker(
                inbox.outbox, Stalled(), DeliveryScope(42, "raid", "channel", 123), timeout=0.01
            )
            self.assertEqual(await worker.process("a", send=True), "uncertain")
