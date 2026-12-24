"""Сводка сохранённых полных прогонов. Не обращается к модели или источникам."""

import argparse
import json
from decimal import Decimal
from math import ceil
from pathlib import Path

from scripts.multiturn_cases import dialogues
from scripts.multiturn_field import free_dialogues


def object_matches(row):
    """Проверить выбранную строку, канал или прогноз там, где есть эталон объекта."""
    goal = row["goal"]
    checks = row["checks"]
    if goal in ("wb", "ozon", "compound"):
        return bool(checks.get("ozon" if goal == "ozon" else "wb"))
    if goal == "both":
        return bool(checks.get("wb") and checks.get("ozon"))
    if goal in ("p4", "p5", "p6"):
        return bool(checks.get("sku"))
    if goal == "rank":
        return bool(row.get("order"))
    if goal == "review":
        return bool(row.get("same_forecast"))
    if goal == "plan_pair" or goal.startswith("f"):
        return bool(row.get("expected_selection"))
    return None


def summarize(phase, rows):
    """Проверить порядок, непрерывность и полноту протокола до расчёта метрик."""
    paths = dict(free_dialogues() if phase == "field" else dialogues(phase))
    expected = [
        f"{name}-{j}" for name, path in paths.items() for j in range(1, len(path) + 1)
    ]
    if (
        not expected
        or [row["case"] for row in rows] != expected
        or any(r["meter"]["uncertain"] for r in rows)
    ):
        raise ValueError("Неполная серия или не подтверждены списания.")
    by_id = {key: [r for r in rows if r["case"].split("-")[0] == key] for key in paths}
    if any(len({r["dialog"] for r in group}) != 1 for group in by_id.values()) or len(
        {r["dialog"] for r in rows}
    ) != len(paths):
        raise ValueError("Нарушена изоляция или непрерывность диалога.")
    answered = {name for name, group in by_id.items() if all(r["valid"] for r in group)}
    with_model = {
        name for name, group in by_id.items() if any(r["meter"]["http"] for r in group)
    }
    after = [
        b
        for group in by_id.values()
        for a, b in zip(group, group[1:], strict=False)
        if a["goal"] in ("ask", "ask_item") and b["goal"] != "bad"
    ]
    facts = [r for r in rows if r["goal"] not in ("ask", "ask_item", "bad")]
    objects = [v for r in facts if (v := object_matches(r)) is not None]
    # В локальном протоколе без HTTP нет полей токенов. У сетевого
    # запроса отсутствие этих полей означает неполный учёт.
    totals = {"http": 0, "input": 0, "output": 0, "charge": 0}
    for row in rows:
        meter = row["meter"]
        if meter["http"] and not {"input", "output"} <= meter.keys():
            raise ValueError("Нет данных о токенах платного запроса.")
        for key in totals:
            totals[key] += (
                meter.get(key, 0) if key in ("input", "output") else meter[key]
            )
    cost = Decimal(totals.pop("charge")) / 10000
    elapsed = sorted(sum(r["seconds"] for r in group) for group in by_id.values())
    composed = [
        k
        for k in paths
        if k.startswith("S")
        or any(r["goal"] in ("compound", "plan_pair") for r in by_id[k])
    ]
    return {
        "dialogs": [len(answered), len(paths)],
        "turns": [sum(r["valid"] for r in rows), len(rows)],
        "with_model": [len(answered & with_model), len(with_model)],
        "continuation": [sum(r["valid"] for r in after), len(after)],
        "compound": [sum(k in answered for k in composed), len(composed)],
        "period": [sum(bool(r["checks"].get("period")) for r in facts), len(facts)],
        "object": [sum(objects), len(objects)],
        "grounded": [sum(bool(r["checks"].get("refs")) for r in facts), len(facts)],
        "extra_questions": sum(bool(r.get("pending")) for r in facts)
        if all("pending" in r for r in rows)
        else None,
        "duration_p50_p90": [
            round(elapsed[ceil(len(elapsed) * q) - 1], 2) for q in (0.5, 0.9)
        ],
        "failed_turns": [r["case"] for r in rows if not r["valid"]],
        **totals,
        "rub": str(cost),
        "rub_per_success": str(round(cost / len(answered), 4)) if answered else None,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=["before", "after", "field", "work", "holdout", "blind"]
    )
    parser.add_argument("series", type=int)
    args = parser.parse_args()
    file = (
        Path(__file__).resolve().parents[1]
        / "data"
        / "agent-review"
        / f"mt-{args.phase}-{args.series}"
        / "cases.jsonl"
    )
    print(
        json.dumps(
            summarize(
                args.phase,
                [json.loads(line) for line in file.read_text("utf8").splitlines()],
            )
        )
    )
