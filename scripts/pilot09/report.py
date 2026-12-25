"""Сводка по независимым сериям. Тексты и значения источников не выводятся."""

import argparse
import json
from collections import Counter
from decimal import Decimal
from statistics import median, quantiles

from scripts.pilot09.meter import BASE, PILOT_PREFIX


def fraction(rows, field):
    return f"{sum(bool(r[field]) for r in rows)}/{len(rows)}"


def summarize(rows):
    """Посчитать успех полных заданий, отдельных ответов и расходов вместе с подготовкой."""
    turns = [t for r in rows for t in r["turns"]]
    bills = [t["meter"] for r in rows for t in r["warm"] + r["turns"]]
    durations = [t["seconds"] for t in turns]

    def checked(*fields):
        return {
            k: str(fraction([t["checks"] for t in turns if k in t["checks"]], k))
            for k in fields
        }

    def passed(group):
        return fraction([r for r in rows if group(r)], "passed")

    multi = [r for r in rows if len(r["turns"]) > 1]
    paid = [r for r in rows if any(t["meter"]["http"] for t in r["turns"])]
    compound = [t for t in turns if t["steps"] and len(t["steps"]["steps"]) > 1]
    return {
        "tasks": fraction(rows, "passed"),
        "groups": {
            g: passed(lambda r, g=g: r["group"] == g)
            for g in sorted({r["group"] for r in rows})
        },
        "multi": fraction(multi, "passed"),
        "with_model": fraction(paid, "passed"),
        "compound_steps": fraction(compound, "complete"),
        "turns": dict(Counter(t["status"] for t in turns)),
        "checks": checked(
            "period",
            "object",
            "version",
            "grounding",
            "complete",
            "continuity",
            "pdf",
            "same_report",
        ),
        "model_turns": sum(bool(t["meter"]["http"]) for t in turns),
        "routes": dict(Counter(k for b in bills for k in b["routes"])),
        "timing": [
            median(durations),
            round(quantiles(durations, n=20, method="inclusive")[-1], 3),
        ]
        if len(turns) > 1
        else durations,
        "usage": {
            k: sum(b[k] for b in bills) for k in ("input", "output", "cached", "http")
        },
        "rub": str(Decimal(sum(b["charge"] for b in bills)) / 10000),
    }


def series(name):
    """Загрузить завершённые задания одного запуска с уникальными идентификаторами."""
    path = BASE / (PILOT_PREFIX + name) / "cases.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if len({r["case"] for r in rows}) != len(rows):
        raise ValueError("Повтор задания")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="+")
    for name in parser.parse_args().names:
        print(name, json.dumps(summarize(series(name)), ensure_ascii=False))
