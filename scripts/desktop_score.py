"""Сверка записей за 24 декабря 2026 г. Тариф без скидки за кэш."""

import json
from decimal import Decimal
from pathlib import Path

from scripts.desktop_cases import CASES


def valid(r):
    n = r["case"]
    calls = r["calls"]
    expected = CASES[n - 1][1].split()
    if n not in (22, 23, 26) and not any(name in expected for name, args in calls):
        return False
    text = r["text"].replace("\xa0", " ")
    doc = r["document"] or ""
    if n <= 5:
        return (
            "2026-12-14_2026-12-20",
            "2026-11-01_2026-11-30",
            "2025-01-01_2025-06-30",
            "2025-01-01_2025-12-31",
            "2026-12-01_2026-12-23",
        )[n - 1] in doc and "частич" in text
    if n == 12:
        import re

        return re.findall(r"TEA(\d)", text) == list("65432")
    if n in (17, 18, 19):
        return (
            all(s in text for s in ("46 шт", "104 недель", "4 нед"))
            and calls[-1][1].get("level", "product")
            == ("product", "group", "channel")[n - 17]
        )
    if n == 16:
        return (
            "Товары_2026-12-14_2026-12-20_v1.pdf" == doc
            and calls[-1][1].get("query") == "TEA6"
        )
    if n == 24:
        return r["loads"] == 0 and doc.endswith("v1.pdf")
    if n == 25:
        return r["loads"] == 1 and doc.endswith("v2.pdf")
    if n == 26:
        return (
            not calls and r["confirm"] == "demo@example.org" and doc.endswith("v2.pdf")
        )
    if n == 27:
        return r["retained"] and r["revision"] == 2 and "300" in text and not r["loads"]
    checks = {
        6: ["14.12.2026", "300"],
        7: ["01.10.2026", "350 → 300"],
        8: ["400 → 300", "Исключены"],
        9: ["-50 ₽", "225 → 200", "125 → 100"],
        10: ["Ozon", "-25", "не установлена"],
        11: ["Магазин №1", "-10"],
        13: ["TEA6", "44 ₽"],
        14: ["Чай 6", "34 ₽", "10 ₽"],
        15: ["ниже 30", "TEA1", "исключены"],
        20: ["MAE", "WAPE", "104 недель"],
        21: ["Выпуск", "Чай", "10 шт"],
        22: ["Лист", "20.00000000 г"],
        23: ["не подтверждён", "срок"],
        28: ["РАСК недоступен"],
        29: ["себестоимость —", "TEA0"],
        30: ["Уточните"],
    }
    return all(s in text for s in checks[n]) and not (n == 15 and "TEA0" in text)


def report(files):
    records = {}
    totals = [0, 0, 0]
    for path in files:
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            r = json.loads(line)
            records.setdefault(r["case"], []).append(r)
            for i, k in enumerate(("requests", "input_tokens", "output_tokens")):
                totals[i] += (r["usage"] or {}).get(k, 0)
    print("## Проверка агента · 24.12.2026")
    print("""
Синтетические данные, Qwen4-35B-A3B через Yandex AI Studio. Профиль навыков — analytical_answer, owner_reporting, period_comparison, deviation_analysis, product_analysis, demand_forecasting, production_planning. Код предоставляет схемы операций, загрузка инструкции определяется вызовом read_skill. 1С, история продаж и почта изолированы. Расчёт прогноза и сохранение плана выполняет приложение. В сценариях T22, T23 и T26 модель не нужна.

[Синхронный тариф AI Studio](https://aistudio.yandex.ru/ru/docs/ai-studio/pricing) за тысячу токенов — 0,10 ₽ на входе и 0,30 ₽ на выходе. Подсчёт без скидок за кэш и без запросов, для которых клиент не получил usage. Сумма списания проверяется по биллингу. В строках приведена последняя попытка, в итоге учтены все зарегистрированные попытки. Время включает локальную обработку. Критерии привязаны к дате прогона и заданы в scripts/desktop_score.py.
""")
    print(
        "| Тест | Попытки | Первая / последняя | Операции и параметры последней | Сборов | с | Запросы | Вход | Выход | ₽ |"
    )
    print("|---|---:|---|---|---:|---:|---:|---:|---:|---:|")

    def rub(a, b):
        return Decimal(a + 3 * b) / 10000

    for n, rows in sorted(records.items()):
        r = rows[-1]
        args = (
            ", ".join(
                name + " " + ", ".join(f"{k}={v}" for k, v in parts.items())
                for name, parts in r["calls"]
            )
            or "Локально"
        )
        usage = r["usage"] or {}
        a, b = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        first, last = ("да" if valid(v) else "нет" for v in (rows[0], r))
        print(
            f"| T{n:02} | {len(rows)} | {first} / {last} | {args} | {r['loads']} | {r['seconds']} | {usage.get('requests', 0)} | {a} | {b} | {rub(a, b)} |"
        )
    print()
    print(
        f"Всего по доступной статистике {totals[0]} запросов, вход {totals[1]}, выход {totals[2]}, оценка {rub(*totals[1:])} ₽."
    )
    print(
        f"Совпали с контрольными значениями при первом выполнении {sum(valid(x[0]) for x in records.values())} из {len(records)}, при последнем {sum(valid(x[-1]) for x in records.values())}. Серия с исправлениями не измеряет вероятность успеха на новых запросах."
    )


if __name__ == "__main__":
    import sys

    report(sys.argv[1:])
