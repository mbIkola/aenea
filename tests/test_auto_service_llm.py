import json
import unittest
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.request import Request

from aenea_auto_service import Priority
from aenea_auto_service.llm import (
    ClassificationError,
    ErrorKind,
    Intent,
    Language,
    LLMClassifier,
    ModelConfig,
    Provider,
    TokenUsage,
)
from evaluate_auto_service_llm import cost_per_1000, evaluate, load_examples, metrics

SOURCE = "My Focus won't start. Anyone in Leeds do call-outs?"
DECISION = {
    "priority": "high",
    "intent": "repair_request",
    "language": "en",
    "summary": "Автор ищет выездного мастера.",
    "reason": "Запрашивает выезд для ремонта.",
    "vehicle": "Focus",
    "location": "Leeds",
}
OLLAMA = ModelConfig(Provider.OLLAMA, "model:tag")
COMPATIBLE = ModelConfig(
    Provider.OPENAI_COMPATIBLE, "chosen-model", "https://api.example.invalid/v1/", "fixture-key"
)


def ollama_response(content: str, **overrides) -> bytes:
    return json.dumps(
        {
            "message": {"content": content},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 40,
            "eval_count": 20,
            **overrides,
        }
    ).encode()


def compatible_response(content: str | None, *, finish="stop", refusal=None) -> bytes:
    return json.dumps(
        {
            "choices": [
                {
                    "message": {"content": content, "refusal": refusal},
                    "finish_reason": finish,
                }
            ],
            "usage": {"prompt_tokens": 40, "completion_tokens": 20},
        }
    ).encode()


class ClassifierTests(unittest.TestCase):
    def test_provider_requests_and_validated_result(self):
        for config, envelope in ((OLLAMA, ollama_response), (COMPATIBLE, compatible_response)):
            with self.subTest(provider=config.provider):
                calls = []

                def post(request: Request, timeout: float, calls=calls, envelope=envelope) -> bytes:
                    calls.append((request, timeout))
                    return envelope(json.dumps(DECISION))

                result = LLMClassifier(config, post=post).classify(SOURCE)
                self.assertEqual(result.decision.priority, Priority.HIGH)
                self.assertEqual(result.decision.intent, Intent.REPAIR_REQUEST)
                self.assertEqual(result.decision.language, Language.EN)
                self.assertEqual(result.decision.vehicle, "Focus")
                self.assertEqual(result.decision.location, "Leeds")
                self.assertEqual(result.usage, TokenUsage(40, 20))
                [(request, timeout)] = calls
                self.assertEqual(timeout, 60)
                self.assertEqual(request.get_method(), "POST")
                payload = json.loads(request.data)
                self.assertEqual(payload["model"], config.model)
                self.assertEqual(payload["messages"][1], {"role": "user", "content": SOURCE})
                self.assertFalse(payload["stream"])
                if config.provider == Provider.OLLAMA:
                    self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
                    self.assertIsNone(request.get_header("Authorization"))
                    self.assertFalse(payload["think"])
                    schema = payload["format"]
                else:
                    self.assertEqual(
                        request.full_url, "https://api.example.invalid/v1/chat/completions"
                    )
                    self.assertEqual(request.get_header("Authorization"), "Bearer fixture-key")
                    self.assertNotIn("fixture-key", repr(config))
                    self.assertTrue(payload["response_format"]["json_schema"]["strict"])
                    schema = payload["response_format"]["json_schema"]["schema"]
                self.assertEqual(set(schema["required"]), set(DECISION))
                self.assertFalse(schema["additionalProperties"])

    def test_context_fields_are_grounded_in_current_or_earlier_message(self):
        def post(request, timeout):
            return ollama_response(json.dumps(DECISION))

        classifier = LLMClassifier(OLLAMA, post=post)
        current = "Anyone in Leeds do call-outs?"
        earlier = "My Focus won't start."
        self.assertEqual(classifier.classify(current, context=earlier).decision.vehicle, "Focus")
        with self.assertRaises(ClassificationError):
            classifier.classify(current, context="My Polo won't start.")

    def test_contract_and_source_validation(self):
        invalid = (
            "not JSON",
            "[]",
            json.dumps({**DECISION, "extra": "value"}),
            json.dumps({key: value for key, value in DECISION.items() if key != "location"}),
            json.dumps({**DECISION, "priority": "urgent"}),
            json.dumps({**DECISION, "priority": "ordinary"}),
            json.dumps({**DECISION, "intent": []}),
            json.dumps({**DECISION, "language": "English"}),
            json.dumps({**DECISION, "summary": "Looks good"}),
            json.dumps({**DECISION, "summary": "Автор пропонує ремонт."}),
            json.dumps({**DECISION, "reason": " "}),
            json.dumps({**DECISION, "vehicle": "Polo"}),
            json.dumps({**DECISION, "location": 15}),
            json.dumps(DECISION).replace('"priority":', '"priority":"skip","priority":'),
        )
        for content in invalid:
            with self.subTest(content=content):

                def post(request, timeout, content=content):
                    return ollama_response(content)

                with self.assertRaises(ClassificationError) as caught:
                    LLMClassifier(OLLAMA, post=post).classify(SOURCE)
                self.assertEqual(caught.exception.kind, ErrorKind.INVALID_RESPONSE)
                self.assertEqual(caught.exception.usage, TokenUsage(40, 20))

    def test_russian_description_can_cite_ukrainian_source(self):
        def post(request, timeout):
            return ollama_response(
                json.dumps(
                    {
                        **DECISION,
                        "summary": "Автор ищет сервис во Львове.",
                        "reason": "В сообщении указано «у Львові».",
                        "vehicle": None,
                        "location": "Львові",
                    }
                )
            )

        result = LLMClassifier(OLLAMA, post=post).classify("Хто замінить зчеплення у Львові?")
        self.assertEqual(result.decision.location, "Львові")

    def test_structured_skip_and_ordinary(self):
        for priority, intent in (("skip", "other"), ("ordinary", "advice")):
            with self.subTest(priority=priority):

                def post(request, timeout, priority=priority, intent=intent):
                    return ollama_response(
                        json.dumps(
                            {
                                **DECISION,
                                "priority": priority,
                                "intent": intent,
                                "vehicle": None,
                                "location": None,
                            }
                        )
                    )

                result = LLMClassifier(OLLAMA, post=post).classify("Синтетическое сообщение")
                self.assertEqual(result.decision.priority, priority)
                self.assertIsNone(result.decision.vehicle)
                self.assertIsNone(result.decision.location)

    def test_envelope_failure_categories(self):
        examples = (
            (OLLAMA, b"!", ErrorKind.INVALID_RESPONSE),
            (OLLAMA, ollama_response("{}", done_reason="length"), ErrorKind.INCOMPLETE),
            (COMPATIBLE, b'{"choices": []}', ErrorKind.INVALID_RESPONSE),
            (COMPATIBLE, compatible_response(None, refusal="some refusal"), ErrorKind.REFUSAL),
            (COMPATIBLE, compatible_response("{}", finish="length"), ErrorKind.INCOMPLETE),
        )
        for config, output, kind in examples:
            with self.subTest(provider=config.provider, kind=kind):

                def post(request, timeout, output=output):
                    return output

                with self.assertRaises(ClassificationError) as caught:
                    LLMClassifier(config, post=post).classify(SOURCE)
                self.assertEqual(caught.exception.kind, kind)
                self.assertNotIn("some refusal", str(caught.exception))

    def test_transport_errors_are_separate_and_do_not_include_bodies(self):
        examples = (
            (TimeoutError("private"), ErrorKind.TIMEOUT, None),
            (URLError(TimeoutError()), ErrorKind.TIMEOUT, None),
            (URLError("private"), ErrorKind.TRANSPORT, None),
            (
                HTTPError("https://api.example.invalid", 429, "private", {}, BytesIO(b"private")),
                ErrorKind.HTTP,
                429,
            ),
        )
        for failure, kind, status in examples:
            with self.subTest(kind=kind):

                def post(request, timeout, failure=failure):
                    raise failure

                with self.assertRaises(ClassificationError) as caught:
                    LLMClassifier(OLLAMA, post=post).classify(SOURCE)
                self.assertEqual(caught.exception.kind, kind)
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn("private", str(caught.exception))

    def test_explicit_provider_configuration(self):
        for args in (
            ("fallback", "test"),
            (Provider.OLLAMA, ""),
            (Provider.OLLAMA, "test:cloud"),
            (Provider.OLLAMA, "test", "https://api.example.invalid"),
            (Provider.OPENAI_COMPATIBLE, "test"),
            (Provider.OPENAI_COMPATIBLE, "test", "http://api.example.invalid"),
            (Provider.OPENAI_COMPATIBLE, "test", "https://user:pass@api.example.invalid"),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ModelConfig(*args)
        ModelConfig(Provider.OPENAI_COMPATIBLE, "test", "http://127.0.0.1:8080/v1")


class EvaluationTests(unittest.TestCase):
    def test_every_example_reaches_llm_even_on_regex_skip_or_model_error(self):
        examples = load_examples()
        self.assertEqual(len(examples), len({row["id"] for row in examples}))
        self.assertEqual({row["language"] for row in examples}, set(Language) - {Language.OTHER})
        seen = []

        def post(request, timeout):
            seen.append(json.loads(request.data)["messages"][1]["content"])
            return ollama_response("not JSON")

        rows = evaluate(examples, LLMClassifier(OLLAMA, post=post))
        self.assertEqual(seen, [row["text"] for row in examples])
        self.assertTrue(any(row["regex"]["priority"] == Priority.SKIP for row in rows))
        summary = metrics(rows, "llm")
        self.assertEqual(summary["errors"], {"invalid_response": len(examples)})
        self.assertEqual(summary["missed_high"], 0)
        self.assertEqual(
            summary["errored_high"], sum(row["expected"] == Priority.HIGH for row in examples)
        )
        self.assertEqual(summary["high_recall"], 0)
        self.assertIsNone(summary["high_precision"])

    def test_cost_requires_known_rates_and_usage_for_all_calls(self):
        row = {"llm": {"usage": {"input_tokens": 450, "output_tokens": 50}}}
        self.assertEqual(cost_per_1000([row], (2, 10))["usd_per_1000"], 1.4)
        self.assertIsNone(cost_per_1000([row], None)["usd_per_1000"])
        missing = {"llm": {"usage": None}}
        self.assertIsNone(cost_per_1000([row, missing], (2, 10))["usd_per_1000"])


if __name__ == "__main__":
    unittest.main()
