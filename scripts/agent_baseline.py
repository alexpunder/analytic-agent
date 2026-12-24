"""Контрольный прогон рабочего чата. Без --paid запросы модели запрещены."""

import argparse
import asyncio
import json
import re
import sys
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

from src.agent.budget import evaluation

ROOT = Path(__file__).resolve().parents[1]
JOURNAL = ROOT / "data/ag-budget.sqlite3"


class Measure:
    """Учитывать именно HTTP-запросы серии, в том числе без model_usage в чате."""

    def __init__(self, budget):
        self.budget = budget
        self.last = (0,) * 5

    def usage(self):
        rows = [r for r in self.budget.totals() if r[0] == self.budget.series]
        totals = tuple(sum(r[i] or 0 for r in rows) for i in range(2, 7))
        delta = [v - prev for v, prev in zip(totals, self.last, strict=True)]
        self.last = totals
        return dict(
            zip(("http", "input", "output", "cached", "charge"), delta, strict=True)
        ) | {"uncertain": any(r[1] != "counted" for r in rows)}


def write_record(file, record):
    with file.open("a", encoding="utf-8") as out:
        print(json.dumps(record, ensure_ascii=False, default=str), file=out)
    info = record["meter"]
    print(
        record["case"],
        "pass" if record["valid"] else "review",
        info["http"],
        record["seconds"],
        file=sys.__stdout__,
        flush=True,
    )
    if info["uncertain"]:
        raise RuntimeError("Неполный учёт расходов. Серия остановлена.")


class Regression:
    """Сохранить первую попытку каждого стандартного сценария с показаниями журнала."""

    def __init__(self, file, meter):
        self.file, self.meter = file, meter
        self.buffer = ""
        self.seen = set()

    def flush(self):
        pass

    def write(self, text):
        from scripts.desktop_score import valid

        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            if not line.strip():
                continue
            row = json.loads(line)
            n = row["case"]
            if n in self.seen:
                raise ValueError("Повторная попытка")
            self.seen.add(n)
            if n <= 30:
                row["valid"] = not row["failed"] and valid(row)
            write_record(self.file, row | {"meter": self.meter.usage()})
        return len(text)


async def regression(folder, meter):
    from scripts.check_agent_matrix import run
    from scripts.check_desktop_agent import run_cases

    log = Regression(folder / "cases.jsonl", meter)
    with redirect_stdout(log):
        await run_cases(range(1, 31))
        for holdout in (False, True):
            await run(holdout)
    if log.seen != set(range(1, 181)):
        raise ValueError("Неполная контрольная серия")


def report(folder):
    rows = [
        json.loads(line)
        for line in (folder / "cases.jsonl").read_text("utf8").splitlines()
    ]
    for group in ("all", "qwen", "local"):
        sample = [
            r
            for r in rows
            if group == "all" or (group == "qwen") == bool(r["meter"]["http"])
        ]
        print(
            group,
            len(sample),
            "pass",
            sum(bool(r["valid"]) for r in sample),
            "http",
            sum(r["meter"]["http"] for r in sample),
            "rub",
            Decimal(sum(r["meter"]["charge"] for r in sample)) / 10000,
            "review",
            [r["case"] for r in sample if not r["valid"]],
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("regression", "report"))
    parser.add_argument("--series", required=True)
    parser.add_argument("--paid", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch("[a-z0-9][a-z0-9-]{0,40}", args.series):
        parser.error("Неверное имя серии")
    folder = ROOT / "data/agent-review" / args.series
    if args.action != "report":
        if not args.paid or not JOURNAL.is_file():
            parser.error("Нужны --paid и исходный журнал расходов")
        with evaluation(JOURNAL, args.series) as budget:
            meter = Measure(budget)
            if meter.usage()["http"]:
                parser.error("Серия уже есть в журнале")
            folder.mkdir(parents=True, exist_ok=False)
            asyncio.run(regression(folder, meter))
    report(folder)


if __name__ == "__main__":
    main()
