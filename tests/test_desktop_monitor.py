import asyncio
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aenea_auto_service.llm import ClassificationError, ErrorKind
from aenea_desktop.__main__ import NoClassifier, dispatch
from aenea_desktop.demo import DIRECT, FOLLOW_UP, PROBLEM, DemoClassifier
from aenea_desktop.monitor import Monitor
from aenea_desktop.telegram import Group, Telegram
from aenea_telegram.auto_case_engine import AutoCaseEngine
from aenea_telegram.config import AppError
from aenea_telegram.inbox import SQLiteInbox
from telethon.tl import types

ACCOUNT = 712
CHANNEL = 1234567890
FIRST = -1000000000000 - CHANNEL
SECOND = -1234
NOW = datetime(2026, 12, 26, tzinfo=UTC)


class FakeTelegram:
    account = ACCOUNT
    error = None

    def __init__(self):
        self.callback = None
        self.disconnected = None
        self.connections = []

    @asynccontextmanager
    async def connect(self, *, updates):
        self.connections.append(updates)
        if self.error is not None:
            raise self.error
        yield self

    async def catalog(self):
        return self.account, {
            FIRST: Group(FIRST, "Гаражи у моря", CHANNEL),
            SECOND: Group(SECOND, "Мастера у моста"),
        }

    def check(self):
        pass

    @asynccontextmanager
    async def subscribe(self, callback):
        self.callback = callback
        self.disconnected = asyncio.Event()
        try:
            yield self.disconnected.wait()
        finally:
            self.callback = None

    async def send(self, chat, msg_id, text, *, sender=822, group=True, reply=None):
        peer = types.PeerChannel(CHANNEL) if chat == FIRST else types.PeerChat(abs(chat))
        if chat > 0:
            peer = types.PeerUser(chat)
        message = types.Message(
            id=msg_id,
            peer_id=peer,
            from_id=types.PeerUser(sender),
            date=NOW,
            message=text,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=reply) if reply else None,
        )
        if self.callback:
            await self.callback(SimpleNamespace(chat_id=chat, is_group=group, message=message))


class FakeModel(DemoClassifier):
    def __init__(self):
        self.calls = []
        self.error = None
        self.release = None

    def classify(self, text, *, context=None):
        self.calls.append((text, context))
        if self.release:
            if not self.release.wait(timeout=5):
                raise RuntimeError("Test did not release the model")
        if self.error:
            raise self.error
        return super().classify(text, context=context)


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.inbox = SQLiteInbox(Path(directory.name) / "work.sqlite")
        self.addCleanup(self.inbox.close)
        self.telegram = FakeTelegram()
        self.model = FakeModel()
        self.monitor = self.new_monitor()
        self.engine = AutoCaseEngine(self.inbox, NoClassifier())

    def new_monitor(self):
        monitor = Monitor(
            self.inbox, connect=self.telegram.connect, classifier_factory=lambda config: self.model
        )
        self.addAsyncCleanup(monitor.close)
        return monitor

    def rpc(self, op, **fields):
        return dispatch(self.engine, {"op": op, **fields}, demo=False, monitor=self.monitor)

    async def until(self, condition):
        async with asyncio.timeout(3):
            while not (result := condition()):
                await asyncio.sleep(0.005)
            return result

    def save(self, groups, *, provider="ollama", model="qwen3.5:9b"):
        return self.rpc(
            "save_sources",
            account=str(self.monitor.account),
            groups={str(chat): llm for chat, llm in groups.items()},
            provider=provider,
            model=model,
        )

    async def connect(self):
        self.assertEqual(self.rpc("connect_telegram")["phase"], "connecting")
        await self.until(lambda: self.monitor.phase == "idle")

    async def start(self):
        self.assertEqual(self.rpc("start_reader")["phase"], "starting")
        await self.until(lambda: self.telegram.callback)

    def case(self):
        cases = self.rpc("list_cases")["cases"]
        return self.rpc("get_case", case_id=cases[0]["id"]) if cases else None

    def inbox_keys(self):
        with self.inbox.transaction(immediate=False) as db:
            return {
                tuple(row)
                for row in db.execute("SELECT source_account_id, chat_id, message_id FROM messages")
            }

    async def test_select_apply_and_restart_with_reply_and_case_queue(self):
        await self.connect()
        self.assertTrue(all(not row["selected"] for row in self.rpc("sources")["groups"]))
        with self.assertRaises(AppError):
            self.rpc("start_reader")
        with self.assertRaises(AppError):
            self.save({-999: True})
        with self.assertRaises(AppError):
            self.save({FIRST: True}, provider="", model="")
        self.save({FIRST: True, SECOND: False})
        await self.start()
        with self.assertRaises(AppError):
            self.rpc("start_reader")

        await self.telegram.send(19, 1, DIRECT, group=False)
        await self.telegram.send(FIRST, 99, DIRECT, group=False)
        await self.telegram.send(-777, 1, DIRECT)
        await self.telegram.send(SECOND, 1, PROBLEM)
        await self.telegram.send(FIRST, 1, PROBLEM)
        ordinary = await self.until(self.case)
        self.assertEqual(ordinary["priority"], "ordinary")
        self.assertEqual(ordinary["group"], "Гаражи у моря")
        self.assertEqual(ordinary["original"], f"https://t.me/c/{CHANNEL}/1")
        self.assertEqual(self.model.calls, [(PROBLEM, None)])
        self.assertEqual(self.inbox_keys(), {(ACCOUNT, FIRST, 1), (ACCOUNT, SECOND, 1)})

        await self.telegram.send(FIRST, 2, "Стартер крутит?", sender=823, reply=1)
        await self.until(lambda: len(self.case()["messages"]) == 2)
        self.assertEqual(self.model.calls, [(PROBLEM, None)])
        await self.telegram.send(FIRST, 3, FOLLOW_UP, reply=2)
        promoted = await self.until(
            lambda: self.case() if self.case()["priority"] == "high" else None
        )
        self.assertEqual(promoted["id"], ordinary["id"])
        self.assertEqual(self.model.calls, [(PROBLEM, None), (FOLLOW_UP, PROBLEM)])

        self.assertEqual(self.save({SECOND: False})["phase"], "running")
        await self.telegram.send(FIRST, 4, DIRECT)
        await self.telegram.send(SECOND, 2, DIRECT)
        self.assertNotIn((ACCOUNT, FIRST, 4), self.inbox_keys())
        self.assertIn((ACCOUNT, SECOND, 2), self.inbox_keys())
        self.assertEqual(self.rpc("stop_reader")["phase"], "stopping")
        await self.telegram.send(SECOND, 3, DIRECT)
        await self.until(lambda: self.monitor.phase == "idle")
        self.assertNotIn((ACCOUNT, SECOND, 3), self.inbox_keys())
        self.assertIsNone(self.telegram.callback)

        self.monitor = self.new_monitor()
        self.assertIsNone(self.rpc("sources")["account"])
        await self.connect()
        groups = {int(group["id"]): group for group in self.rpc("sources")["groups"]}
        self.assertTrue(groups[SECOND]["selected"])
        self.assertFalse(groups[SECOND]["llm"])
        self.assertFalse(groups[FIRST]["selected"])
        await self.start()
        self.save({FIRST: True})
        await self.telegram.send(FIRST, 3, FOLLOW_UP, reply=2)
        await self.telegram.send(FIRST, 4, DIRECT)
        await self.until(lambda: len(self.rpc("list_cases")["cases"]) == 2)
        self.assertEqual(self.model.calls, [(PROBLEM, None), (FOLLOW_UP, PROBLEM), (DIRECT, None)])
        self.assertEqual(self.telegram.connections, [False, True, False, True])

    async def test_authorization_disconnect_model_error_and_account_change(self):
        self.telegram.error = AppError("Сессия Telegram отозвана.")
        await self.connect()
        self.assertEqual(self.rpc("sources")["error"], "Сессия Telegram отозвана.")
        self.assertIsNone(self.rpc("sources")["account"])

        self.telegram.error = None
        await self.connect()
        self.save({FIRST: True})
        self.model.error = ClassificationError(ErrorKind.INVALID_RESPONSE)
        await self.start()
        await self.telegram.send(FIRST, 1, DIRECT)
        await self.until(lambda: self.rpc("sources")["model_errors"])
        self.assertEqual(self.rpc("sources")["phase"], "running")
        self.assertIsNone(self.case())
        self.assertIn("invalid_response", self.rpc("sources")["model_errors"][0])
        self.telegram.disconnected.set()
        await self.until(lambda: self.monitor.phase == "idle")
        self.assertIn("Соединение с Telegram прервано", self.rpc("sources")["error"])

        self.model.error = None
        await self.start()
        await self.until(self.case)
        self.assertEqual(self.model.calls, [(DIRECT, None), (DIRECT, None)])
        self.rpc("stop_reader")
        await self.until(lambda: self.monitor.phase == "idle")
        self.telegram.account = ACCOUNT + 1
        self.rpc("start_reader")
        await self.until(lambda: self.monitor.phase == "idle")
        self.assertIn("Аккаунт Telegram изменился", self.rpc("sources")["error"])
        self.assertTrue(all(not row["selected"] for row in self.rpc("sources")["groups"]))
        self.assertIsNone(self.telegram.callback)

    async def test_model_in_flight_does_not_block_revocation_or_stop(self):
        await self.connect()
        self.save({FIRST: True})
        self.model.release = threading.Event()
        try:
            await self.start()
            await self.telegram.send(FIRST, 1, DIRECT)
            await self.until(lambda: self.model.calls)
            self.save({FIRST: False})
            await self.telegram.send(FIRST, 2, DIRECT)
            self.rpc("stop_reader")
            await self.telegram.send(FIRST, 3, DIRECT)
            self.assertEqual(self.rpc("sources")["phase"], "stopping")
            self.assertEqual(self.inbox_keys(), {(ACCOUNT, FIRST, 1), (ACCOUNT, FIRST, 2)})
        finally:
            self.model.release.set()
        await self.until(lambda: self.monitor.phase == "idle")
        self.assertEqual(self.model.calls, [(DIRECT, None)])
        self.assertIsNotNone(self.case())

    async def test_openai_key_is_required_only_for_permitted_processing(self):
        await self.connect()
        with patch.dict("os.environ", {}, clear=True):
            self.save({FIRST: False}, provider="openai-compatible", model="example-model")
            with self.assertRaisesRegex(AppError, "OpenAI-профилем"):
                self.save({FIRST: True}, provider="openai-compatible", model="example-model")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "synthetic-test-only"}, clear=True):
            state = self.save({FIRST: True}, provider="openai-compatible", model="example-model")
        self.assertNotIn("synthetic-test-only", str(state))
        selection = next(row for row in state["groups"] if row["id"] == str(FIRST))
        self.assertTrue(selection["llm"])

    async def test_missing_profile_diagnostic(self):
        self.monitor = Monitor(self.inbox)
        self.addAsyncCleanup(self.monitor.close)
        with patch.dict("os.environ", {}, clear=True):
            await self.connect()
        self.assertIn("AENEA_DESKTOP_PASS_PROFILE", self.rpc("sources")["error"])


class TelegramCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_excludes_private_chats_broadcasts_and_left_groups(self):
        common = {"photo": types.ChatPhotoEmpty(), "date": NOW}
        dialogs = [
            (SECOND, types.Chat(abs(SECOND), "Basic", participants_count=2, version=1, **common)),
            (FIRST, types.Channel(CHANNEL, "Supergroup", megagroup=True, **common)),
            (-1000000000002, types.Channel(2, "Broadcast", broadcast=True, **common)),
            (-1000000000003, types.Channel(3, "Left", megagroup=True, left=True, **common)),
            (20, types.User(20, first_name="Private")),
        ]

        class Client:
            callback = None
            updates = False
            disconnected = asyncio.Future()

            def add_event_handler(self, callback, _event):
                self.callback = callback

            def remove_event_handler(self, callback):
                assert self.callback is callback
                self.callback = None

            async def set_receive_updates(self, receive_updates):
                assert self.callback is not None
                self.updates = receive_updates

            session = SimpleNamespace(save=lambda: "synthetic")

            async def get_me(self):
                return SimpleNamespace(id=ACCOUNT)

            async def iter_dialogs(self):
                for chat, entity in dialogs:
                    yield SimpleNamespace(id=chat, title="Title", entity=entity)

        client = Client()
        telegram = Telegram(client)
        account, groups = await telegram.catalog()
        async with telegram.subscribe(lambda _event: None) as disconnected:
            self.assertTrue(client.updates)
            self.assertIs(disconnected, client.disconnected)
        self.assertIsNone(client.callback)
        self.assertEqual(account, ACCOUNT)
        self.assertEqual(
            groups,
            {
                FIRST: Group(FIRST, "Title", CHANNEL),
                SECOND: Group(SECOND, "Title"),
            },
        )
