import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from aenea_raidsl.agent import RaidSLAgent, RaidSLRunError
from aenea_raidsl.catalog import load_fixture_services
from aenea_raidsl.catalog_cli import CatalogCLISettings, CatalogCLITools
from aenea_raidsl.config import load_model_config
from aenea_raidsl.reply import render_reply
from aenea_raidsl.runtime_tools import FixtureTools
from aenea_telegram.inbox import SQLiteInbox
from aenea_telegram.normalization import normalize_message
from aenea_telegram.raidsl_pipeline import RaidSLProcessor
from aenea_telegram.telegram_writer import TelegramWriter
from aenea_telegram.writer import DeliveryScope, DeliveryWorker
from agents import function_tool
from telethon import types
from test_raidsl_catalog_cli import recommendations
from test_raidsl_config import settings
from test_raidsl_runner import ScriptedModel, call, final
from test_raidsl_runner import script as fixture_script

CHAT = 5303412103
ACCOUNT = 42
SENDER = 77
STAMP = datetime(2026, 11, 28, tzinfo=UTC)


def tools_factory(**kwargs):
    data = recommendations()
    data["character"].update(
        character_id="raid:3560", canonical_name="Arbiter", names={"en": "Arbiter"}
    )
    pve = data["builds"][0]
    pve.update(label="General PVE")
    data["builds"].append({**pve, "build_id": "pvp-1", "mode": "pvp", "label": "Arena Lead"})
    data["warnings"] = []
    data["unvalidated_build_count"] = 0
    data["status"] = "available"
    for key, definition in data["masteries"].items():
        definition["name"] = f"Known mastery {key}"

    @function_tool
    async def get_character(character: str) -> str:
        return json.dumps({"schema_version": 1, "ok": True, "data": data["character"]})

    @function_tool
    async def search_characters(query: str = "", limit: int = 5, offset: int = 0) -> str:
        return json.dumps(
            {
                "schema_version": 1,
                "ok": True,
                "data": {
                    "items": [data["character"]],
                    "limit": limit,
                    "offset": offset,
                    "total": 1,
                },
            }
        )

    @function_tool
    async def get_masteries(
        character: str, mode: str = "all", include_unvalidated: bool = False
    ) -> str:
        # E2E must request all so a missing user mode cannot hide Arena.
        assert mode == "all"
        return json.dumps({"schema_version": 1, "ok": True, "data": data})

    return [get_character, search_characters, get_masteries]


def model(mode="all"):
    return ScriptedModel(
        [
            call("get_character", {"character": "Arbiter"}, "character"),
            call(
                "get_masteries",
                {"character": "raid:3560", "mode": "all", "include_unvalidated": False},
                "builds",
            ),
            final(
                character_id="raid:3560", build_id="pve-1" if mode != "pvp" else "pvp-1", mode=mode
            ),
        ]
    )


def agent(root):
    return RaidSLAgent(
        load_model_config(settings()),
        CatalogCLITools(
            CatalogCLISettings(root, root / "cli", root / "tools.py"), factory=tools_factory
        ),
    )


def incoming(message_id=5, text="Guys, can you share masteries for Arbiter", sender=SENDER):
    event = types.UpdateNewMessage(
        types.Message(
            id=message_id,
            peer_id=types.PeerChat(CHAT),
            from_id=types.PeerUser(sender),
            message=text,
            date=STAMP,
        ),
        pts=1,
        pts_count=1,
    )
    return normalize_message(
        event.message, source_account_id=ACCOUNT, chat_id=-CHAT, received_at=STAMP
    )


class FakeTelegram:
    _auto_reconnect = False
    _request_retries = 0
    flood_sleep_threshold = 0
    _sender = SimpleNamespace(_auto_reconnect=False)

    def __init__(self):
        self.requests = []

    async def get_me(self):
        return SimpleNamespace(id=ACCOUNT)

    async def get_input_entity(self, peer):
        return types.InputPeerChat(CHAT)

    async def get_messages(self, peer, ids):
        return types.Message(id=ids, peer_id=types.PeerChat(CHAT), date=STAMP, message="source")

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(
            updates=[types.UpdateMessageID(100 + len(self.requests), request.random_id)]
        )


class RaidSLE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "db"
        self.inbox = SQLiteInbox(self.path)
        self.scope = DeliveryScope(ACCOUNT, "raid", "chat", CHAT)

    async def asyncTearDown(self):
        self.inbox.close()
        self.tmp.cleanup()

    async def test_default_includes_both_modes_but_explicit_arena_only_arena(self):
        for mode, expected in (("all", ["pve-1", "pvp-1"]), ("pvp", ["pvp-1"])):
            draft = await agent(self.root).run("Arbiter masteries", model=model(mode))
            self.assertEqual([b.build_id for b in draft.builds], expected)
            text = "\n".join(render_reply(draft))
            self.assertIn("Arena Lead", text)
            self.assertEqual("General PVE" in text, mode == "all")
            self.assertIn("Known mastery 0", text)
            self.assertNotIn("file://", text)

    async def test_update_to_two_builds_to_writeback_and_restart_no_duplicates(self):
        await self.inbox.accept(incoming())
        scripted = model()
        processor = RaidSLProcessor(self.inbox, agent(self.root), self.scope, sender_id=SENDER)
        await processor.process_batch(model=scripted)
        rows = self.inbox.outbox.due(scope=self.scope)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].action.destination.reply_to_message_id, 5)
        self.assertIn("Arena Lead", rows[0].action.text)
        self.assertIn("General PVE", rows[0].action.text)
        transport = FakeTelegram()
        worker = DeliveryWorker(
            self.inbox.outbox, TelegramWriter(transport, account_id=ACCOUNT), self.scope
        )
        self.assertEqual(await worker.process(rows[0].action.action_id, send=True), "sent")
        self.assertEqual(transport.requests[0].reply_to.reply_to_msg_id, 5)
        self.inbox.close()
        self.inbox = SQLiteInbox(self.path)
        await self.inbox.accept(incoming())
        await RaidSLProcessor(
            self.inbox, agent(self.root), self.scope, sender_id=SENDER
        ).process_batch(model=ScriptedModel([]))
        self.assertEqual(self.inbox.outbox.due(scope=self.scope), [])
        self.assertEqual(len(transport.requests), 1)

    async def test_non_ready_outbox_replies_use_application_text(self):
        processor = RaidSLProcessor(self.inbox, agent(self.root), self.scope, sender_id=SENDER)
        for message_id, status, expected in (
            (5, "not_found", "Не удалось подобрать проверенный билд."),
            (6, "needs_clarification", "Уточните точное имя чемпиона"),
        ):
            with self.subTest(status=status):
                await self.inbox.accept(incoming(message_id=message_id))
                scripted = ScriptedModel(
                    [
                        final(
                            status=status,
                            character_id=None,
                            build_id=None,
                            reply="Example model text",
                        )
                    ]
                )
                [result] = await processor.process_batch(model=scripted)
                [action_id] = result["action_ids"]
                command = self.inbox.outbox.get(action_id).action
                self.assertEqual(result["status"], status)
                self.assertEqual(command.destination.reply_to_message_id, message_id)
                self.assertTrue(command.text.startswith(expected), command.text)
                self.assertNotIn("Example model text", command.text)

    async def test_wrong_sender_group_and_writer_output_do_not_reach_model(self):
        await self.inbox.accept(incoming(sender=99))
        await self.inbox.accept(replace(incoming(message_id=6), chat_id=-999))
        await RaidSLProcessor(
            self.inbox, agent(self.root), self.scope, sender_id=SENDER
        ).process_batch(model=ScriptedModel([]))
        self.assertEqual(self.inbox.outbox.due(), [])
        self.assertEqual(len(self.inbox.pending_dispatches(ACCOUNT, -999)), 1)

    async def test_other_sender_and_topic_remain_pending_before_batch_limit(self):
        await self.inbox.accept(incoming(message_id=1, sender=99))
        await self.inbox.accept(replace(incoming(message_id=2), topic_id=3))
        await self.inbox.accept(incoming())
        processor = RaidSLProcessor(self.inbox, agent(self.root), self.scope, sender_id=SENDER)
        results = await processor.process_batch(limit=1, model=model())
        self.assertEqual([r["message_id"] for r in results], [5])
        self.assertEqual(
            [m.message_id for m in self.inbox.pending_dispatches(ACCOUNT, -CHAT)], [1, 2]
        )

    async def test_primary_fields_describe_first_returned_build(self):
        scripted = model()
        scripted.outputs[-1] = final(character_id="raid:3560", build_id="pvp-1", mode="all")
        draft = await agent(self.root).run("Arbiter masteries", model=scripted)
        self.assertEqual(draft.build_id, draft.builds[0].build_id)
        self.assertEqual(draft.recommendation["build"]["build_id"], draft.build_id)

    async def test_model_failure_leaves_input_pending_and_no_partial_send(self):
        from aenea_raidsl.agent import RaidSLRunError

        class Broken(ScriptedModel):
            async def get_response(self, *args, **kwargs):
                raise RuntimeError("synthetic private payload")

        await self.inbox.accept(incoming())
        with self.assertRaises(RaidSLRunError):
            await RaidSLProcessor(
                self.inbox, agent(self.root), self.scope, sender_id=SENDER
            ).process_batch(model=Broken([]))
        self.assertEqual(len(self.inbox.pending_dispatches(ACCOUNT, -CHAT)), 1)
        self.assertEqual(self.inbox.outbox.due(), [])

    async def test_own_writeback_and_unknown_delivery_are_not_reclassified(self):
        from aenea_contracts.delivery import SendText, TelegramDestination

        action = SendText(
            "own",
            "raid",
            TelegramDestination(ACCOUNT, "chat", CHAT),
            "Guys, can you share masteries for Arbiter",
        )
        self.inbox.outbox.put(action)
        claimed = self.inbox.outbox.claim("own", now=0)
        self.inbox.outbox.finish(claimed, "sent", message_id=101)
        await self.inbox.accept(incoming(message_id=101, sender=ACCOUNT))
        processor = RaidSLProcessor(self.inbox, agent(self.root), self.scope, sender_id=ACCOUNT)
        results = await processor.process_batch(model=ScriptedModel([]))
        self.assertEqual(results[0]["status"], "own_writeback")
        self.inbox.outbox.put(replace(action, action_id="unknown"))
        claimed = self.inbox.outbox.claim("unknown", now=0)
        self.inbox.outbox.finish(claimed, "uncertain")
        await self.inbox.accept(incoming(message_id=102, sender=ACCOUNT))
        self.assertEqual(await processor.process_batch(model=ScriptedModel([])), [])
        self.assertEqual(len(self.inbox.pending_dispatches(ACCOUNT, -CHAT)), 1)

    async def test_utf16_reply_chunks_are_bounded_without_dropping_data(self):
        from aenea_raidsl.reply import split_text

        text = "😀 talents\n" * 1000
        chunks = split_text(text)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk.encode("utf-16-le")) // 2 <= 4000 for chunk in chunks))


class RaidSLE2ECLITests(unittest.TestCase):
    def test_worker_prints_known_raidsl_errors_and_hides_unexpected_errors(self):
        import contextlib
        import io
        from unittest.mock import patch

        from aenea_telegram.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "db"
            with SQLiteInbox(db):
                pass
            argv = [
                "aenea-telegram",
                "raidsl-work",
                "--db",
                str(db),
                "--account-id",
                "42",
                "--chat-id=-5303412103",
                "--sender-id",
                "77",
                "--allow-llm",
                "--once",
            ]
            with patch("sys.argv", argv):
                output = io.StringIO()
                with (
                    patch.dict("os.environ", settings("ollama", RAIDSL_MODEL=""), clear=True),
                    contextlib.redirect_stderr(output),
                    self.assertRaises(SystemExit) as raised,
                ):
                    main()
                self.assertEqual(raised.exception.code, 1)
                self.assertIn("Укажите RAIDSL_MODEL явно.", output.getvalue())

                for error, expected in (
                    (RaidSLRunError("RaidSL остановлен по общему таймауту запуска."), "таймауту"),
                    (RuntimeError("private error payload"), "Секреты скрыты."),
                ):
                    with self.subTest(error=type(error).__name__):
                        output = io.StringIO()
                        with (
                            patch("aenea_telegram.raidsl_cli.load_agent", return_value=None),
                            patch("aenea_telegram.raidsl_cli._work", side_effect=error),
                            contextlib.redirect_stderr(output),
                            self.assertRaises(SystemExit) as raised,
                        ):
                            main()
                        self.assertEqual(raised.exception.code, 1)
                        self.assertIn(expected, output.getvalue())
                        self.assertNotIn("private error payload", output.getvalue())

    def test_explicit_cli_gate_before_loading_model_or_credentials(self):
        import contextlib
        import io
        from unittest.mock import patch

        from aenea_telegram.cli import main

        output = io.StringIO()
        with (
            patch(
                "sys.argv",
                [
                    "aenea-telegram",
                    "raidsl-work",
                    "--db",
                    "unused",
                    "--account-id",
                    "42",
                    "--chat-id=-5303412103",
                    "--sender-id",
                    "77",
                ],
            ),
            patch("aenea_telegram.raidsl_cli.load_agent") as load,
            contextlib.redirect_stderr(output),
            self.assertRaises(SystemExit),
        ):
            main()
        load.assert_not_called()
        self.assertIn("--allow-llm", output.getvalue())

    def test_cli_switch_from_fixture_dry_run_to_live_sends_only_catalog_reply(self):
        import asyncio
        import contextlib
        import io
        from unittest.mock import patch

        from aenea_telegram.cli import main
        from aenea_telegram.config import load_config
        from test_telegram import environment

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "db"
            with SQLiteInbox(path) as inbox:
                asyncio.run(inbox.accept(incoming(text="Can you share masteries for Alure")))
            argv = [
                "aenea-telegram",
                "raidsl-work",
                "--db",
                str(path),
                "--account-id",
                "42",
                "--chat-id=-5303412103",
                "--sender-id",
                "77",
                "--allow-llm",
                "--once",
            ]
            sdk_agent = agent(root)
            fixture_agent = RaidSLAgent(
                load_model_config(settings()), FixtureTools(*load_fixture_services())
            )

            class BoundModel:
                def __init__(self, agent, scripted):
                    self.agent, self.scripted = agent, scripted

                async def run(self, question, **kwargs):
                    return await self.agent.run(question, model=self.scripted)

            class ConnectedTelegram(FakeTelegram):
                async def connect(self):
                    pass

                async def disconnect(self):
                    pass

                async def is_user_authorized(self):
                    return True

            network = ConnectedTelegram()
            output = io.StringIO()
            cfg = load_config(environment(), session_required=True)
            with (
                patch("sys.argv", argv),
                patch.dict("os.environ", {"RAIDSL_CATALOG_BACKEND": "fixture"}),
                patch(
                    "aenea_telegram.raidsl_cli.load_agent",
                    return_value=BoundModel(fixture_agent, ScriptedModel(fixture_script())),
                ),
                contextlib.redirect_stdout(output),
            ):
                main()
            with SQLiteInbox(path) as inbox:
                [fixture] = inbox.outbox.due()
                self.assertIn("TEST FIXTURE", fixture.action.text)
                self.assertTrue(fixture.dry_run_only)
                asyncio.run(inbox.accept(incoming(message_id=6)))
            with (
                patch("sys.argv", [*argv, "--send"]),
                patch.dict("os.environ", {"RAIDSL_CATALOG_BACKEND": "cli"}),
                patch(
                    "aenea_telegram.raidsl_cli.load_agent",
                    return_value=BoundModel(sdk_agent, model()),
                ),
                patch("aenea_telegram.raidsl_cli.load_config", return_value=cfg),
                patch("aenea_telegram.delivery_cli.TelegramClient", return_value=network),
                contextlib.redirect_stdout(output),
            ):
                main()
            self.assertEqual(len(network.requests), 1)
            self.assertEqual(network.requests[0].reply_to.reply_to_msg_id, 6)
            self.assertIn("Arena Lead", network.requests[0].message)
            self.assertIn("General PVE", network.requests[0].message)
            self.assertIn('"status": "sent"', output.getvalue())
            with SQLiteInbox(path) as inbox:
                self.assertEqual(inbox.outbox.get(fixture.action.action_id).attempts, 0)
