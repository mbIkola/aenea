import json
import unittest
from pathlib import Path

from aenea_auto_service import Decision, Priority, Reason, classify

_FIXTURES = Path(__file__).parent / "fixtures" / "auto-service"


class AutoServiceTests(unittest.TestCase):
    def test_development_examples(self):
        for line in (_FIXTURES / "development.jsonl").read_text(encoding="utf-8").splitlines():
            example = json.loads(line)
            with self.subTest(example=example["id"]):
                self.assertEqual(classify(example["text"]).priority, example["expected"])

    def test_reason_tracks_the_decisive_signal(self):
        cases = [
            ("Посоветуйте СТО", Priority.HIGH, Reason.SERVICE_SEARCH),
            ("Кто заменит колёса?", Priority.HIGH, Reason.REPAIR_REQUEST),
            ("Кто возьмётся заменить сцепление?", Priority.HIGH, Reason.REPAIR_REQUEST),
            ("Срочно! Машина не заводится!", Priority.ORDINARY, Reason.VEHICLE_PROBLEM),
            (
                "Anyone got an OBD2 scanner I could borrow?",
                Priority.ORDINARY,
                Reason.DIAGNOSTIC_ADVICE,
            ),
            ("Need a mechanic? We service all makes.", Priority.SKIP, Reason.ADVERTISEMENT),
            ("For sale: Polo, check engine light is on", Priority.SKIP, Reason.SALE),
            ("Машина не заводится. Нашёл мастера.", Priority.SKIP, Reason.RESOLVED),
            ("Мастера не ищу", Priority.SKIP, Reason.NEGATED),
            ("I don’t need a mechanic", Priority.SKIP, Reason.NEGATED),
            ("Срочно 🔥", Priority.SKIP, Reason.NO_SIGNAL),
            (" \n\t", Priority.SKIP, Reason.NO_SIGNAL),
        ]
        for text, priority, reason in cases:
            with self.subTest(text=text):
                self.assertEqual(classify(text), Decision(priority, reason))

    def test_request_can_follow_problem_or_be_negated(self):
        cases = [
            ("Машина не заводится. Кто может приехать и починить?", Priority.HIGH),
            ("Кто может починить?", Priority.SKIP),
            ("Мастера не ищу, машина не заводится.", Priority.ORDINARY),
            ("Машина не заводится. Ищу мастера.", Priority.HIGH),
            ("Машина не заводится. Уже нашёл мастера.", Priority.SKIP),
            ("Нашёл мастера. Теперь ищу автоэлектрика.", Priority.HIGH),
            ("I know a mechanic who could help you.", Priority.SKIP),
            ("I recommend a garage near the station.", Priority.SKIP),
            ("ПОСОВЕТУЙТЕ СТО", Priority.HIGH),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(classify(text).priority, expected)
