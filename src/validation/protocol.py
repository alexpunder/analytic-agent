"""Локальный протокол. Наблюдения из разных способов сверки считаются отдельно."""

from collections import Counter
from decimal import Decimal

from src.validation.archive import PERIODS, checksum
from src.validation.coverage import MARKETS


def checks(block):
    if isinstance(block, list):
        for row in block:
            yield from checks(row)
    if isinstance(block, dict):
        if "metric" in block and "status" in block:
            yield block
        else:
            for value in block.values():
                yield from checks(value)


def counts(block):
    return dict(Counter(x["status"] for x in checks(block)))


def ratios(scores):
    return {
        k: v for k, v in scores.items() if k.count("/") == 3 and k.endswith("/current")
    }


def protocol(run):
    """Связать версии всех расчётов, выбор методов, проверенные документы и пробелы."""
    entries = {
        k: run.verified(k) for k in ("coverage", "analytics", "forecast", "production")
    }
    a, f, p = (entries[k][0] for k in ("analytics", "forecast", "production"))
    if f["selection"] != checksum((run.folder / "selection.json").read_bytes()):
        raise ValueError("Нарушена фиксация методов")
    periods = {}
    issues = {}
    for key, row in a["periods"].items():
        for kind, digest in row["pdf"].items():
            if digest and digest != checksum(
                (run.folder / f"{key}-{kind}.pdf").read_bytes()
            ):
                raise ValueError("Изменился проверенный PDF")
        blocks = {
            k: counts(row[k])
            for k in ("arithmetic", "direct", "products", "presentation", "reference")
            if k in row
        }
        periods[key] = {
            "checks": blocks,
            "positions": row["positions"],
            "incomplete": row["incomplete"],
            "pdf": sum(bool(v) for v in row["pdf"].values()),
        }
        for block in blocks:
            diff = [x["metric"] for x in checks(row[block]) if x["status"] == "diff"]
            if diff:
                issues[key + "/" + block] = diff
    tests = ratios(f["scores"])
    accepted = {
        k: {
            "method": f["nominated"][k],
            "before": f["scores"][k + "/gate/current"],
            "after": f["scores"][k + "/gate/challenger"],
            "wins": len(v["nonoverlapping_wins"]),
        }
        for k, v in f["verdict"].items()
        if v["accepted"]
    }
    plans = p.get("archived", [])
    dates = p.get("dates", [])
    return {
        "digests": {k: v[1] for k, v in entries.items()},
        "business_verified": False,
        "missing_periods": sorted(PERIODS.keys() - periods.keys()),
        "periods": periods,
        "differences": issues,
        "issues": run.meta["issues"],
        "sheets": {k: counts(a["markets"].get(k, [])) for k in MARKETS},
        "invoices": {k: counts(v) for k, v in a["invoices"].items()},
        "weeks": {k: sum(v.values()) for k, v in entries["coverage"][0].items()},
        "series": len(f["series"]),
        "evaluated": sum(bool(s["metrics"]) for s in f["series"].values()),
        "types": dict(Counter(s["summary"]["type"] for s in f["series"].values())),
        "windows": sum(v["windows"] for v in tests.values()),
        "channels": {k: v for k, v in tests.items() if "/channel/" in k},
        "nominated": len(f["nominated"]),
        "accepted": accepted,
        "saved": len(f["saved"]),
        "prospective": sum(
            s["early"] and s["closed"] and s["matched_key"] for s in f["saved"].values()
        ),
        "production": {
            "plans": len(plans),
            "rows": sum(x["rows"] for x in plans),
            "checked": sum(x["checked"] for x in plans),
            "exceptions": sum(len(x["exceptions"]) for x in plans),
            "dates": len(dates),
            "tested": sum(bool(x["comparisons"]) for x in dates),
            "positions": p.get("positions"),
            "materials": p.get("materials"),
            "controls": counts([p.get("fresh_recipes"), p.get("movement_control")]),
            "stock_flags": sum(bool(x["no_available_stock"]) for x in dates),
            "shortages": {
                m: sum(
                    Decimal(d["comparisons"][m]["lost_units"]) > 0
                    for d in dates
                    if m in d["comparisons"]
                )
                for m in sorted({m for d in dates for m in d["comparisons"]})
            },
        },
    }


def number(n):
    return "—" if n is None else f"{Decimal(n):.2f}".replace(".", ",")


def table(summary):
    return (
        " / ".join(str(summary.get(k, 0)) for k in ("match", "diff", "missing", "na"))
        if summary
        else "—"
    )


def markdown(run, value):
    """Короткая навигация по локальным протоколам с точными значениями в JSON."""
    p = value["production"]
    lines = [
        "# Историческая проверка",
        f"Набор `{run.meta['run']}`, контрольная сумма `{run.meta['sealed']}`.",
        "Техническая проверка. Согласование методики с компанией открыто.",
        "## Отчёты",
        "В каждой ячейке по порядку указаны совпадения, расхождения, нет данных и неприменимые проверки. Прочерк означает отсутствие проверки.",
        "| Период | Строк | PDF | Арифметика | 1С и книги | Товары | В PDF | Неполные каталоги |",
        "|---|---:|---:|---|---|---|---|---|",
    ]
    for key, (_, start) in PERIODS.items():
        row = value["periods"].get(key)
        if not row:
            lines.append(f"| {key} {start} | нет снимка | | | | | | |")
            continue
        tests = " | ".join(
            table(row["checks"].get(k))
            for k in ("arithmetic", "direct", "products", "presentation")
        )
        lines.append(
            f"| {key} {start} | {row['positions']} | {row['pdf']} | {tests} | {', '.join(row['incomplete']) or '—'} |"
        )
    ref = value["periods"].get("w49", {}).get("checks", {}).get("reference")
    lines.extend(
        [
            "",
            f"Сравнение с эталоном W49 — {table(ref)}.",
            f"Ограничений при сборе {len(value['issues'])}. Пропущено периодов {len(value['missing_periods'])}.",
            "## Внешние сверки",
        ]
    )
    for label, field in (
        ("Книги РАСК", "sheets"),
        ("Заголовок и строки запасов", "invoices"),
    ):
        for name, stats in value[field].items():
            lines.append(f"- {label} · {name} — {table(stats)}")
    lines += [
        "",
        "Точные отклонения и базы сравнения сохранены в `analytics.result.json`. Для расхождений товарной детализации используйте итог канала из сводки. Часы после распределения сравнивайте отдельно от исходного табеля.",
        "## Прогноз",
        f"Проверено {value['evaluated']} из {value['series']} рядов. Всего {value['windows']} перекрывающихся окон. Из {value['saved']} сохранённых версий заранее выпущены с полным фактом {value['prospective']}.",
        "| Канал / уровень / недели / метод | Окна | MAE, шт. | WAPE, % | Смещение, шт. |",
        "|---|---:|---:|---:|---:|",
    ]
    for k, m in value["channels"].items():
        lines.append(
            f"| {k} | {m['windows']} | {number(m['mae'])} | {number(m['wape'])} | {number(m['bias'])} |"
        )
    lines += [
        "",
        f"Из {value['nominated']} предложений проверку прошли {len(value['accepted'])}. Результаты относятся к сегменту и горизонту, у отдельных товаров ошибка может быть выше.",
        "| Сегмент | Метод | WAPE до, % | WAPE после, % | Независимые по датам победы |",
        "|---|---|---:|---:|---:|",
    ]
    for k, v in value["accepted"].items():
        lines.append(
            f"| {k} | {v['method']} | {number(v['before']['wape'])} | {number(v['after']['wape'])} | {v['wins']} |"
        )
    lines += [
        "",
        "## Выпуск и сырьё",
        f"Планов {p['plans']}, строк {p['rows']}, проверок {p['checked']}, ограничений или ошибок {p['exceptions']}. Проверки спецификаций и движений — {table(p['controls'])}.",
        f"Условный расчёт доступен на {p['tested']} из {p['dates']} дат. Интервалов с недоступным свободным остатком на старте {p['stock_flags']}.",
        "Использованы доступные спецификации. Версии норм на прошлые даты и плановые поступления не восстановлены. Условный дефицит нельзя считать реальными потерями.",
        "## Разбор отклонений",
    ]
    for k, fields in value["differences"].items():
        lines.append(f"- {k} · {len(fields)} · " + ", ".join(fields[:8]))
    return "\n".join(lines) + "\n"
