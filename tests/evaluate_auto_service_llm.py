"""Сравнение на одной отложенной синтетической выборке. По умолчанию только regex."""

import argparse
import json
import math
import os
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from statistics import median
from time import perf_counter

from aenea_auto_service import Priority, classify
from aenea_auto_service.llm import (
    ClassificationError,
    Language,
    LLMClassifier,
    ModelConfig,
    Provider,
)

HOLDOUT = Path(__file__).parent / "fixtures" / "auto-service" / "llm-holdout.jsonl"


def load_examples() -> list[dict]:
    return [json.loads(line) for line in HOLDOUT.read_text(encoding="utf-8").splitlines()]


def evaluate(examples: list[dict], classifier: LLMClassifier | None) -> list[dict]:
    rows = []
    for example in examples:
        row = {**example}
        start = perf_counter()
        baseline = classify(example["text"])
        row["regex"] = {**asdict(baseline), "latency_ms": (perf_counter() - start) * 1000}
        if classifier is not None:
            start = perf_counter()
            try:
                result = classifier.classify(example["text"])
            except ClassificationError as error:
                usage = error.usage
                prediction = {"error": error.kind, "status": error.status}
            else:
                usage = result.usage
                prediction = asdict(result.decision)
            row["llm"] = {
                **prediction,
                "usage": asdict(usage) if usage is not None else None,
                "latency_ms": (perf_counter() - start) * 1000,
            }
        rows.append(row)
    return rows


def metrics(rows: list[dict], method: str) -> dict:
    outcomes = Counter((row["expected"], row[method].get("priority", "error")) for row in rows)
    errors = Counter(row[method]["error"] for row in rows if "error" in row[method])
    true_high = outcomes[Priority.HIGH, Priority.HIGH]
    false_high = sum(outcomes[gold, Priority.HIGH] for gold in (Priority.ORDINARY, Priority.SKIP))
    missed_high = sum(outcomes[Priority.HIGH, got] for got in (Priority.ORDINARY, Priority.SKIP))
    errored_high = outcomes[Priority.HIGH, "error"]
    latencies = sorted(row[method]["latency_ms"] for row in rows)
    return {
        "total": len(rows),
        "correct": sum(outcomes[priority, priority] for priority in Priority),
        "confusion": {
            gold: {got: outcomes[gold, got] for got in (*Priority, "error")} for gold in Priority
        },
        "errors": dict(errors),
        "true_high": true_high,
        "false_high": false_high,
        "missed_high": missed_high,
        "errored_high": errored_high,
        "high_precision": true_high / (true_high + false_high) if true_high + false_high else None,
        "high_recall": true_high / (true_high + missed_high + errored_high)
        if true_high + missed_high + errored_high
        else None,
        "false_high_ids": [
            row["id"]
            for row in rows
            if row[method].get("priority") == Priority.HIGH and row["expected"] != Priority.HIGH
        ],
        "missed_high_ids": [
            row["id"]
            for row in rows
            if row[method].get("priority") in (Priority.ORDINARY, Priority.SKIP)
            and row["expected"] == Priority.HIGH
        ],
        "error_ids": [row["id"] for row in rows if "error" in row[method]],
        "median_ms": median(latencies),
        "p95_ms": latencies[math.ceil(0.95 * len(latencies)) - 1],
    }


def cost_per_1000(rows: list[dict], rates: tuple[float, float] | None) -> dict:
    counted = [row["llm"]["usage"] for row in rows if row["llm"]["usage"] is not None]
    input_tokens = sum(usage["input_tokens"] for usage in counted)
    output_tokens = sum(usage["output_tokens"] for usage in counted)
    estimate = None
    if rates is not None and len(counted) == len(rows):
        estimate = (input_tokens * rates[0] + output_tokens * rates[1]) / (len(rows) * 1000)
    return {
        "requests_with_usage": len(counted),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "usd_per_million_input_output": rates,
        "usd_per_1000": estimate,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=list(Provider))
    parser.add_argument("--model")
    parser.add_argument("--base-url", help="Базовый URL OpenAI-совместимого API, включая /v1")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument(
        "--usd-per-million",
        nargs=2,
        type=float,
        metavar=("INPUT", "OUTPUT"),
        help="Тариф USD за миллион входных и выходных токенов",
    )
    args = parser.parse_args()
    if args.usd_per_million is not None and any(
        not math.isfinite(rate) or rate < 0 for rate in args.usd_per_million
    ):
        parser.error("--usd-per-million требует конечные неотрицательные тарифы")
    classifier = None
    warmup = None
    if args.provider:
        if not args.model:
            parser.error("--provider требует --model")
        provider = Provider(args.provider)
        key = os.environ.get("AENEA_AUTO_SERVICE_API_KEY") if provider != Provider.OLLAMA else None
        try:
            config = ModelConfig(provider, args.model, args.base_url, key, args.timeout)
        except ValueError as error:
            parser.error(str(error))
        classifier = LLMClassifier(config)
        start = perf_counter()
        try:
            classifier.classify("Машина дрожит на холостых. Что проверить самому?")
        except ClassificationError as error:
            warmup = {"error": error.kind, "status": error.status}
        else:
            warmup = {}
        warmup["latency_ms"] = (perf_counter() - start) * 1000
    elif args.model or args.base_url or args.usd_per_million is not None:
        parser.error("Параметры модели требуют --provider")

    rows = evaluate(load_examples(), classifier)
    groups = {"all": rows}
    groups.update(
        {
            language: [row for row in rows if row["language"] == language]
            for language in Language
            if any(row["language"] == language for row in rows)
        }
    )
    methods = ("regex", "llm") if classifier is not None else ("regex",)
    report = {
        "provider": args.provider,
        "model": args.model,
        "warmup": warmup,
        "metrics": {
            method: {group: metrics(subset, method) for group, subset in groups.items()}
            for method in methods
        },
        "rows": rows,
    }
    if classifier is not None:
        rates = tuple(args.usd_per_million) if args.usd_per_million is not None else None
        if rates is None and args.provider == Provider.OLLAMA:
            rates = (0.0, 0.0)
        report["cost"] = cost_per_1000(rows, rates)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
