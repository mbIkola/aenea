import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aenea_contracts.delivery import TelegramDestination
from aenea_telegram.cli import main
from aenea_telegram.inbox import SQLiteInbox
from aenea_telegram.outbox import ReplyTool


class DeliveryCLITests(unittest.TestCase):
    def test_bound_tool_and_cli_dry_run_do_not_need_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with SQLiteInbox(path) as inbox:
                tool = ReplyTool(
                    inbox.outbox, "reply-1", "raid", TelegramDestination(42, "user", 77)
                )
                self.assertEqual(tool.request_reply("Ответ")["status"], "queued")
                self.assertEqual(tool.request_reply("Ответ")["status"], "queued")
                request = inbox.outbox.get("reply-1").action.to_dict()
            file = Path(tmp) / "request.json"
            file.write_text(json.dumps(request))
            for args in (
                ["outbox-enqueue", "--db", str(path), "--request-file", str(file)],
                ["outbox-show", "--db", str(path), "--action-id", "reply-1"],
                [
                    "outbox-run",
                    "--db",
                    str(path),
                    "--account-id",
                    "42",
                    "--scenario",
                    "raid",
                    "--peer-kind",
                    "user",
                    "--peer-id",
                    "77",
                ],
            ):
                output = io.StringIO()
                with (
                    patch("sys.argv", ["aenea-telegram", *args]),
                    contextlib.redirect_stdout(output),
                ):
                    with patch(
                        "aenea_telegram.cli.load_config", side_effect=AssertionError("no auth")
                    ):
                        main()
                self.assertNotIn("Ответ", output.getvalue())
            with SQLiteInbox(path) as inbox:
                self.assertEqual(inbox.outbox.get("reply-1").status, "pending")
                self.assertEqual(inbox.outbox.get("reply-1").attempts, 0)

    def test_enqueue_requires_known_v1_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "request.json"
            file.write_text('{"payload":{"type":"photo"}}')
            with patch(
                "sys.argv",
                [
                    "aenea-telegram",
                    "outbox-enqueue",
                    "--db",
                    str(Path(tmp) / "db"),
                    "--request-file",
                    str(file),
                ],
            ):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    main()

    def test_repeated_enqueue_reports_existing_terminal_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with SQLiteInbox(path) as inbox:
                tool = ReplyTool(inbox.outbox, "done", "raid", TelegramDestination(42, "user", 77))
                tool.request_reply("answer")
                command = inbox.outbox.get("done").action
                claimed = inbox.outbox.claim("done", now=0)
                inbox.outbox.finish(claimed, "sent", message_id=9)
            file = Path(tmp) / "request.json"
            file.write_text(json.dumps(command.to_dict()))
            output = io.StringIO()
            with (
                patch(
                    "sys.argv",
                    [
                        "aenea-telegram",
                        "outbox-enqueue",
                        "--db",
                        str(path),
                        "--request-file",
                        str(file),
                    ],
                ),
                contextlib.redirect_stdout(output),
            ):
                main()
            self.assertEqual(json.loads(output.getvalue())["status"], "sent")


class DeliveryClientConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cli_disables_both_rpc_retry_and_transport_replay(self):
        from types import SimpleNamespace

        from aenea_telegram.delivery_cli import _send_batch
        from aenea_telegram.writer import DeliveryScope
        from test_writer import FakeClient

        class Connected(FakeClient):
            async def connect(self):
                pass

            async def disconnect(self):
                pass

            async def is_user_authorized(self):
                return True

        with tempfile.TemporaryDirectory() as tmp, SQLiteInbox(Path(tmp) / "db") as inbox:
            with patch(
                "aenea_telegram.delivery_cli.TelegramClient", return_value=Connected()
            ) as make:
                await _send_batch(
                    inbox.outbox,
                    [],
                    DeliveryScope(42, "raid", "user", 77),
                    SimpleNamespace(session="", api_id=1, api_hash="unused"),
                    lambda x: None,
                )
            self.assertIs(make.call_args.kwargs["auto_reconnect"], False)
            self.assertEqual(make.call_args.kwargs["request_retries"], 0)
            self.assertEqual(make.call_args.kwargs["flood_sleep_threshold"], 0)
