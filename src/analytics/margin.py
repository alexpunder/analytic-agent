"""Сверяемое разложение валовой маржи двух каталогов по подтверждённым SKU."""

from decimal import Decimal as D

from src.reports.owners.calculations import rounded
from src.reports.owners.presentation import CHANNELS
from src.reports.product_pdf import number
from src.tools.calendar import PeriodIssue


def margin_bridge(before, after):
    """Разделить объём, структуру, цену и затраты методом средних двух периодов."""
    a, b = ({r.uid: r for r in rows} for rows in (before, after))
    if len(a) != len(before) or len(b) != len(after) or not a or not b:
        raise PeriodIssue("Нужны два непустых каталога без дублей.")
    missing = {
        k
        for k in a.keys() | b.keys()
        if any(r is not None and r.cost is None for r in (a.get(k), b.get(k)))
    }
    common = [
        k
        for k in sorted(a.keys() & b.keys() - missing)
        if (a[k].units or 0) > 0 and (b[k].units or 0) > 0
    ]

    def margin(rows):
        return sum((r.margin for k, r in rows.items() if k not in missing), D(0))

    total = margin(b) - margin(a)
    factors = {
        name: D(0)
        for name in (
            "цена",
            "объём",
            "структура",
            "себестоимость",
            "возвраты",
            "изменение состава",
        )
    }
    q0 = sum(a[k].units for k in common)
    q1 = sum(b[k].units for k in common)
    separate = all(
        a[k].returned is not None
        and b[k].returned is not None
        and min(a[k].returned, b[k].returned) >= 0
        for k in common
    )
    effects = []
    for k in common:
        x, y = a[k], b[k]
        avg = (x.units + y.units) / 2
        unit_profit = (x.margin / x.units + y.margin / y.units) / 2
        factors["цена"] += (y.revenue / y.units - x.revenue / x.units) * avg
        factors["себестоимость"] -= (y.cost / y.units - x.cost / x.units) * avg
        mix = (y.units / q1 - x.units / q0) * (q1 + q0) / 2
        ret = (x.returned - y.returned) if separate else D(0)
        factors["объём"] += (y.units - x.units - mix - ret) * unit_profit
        factors["структура"] += mix * unit_profit
        factors["возвраты"] += ret * unit_profit
        effects.append((y, y.margin - x.margin))
    for k in sorted((a.keys() ^ b.keys()) - missing):
        delta = b[k].margin if k in b else -a[k].margin
        factors["изменение состава"] += delta
        effects.append((b.get(k) or a[k], delta))
    factors = {k: rounded(v) for k, v in factors.items()}
    factors["остаток"] = total - sum(factors.values())
    expenses = None
    if not missing and all(r.expenses is not None for r in [*before, *after]):
        expenses = sum(r.expenses for r in before) - sum(r.expenses for r in after)
    return (
        total,
        factors,
        len(missing),
        separate,
        expenses,
        sorted(effects, key=lambda x: -abs(x[1])),
    )


def explain_margin(before, after):
    """Показать вклад факторов и ограничить выводы при неполной оценке."""
    total, factors, n, separate, expenses, top = margin_bridge(before, after)
    if n == len({r.uid for r in [*before, *after]}):
        return ["Валовая маржа не определена. Нет сопоставимой себестоимости."]
    lines = [
        f"Изменение валовой маржи по оценённым позициям {number(total)} ₽. Исключено из обоих периодов из-за неполной стоимости — {n}.",
        ", ".join(
            f"{name} {number(v)} ₽"
            for name, v in factors.items()
            if separate or name != "возвраты"
        )
        + ".",
    ]
    if not separate:
        lines.append(
            "Возвраты уже входят в количество нетто. Отдельный вклад не выделен."
        )
    if expenses is not None:
        lines.append(
            f"Вклад расходов площадок {number(expenses)} ₽. Изменение результата после этих расходов {number(total + expenses)} ₽."
        )
    for row, v in top[:5]:
        lines.append(
            f"{CHANNELS[row.channel]} · {row.article or row.label} · вклад {number(v)} ₽."
        )
    lines.append(
        "Вклады описывают изменение суммы. Для проверки причин сопоставьте динамику цены, наличие и замещение покупок за те же недели."
    )
    return lines


def revenue_mix(before, after):
    """Разложить изменение выручки по парным SKU с положительной реализацией нетто."""
    a, b = ({r.uid: r for r in rows} for rows in (before, after))
    if len(a) != len(before) or len(b) != len(after) or not a or not b:
        raise PeriodIssue("Нужны два непустых каталога без дублей.")
    keys = [
        key
        for key in sorted(a.keys() & b.keys())
        if (a[key].units or 0) > 0 and (b[key].units or 0) > 0
    ]
    if not keys:
        raise PeriodIssue("Нет пар с положительной реализацией в обоих периодах.")
    q0 = sum(a[k].units for k in keys)
    q1 = sum(b[k].units for k in keys)
    price = volume = mix = D(0)
    for k in keys:
        x, y = a[k], b[k]
        p0, p1 = x.revenue / x.units, y.revenue / y.units
        price += (p1 - p0) * (x.units + y.units) / 2
        share = (y.units / q1 - x.units / q0) * (q1 + q0) / 2
        mix += share * (p0 + p1) / 2
        volume += (y.units - x.units - share) * (p0 + p1) / 2
    total = rounded(sum(r.revenue for r in after) - sum(r.revenue for r in before))
    price, volume, mix = map(rounded, (price, volume, mix))
    rest = total - price - volume - mix
    return [
        f"Изменение выручки по строкам двух каталогов {number(total)} ₽. Сопоставимых позиций с продажами нетто {len(keys)} из {len(a.keys() | b.keys())}.",
        f"Цена {number(price)} ₽, объём {number(volume)} ₽, структура продаж {number(mix)} ₽, прочие позиции и округление {number(rest)} ₽.",
        "Возвраты уже учтены в реализации нетто. Вклады рассчитаны по средним двух периодов и не устанавливают причины.",
    ]
