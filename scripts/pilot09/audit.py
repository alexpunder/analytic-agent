"""Дополнительные проверки после базовой серии. Не меняют сохранённый результат."""

import argparse
from collections import Counter
from decimal import Decimal

from scripts.pilot09.cases import batch, goals
from scripts.pilot09.fixtures import CHANNELS
from scripts.pilot09.report import series


def audit(name, heldout=False):
    """Отдельно показать смену объекта спроса, уточнения и полную стоимость класса."""
    cases = {c.id: c for c in batch(heldout)}
    result = series(name)
    if {r["case"] for r in result} != cases.keys():
        raise ValueError("Для аудита нужна полная серия")
    charges = Counter()
    counts = Counter()
    extra = []
    questions = []
    requests = []
    after = []
    for row in result:
        card = cases[row["case"]]
        counts[card.group] += 1
        charges[card.group] += sum(
            m["meter"]["charge"] for m in row["turns"] + row["warm"]
        )
        for i, (turn, goal) in enumerate(zip(row["turns"], goals(card), strict=True)):
            study = turn.get("study")
            if (
                study
                and goal == "growvar"
                and i
                and row["turns"][i - 1].get("forecast")
            ):
                q = study["scenario"]
                if not q.get("sku") or q.get("channel") != CHANNELS[card.channel]:
                    extra.append(row["case"])
            if goal in ("ask", "ask_object"):
                after.append(row["turns"][i + 1]["status"] == "passed")
            elif turn["questions"] and turn["status"] != "passed":
                questions.append((row["case"], goal))
            if turn["meter"]["http"]:
                requests.append(turn)
    print("Смена объекта", extra)
    print("Проверить уточнения вручную", questions)
    print("Продолжение", sum(after), len(after))
    print(
        "Реплики с моделью",
        sum(t["status"] == "passed" for t in requests),
        len(requests),
    )
    for k in sorted(counts):
        print(k, counts[k], Decimal(charges[k]) / 10000)
    return sum(charges.values())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--heldout", action="store_true")
    audit(**vars(parser.parse_args()))
