"""Локальное сравнение первых попыток. Сырые ответы и названия товаров не выводятся."""

import argparse
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from statistics import median

from scripts.agent_baseline import JOURNAL, ROOT, read_cases

FIELDS = ("http", "input", "output", "cached", "charge")


def check_usage(rows, entries):
    """Сверить расходы каждого запуска с журналом, включая кешированные токены."""
    measured = tuple(sum(r["meter"][key] for r in rows) for key in FIELDS)
    if measured != entries or measured[1] + 3 * measured[2] != measured[4]:
        raise ValueError("Расхождение статистики серии с журналом")
    return measured


def timings(rows):
    """Разделить полное время хода и суммарные ожидания сетевых вызовов."""

    def seconds(items):
        return round(median(items), 3) if items else None

    groups = {
        "qwen": [r for r in rows if r["meter"]["http"]],
        "local": [r for r in rows if not r["meter"]["http"]],
    }
    groups["ready"] = [
        r
        for r in groups["local"]
        if not r.get("pdf")
        and not r.get("document")
        and not any(r.get("timings_ms", {}).get(k) for k in ("onec_http", "rask_http"))
    ]
    return {
        label: (len(group), seconds([r["seconds"] for r in group]))
        for label, group in groups.items()
    }


def compare(names):
    """Прочитать только закрытые серии со строгой последовательностью сценариев."""
    with closing(sqlite3.connect(JOURNAL.as_uri() + "?mode=ro", uri=True)) as db:
        records = db.execute("""
        SELECT series,state,count(*),sum(tokens_in),sum(tokens_out),sum(cached),sum(charge)
        FROM calls GROUP BY series,state""").fetchall()
    if any(row[1] != "counted" for row in records):
        raise ValueError("Есть неразрешённые вызовы. Завершите проверку расходов.")
    ledger = {s: tuple(values) for s, _, *values in records}
    print("Весь журнал, ₽", Decimal(sum(v[-1] for v in ledger.values())) / 10000)
    for name in names:
        if not re.fullmatch("[a-z0-9][a-z0-9-]{0,40}", name):
            raise ValueError("Неверное имя серии")
        rows = read_cases(ROOT / "data/agent-review" / name)
        totals = check_usage(rows, ledger.get(name, (0,) * 5))
        print(
            name,
            "прошли",
            sum(r["valid"] for r in rows),
            "/",
            len(rows),
            "HTTP, вход, выход, кеш",
            *totals[:4],
            "₽",
            Decimal(totals[-1]) / 10000,
        )
        print("ходы и медиана, с", timings(rows))
        for key in ("tool", "version", "facts", "source", "projection", "week", "pdf"):
            checks = [r["checks"][key] for r in rows if key in r.get("checks", {})]
            if checks:
                print(key, sum(checks), "/", len(checks))
        print("отклонения", [r["case"] for r in rows if not r["valid"]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series", nargs="+")
    compare(parser.parse_args().series)
