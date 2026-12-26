import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PYTHON = [sys.executable, "-I", "-u", "-X", "utf8", "-m", "aenea_desktop"]


class DesktopRuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "очередь.sqlite"

    def invoke(self, command, *args, input_text=None, check=True):
        return subprocess.run(
            [*PYTHON, command, str(self.db), *args],
            input=input_text,
            encoding="utf-8",
            capture_output=True,
            timeout=10,
            check=check,
        )

    def request(self, *requests, demo=False):
        lines = [
            json.dumps(request, ensure_ascii=False) if isinstance(request, dict) else request
            for request in requests
        ]
        result = self.invoke(
            "serve", *(["--demo"] if demo else []), input_text="\n".join([*lines, ""])
        )
        ready, *responses = map(json.loads, result.stdout.splitlines())
        self.assertEqual(ready, {"ok": True, "data": None})
        self.assertEqual(len(responses), len(requests))
        return responses

    def test_demo_queue_history_and_decisions_survive_process_restart(self):
        self.invoke("seed-demo")
        [queue] = self.request({"op": "list_cases"}, demo=True)
        self.assertTrue(queue["data"]["demo"])
        direct, promoted, ordinary = queue["data"]["cases"]
        self.assertEqual(
            [case["priority"] for case in (direct, promoted, ordinary)],
            ["high", "high", "ordinary"],
        )
        self.assertEqual(promoted["group"], "Автоклуб Север")

        [card, reviewed, rejected] = self.request(
            {"op": "get_case", "case_id": promoted["id"]},
            {"op": "set_status", "case_id": promoted["id"], "status": "reviewed"},
            {"op": "set_status", "case_id": ordinary["id"], "status": "not_suitable"},
            demo=True,
        )
        self.assertIn("с выездом", card["data"]["decision"]["reason"])
        self.assertEqual([message["id"] for message in card["data"]["messages"]], ["1", "2", "3"])
        self.assertTrue(reviewed["ok"])
        self.assertTrue(rejected["ok"])

        collision = self.invoke("seed-demo", check=False)
        self.assertNotEqual(collision.returncode, 0)
        [after] = self.request({"op": "list_cases"}, demo=True)
        self.assertEqual(
            [case["status"] for case in after["data"]["cases"]], ["new", "reviewed", "not_suitable"]
        )

    def test_empty_queue_and_rejected_requests(self):
        self.invoke("init-empty")
        invalid, missing, status, empty = self.request(
            "{?",
            {"op": "get_case", "case_id": "1337"},
            {"op": "set_status", "case_id": "1", "status": "new"},
            {"op": "list_cases"},
        )
        self.assertFalse(invalid["ok"])
        self.assertEqual(missing["error"], "Кейс не найден.")
        self.assertFalse(status["ok"])
        self.assertEqual(empty["data"], {"demo": False, "cases": []})

    def test_missing_database_is_not_created(self):
        result = self.invoke("serve", input_text="", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertFalse(self.db.exists())

    def test_create_work_db_and_isolate_demo_db(self):
        result = self.invoke("serve", "--create-work-db", input_text='{"op":"list_cases"}\n')
        self.assertTrue(self.db.is_file())
        self.assertEqual(json.loads(result.stdout.splitlines()[1])["data"]["cases"], [])
        work_as_demo = self.invoke("serve", "--demo", input_text="", check=False)
        self.assertNotEqual(work_as_demo.returncode, 0)
        self.db.unlink()
        self.invoke("seed-demo")
        demo_as_work = self.invoke("serve", input_text="", check=False)
        self.assertNotEqual(demo_as_work.returncode, 0)
        [sources] = self.request({"op": "sources"}, demo=True)
        self.assertFalse(sources["ok"])
