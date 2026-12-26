import unittest

from evaluate import decode_label, summarize


class EvaluationTests(unittest.TestCase):
    def test_decode_requires_exact_schema_and_completed_response(self):
        self.assertEqual(
            decode_label(
                {"done": True, "done_reason": "stop", "message": {"content": '{"label":"matched"}'}}
            ),
            "matched",
        )
        for response in (
            {"done": True, "done_reason": "length", "message": {"content": '{"label":"matched"}'}},
            {
                "done": True,
                "done_reason": "stop",
                "message": {"content": '{"label":"matched","reason":"x"}'},
            },
            {"done": True, "done_reason": "stop", "message": {"content": '{"label":"other"}'}},
            {
                "done": True,
                "done_reason": "stop",
                "message": {"content": '```json\n{"label":"matched"}\n```'},
            },
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                decode_label(response)

    def test_errors_stay_in_accuracy_and_recall_denominators(self):
        rows = [
            {
                "expected": "matched",
                "predicted": "matched",
                "latency_seconds": 1.0,
                "category": "positive",
            },
            {
                "expected": "matched",
                "predicted": None,
                "latency_seconds": 3.0,
                "category": "positive",
            },
            {
                "expected": "unmatched",
                "predicted": "matched",
                "latency_seconds": 2.0,
                "category": "negative",
            },
            {
                "expected": "ambiguous",
                "predicted": "ambiguous",
                "latency_seconds": 4.0,
                "category": "ambiguous",
            },
        ]
        result = summarize(rows)
        self.assertEqual(result["accuracy"], 0.5)
        self.assertEqual(result["valid_json_rate"], 0.75)
        self.assertEqual(result["matched_precision"], 0.5)
        self.assertEqual(result["matched_recall"], 0.5)
        self.assertEqual(result["false_positive_matched"], 1)
        self.assertEqual(result["missed_matched"], 1)
        self.assertEqual(result["confusion"]["matched"]["error"], 1)
        self.assertEqual(result["latency_seconds"]["p50"], 2.5)

    def test_error_only_run_does_not_look_successful(self):
        result = summarize(
            [
                {
                    "expected": "matched",
                    "predicted": None,
                    "latency_seconds": 60.0,
                    "category": "positive",
                }
            ]
        )
        self.assertEqual(result["accuracy"], 0)
        self.assertEqual(result["matched_recall"], 0)
        self.assertIsNone(result["matched_precision"])
