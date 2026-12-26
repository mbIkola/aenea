"""Печатает решения и ошибки на отложенной части синтетического набора."""

import json
from collections import Counter
from pathlib import Path

from aenea_auto_service import Priority, classify

_FIXTURES = Path(__file__).parent / "fixtures" / "auto-service"


def main() -> None:
    results = Counter()
    false_high = []
    missed_high = []
    other_errors = []
    for line in (_FIXTURES / "holdout.jsonl").read_text(encoding="utf-8").splitlines():
        example = json.loads(line)
        expected = Priority(example["expected"])
        decision = classify(example["text"])
        results[expected, decision.priority] += 1
        row = (
            f"{example['id']}  {expected.value:>8} → {decision.priority.value:<8} "
            f"| {decision.reason.value}"
        )
        print(row)
        if expected == decision.priority:
            continue
        error = f"{row}\n  {example['text']}"
        if decision.priority == Priority.HIGH:
            false_high.append(error)
        elif expected == Priority.HIGH:
            missed_high.append(error)
        else:
            other_errors.append(error)

    print("\nОжидание ↓ / решение →     high  ordinary  skip")
    for expected in Priority:
        counts = "".join(f"{results[expected, predicted]:>8}" for predicted in Priority)
        print(f"{expected.value:>22}{counts}")
    correct = sum(results[priority, priority] for priority in Priority)
    predicted_high = sum(results[priority, Priority.HIGH] for priority in Priority)
    expected_high = sum(results[Priority.HIGH, priority] for priority in Priority)
    print(f"\nСовпадения с разметкой — {correct}/{results.total()}")
    print(f"Ложные высокие приоритеты — {len(false_high)}/{predicted_high} выданных")
    print(*false_high, sep="\n")
    print(f"Пропущенный явный спрос — {len(missed_high)}/{expected_high} размеченных")
    print(*missed_high, sep="\n")
    print(f"Прочие ошибки — {len(other_errors)}")
    print(*other_errors, sep="\n")


if __name__ == "__main__":
    main()
