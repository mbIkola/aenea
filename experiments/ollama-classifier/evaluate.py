"""Reproducible synthetic experiment; no production routing or external services."""

import argparse
import hashlib
import json
import math
import random
import time
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

LABELS = ("matched", "unmatched", "ambiguous")
SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string", "enum": list(LABELS)}},
    "required": ["label"],
    "additionalProperties": False,
}
OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 4096, "num_predict": 96}
ROOT = Path(__file__).resolve().parent / "2026-11-26"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        "http://localhost:11434/api/" + path,
        data=data,
        headers={"Content-Type": "application/json"},
    )
    with OPENER.open(request, timeout=60) as response:
        return json.load(response)


def decode_label(response):
    if response.get("done") is not True or response.get("done_reason") != "stop":
        raise ValueError("Incomplete model response")
    value = json.loads(response["message"]["content"])
    if not isinstance(value, dict) or set(value) != {"label"} or value["label"] not in LABELS:
        raise ValueError("Response violates label schema")
    return value["label"]


def percentile(values, q):
    values = sorted(values)
    position = (len(values) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return values[low] + (values[high] - values[low]) * (position - low)


def summarize(rows):
    n = len(rows)
    if not n:
        raise ValueError("Empty evaluation")
    confusion = {label: dict.fromkeys((*LABELS, "error"), 0) for label in LABELS}
    categories = {}
    for row in rows:
        confusion[row["expected"]][row["predicted"] or "error"] += 1
        bucket = categories.setdefault(row["category"], {"n": 0, "correct": 0})
        bucket["n"] += 1
        bucket["correct"] += row["predicted"] == row["expected"]
    per_class = {}
    for label in LABELS:
        tp = confusion[label][label]
        predicted = sum(row["predicted"] == label for row in rows)
        expected = sum(row["expected"] == label for row in rows)
        precision = tp / predicted if predicted else None
        recall = tp / expected if expected else None
        f1 = 2 * tp / (predicted + expected) if predicted + expected else None
        per_class[label] = {"precision": precision, "recall": recall, "f1": f1, "support": expected}
    latencies = [row["latency_seconds"] for row in rows]
    return {
        "n": n,
        "correct": sum(row["expected"] == row["predicted"] for row in rows),
        "accuracy": sum(row["expected"] == row["predicted"] for row in rows) / n,
        "valid_json_rate": sum(row["predicted"] is not None for row in rows) / n,
        "matched_precision": per_class["matched"]["precision"],
        "matched_recall": per_class["matched"]["recall"],
        "false_positive_matched": sum(
            row["predicted"] == "matched" and row["expected"] != "matched" for row in rows
        ),
        "missed_matched": sum(
            row["expected"] == "matched" and row["predicted"] != "matched" for row in rows
        ),
        "macro_f1": sum(value["f1"] or 0 for value in per_class.values()) / len(LABELS),
        "per_class": per_class,
        "confusion": confusion,
        "categories": categories,
        "latency_seconds": {
            "p50": percentile(latencies, 0.5),
            "p95": percentile(latencies, 0.95),
            "max": max(latencies),
        },
    }


def load_dataset():
    items = [json.loads(line) for line in (ROOT / "dataset.jsonl").read_text().splitlines()]
    if len(items) != 120 or len({item["id"] for item in items}) != len(items):
        raise ValueError("Unexpected dataset size or duplicate IDs")
    if len({item["input"]["text"].strip().casefold() for item in items}) != len(items):
        raise ValueError("Duplicate input text")
    if any(item["expected_output"]["label"] not in LABELS for item in items):
        raise ValueError("Unexpected reference label")
    return items


def baseline(items):
    from aenea_agents.hub import AgentHub
    from aenea_agents.router import Router
    from aenea_raidsl.dummy import DummyRaidSLAgent

    hub = AgentHub()
    hub.register(DummyRaidSLAgent())
    router = Router(hub)
    rows = []
    for item in items:
        start = time.perf_counter()
        route = router.route(SimpleNamespace(text=item["input"]["text"]))
        rows.append(
            {
                "id": item["id"],
                "expected": item["expected_output"]["label"],
                "predicted": route.status,
                "category": item["metadata"]["category"],
                "latency_seconds": time.perf_counter() - start,
            }
        )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=["qwen3:1.7b", "qwen3.5:9b"])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    items = load_dataset()
    print(
        "Dataset:",
        len(items),
        dict(Counter(i["expected_output"]["label"] for i in items)),
        flush=True,
    )
    if args.check:
        print(json.dumps(summarize(baseline(items)), ensure_ascii=False, indent=2))
        return
    if not args.model:
        parser.error("--model is required unless --check")
    tag = next((model for model in call("tags")["models"] if model["name"] == args.model), None)
    if tag is None:
        raise ValueError("Requested local model is not installed; no download or fallback")
    show = call("show", {"model": args.model})
    prompt = (ROOT / "prompt.txt").read_text()
    out = ROOT / "results" / args.model.replace(":", "-")
    out.mkdir(parents=True, exist_ok=False)
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "model": args.model,
        "model_digest": tag["digest"],
        "model_details": tag.get("details"),
        "ollama_version": call("version")["version"],
        "thinking_metadata": show.get("thinking"),
        "dataset_sha256": hashlib.sha256((ROOT / "dataset.jsonl").read_bytes()).hexdigest(),
        "prompt_sha256": hashlib.sha256((ROOT / "prompt.txt").read_bytes()).hexdigest(),
        "evaluator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "options": OPTIONS,
        "schema": SCHEMA,
        "think": False,
        "endpoint": "http://localhost:11434/api/chat",
        "request_timeout_seconds": 60,
        "repetitions": 1,
        "order_seed": 20261126,
        "source": "synthetic, assistant-authored, not human-reviewed",
        "machine": "Apple M2 Pro, 32 GiB unified memory",
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    body = {
        "model": args.model,
        "stream": False,
        "think": False,
        "format": SCHEMA,
        "options": OPTIONS,
        "keep_alive": "10m",
        "messages": [{"role": "system", "content": prompt}],
    }
    start = time.perf_counter()
    warm = call(
        "chat",
        {
            **body,
            "messages": body["messages"]
            + [{"role": "user", "content": "Добрый вечер всем участникам!"}],
        },
    )
    (out / "warmup.json").write_text(
        json.dumps(
            {
                "latency_seconds": time.perf_counter() - start,
                "label": decode_label(warm),
                "load_seconds": warm.get("load_duration", 0) / 1e9,
            },
            indent=2,
        )
        + "\n"
    )
    random.Random(20261126).shuffle(items)
    rows = []
    with (out / "predictions.jsonl").open("x") as output:
        for index, item in enumerate(items, 1):
            row = {
                "id": item["id"],
                "category": item["metadata"]["category"],
                "expected": item["expected_output"]["label"],
                "predicted": None,
            }
            start = time.perf_counter()
            try:
                response = call(
                    "chat",
                    {
                        **body,
                        "messages": body["messages"]
                        + [{"role": "user", "content": item["input"]["text"]}],
                    },
                )
                row["latency_seconds"] = time.perf_counter() - start
                row["raw_content"] = response.get("message", {}).get("content")
                row["done_reason"] = response.get("done_reason")
                row["load_seconds"] = response.get("load_duration", 0) / 1e9
                row["prompt_tokens"] = response.get("prompt_eval_count")
                row["output_tokens"] = response.get("eval_count")
                row["predicted"] = decode_label(response)
            except Exception as error:
                row.setdefault("latency_seconds", time.perf_counter() - start)
                row["error_type"] = type(error).__name__
            rows.append(row)
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            if index % 10 == 0:
                print(
                    args.model,
                    f"{index}/{len(items)}",
                    "correct",
                    sum(r["expected"] == r["predicted"] for r in rows),
                    "errors",
                    sum(r["predicted"] is None for r in rows),
                    flush=True,
                )
    (out / "summary.json").write_text(json.dumps(summarize(rows), indent=2) + "\n")
    rules = baseline(items)
    (out / "rules-predictions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rules))
    (out / "rules-summary.json").write_text(json.dumps(summarize(rules), indent=2) + "\n")
    print(json.dumps(summarize(rows), indent=2), flush=True)
    call("generate", {"model": args.model, "keep_alive": 0})


if __name__ == "__main__":
    main()
