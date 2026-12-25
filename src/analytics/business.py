"""Анализ полных наборов. Округление только при отображении."""

from datetime import timedelta
from decimal import Decimal

from src.reports.assortment import abc
from src.reports.product_pdf import number as fmt

WEEK = timedelta(days=7)


def continuous(points, minimum=12):
    keys = sorted(points)
    return (
        len(keys) >= minimum
        and keys[0].weekday() == 0
        and all(b - a == WEEK for a, b in zip(keys, keys[1:], strict=False))
    )


def weekly_units(row):
    values = {
        d: v
        for d, (end, _, v) in row.intervals.items()
        if not d.weekday() and end - d == timedelta(days=6)
    }
    for d in row.daily_units:
        if d.weekday():
            continue
        days = [d + timedelta(days=i) for i in range(7)]
        if all(day in row.daily_units for day in days):
            values[d] = sum(row.daily_units[day] for day in days)
    return values


def xyz(values):
    if not continuous(values) or min(values.values()) < 0:
        return None
    mean = sum(values.values(), Decimal(0)) / len(values)
    if not mean:
        return None
    cv = (sum((x - mean) ** 2 for x in values.values()) / len(values)).sqrt() / mean
    return "X" if cv <= Decimal(".10") else "Y" if cv <= Decimal(".25") else "Z"


def concentration(rows, limit=5):
    eligible = sorted(
        (r for r in rows if r.revenue > 0), key=lambda r: (-r.revenue, r.uid)
    )
    total = sum(r.revenue for r in eligible)
    if not total:
        raise ValueError("Нет положительной выручки для расчёта долей.")
    top = eligible[:limit]
    shares = {r.uid: r.revenue / total for r in eligible}
    if len(shares) != len(eligible):
        raise ValueError("Найдены повторные ключи товаров.")
    classes = abc(rows)
    lines = [
        f"Топ-{len(top)} даёт {fmt(sum(shares[r.uid] for r in top) * 100)} % положительной выручки. База {fmt(total)} ₽, позиций {len(eligible)} из {len(rows)}. Индекс концентрации HHI {fmt(sum(x * x for x in shares.values()) * 10000)}."
    ]
    lines.extend(
        f"{r.channel} · {r.article or r.label} — {fmt(r.revenue)} ₽, доля {fmt(shares[r.uid] * 100)} %, ABC {classes[r.uid]}, XYZ {xyz(weekly_units(r)) or 'нет оценки'}."
        for r in top
    )
    lines.append(
        "ABC по накопленной выручке до позиции, границы 80 и 95 %. XYZ требует 12 последовательных полных недель и положительного среднего. Границы вариации 10 и 25 %."
    )
    return top, lines


def inventory(row, projection=None):
    if row.stock is None or row.stock < 0:
        return ["Нет подтверждённого неотрицательного остатка по этой позиции."]
    lines = [f"{row.article or row.label} · остаток {fmt(row.stock)} шт."]
    if (
        projection
        and projection.predictions
        and len(projection.predictions) == projection.horizon
    ):
        demand = sum(projection.predictions.values())
        lines.append(
            f"Прогноз на {projection.horizon} нед. — {fmt(demand)} шт. Баланс без поступлений {fmt(row.stock - demand)} шт. "
            + (
                f"Покрытие {fmt(row.stock * 100 / demand)} %."
                if demand > 0
                else "Нет положительной базы для покрытия."
            )
        )
    else:
        lines.append(
            "Для оценки покрытия нужен прогноз по этому товару и версии каталога."
        )
    return lines


def stock_diagnosis(older, row):
    """Сравнить две наблюдаемые точки. Промежуток между ними не заполнять."""
    result = []
    if older is not None and row.units is not None and older.units is not None:
        result.append(
            f"Реализация нетто · было {fmt(older.units)}, стало {fmt(row.units)} шт."
        )
    if (
        older
        and older.stock is not None
        and row.stock is not None
        and min(older.stock, row.stock) >= 0
    ):
        average = (older.stock + row.stock) / 2
        if average and row.units is not None and row.units >= 0:
            result.append(
                f"Оценка оборачиваемости за период · {fmt(row.units / average)} оборота. Среднее двух граничных остатков {fmt(average)} шт."
            )
        else:
            result.append(
                "Оборачиваемость не определена при нулевом среднем остатке или неподтверждённой реализации."
            )
    else:
        result.append(
            "Для оценки оборачиваемости нужны два сопоставимых остатка на границах периода."
        )
    result.append(
        "Остаток на конец периода не доказывает дефицит в дни продаж. Для проверки сопоставьте дневные остатки и реализацию, затем изменения цены и спроса в других каналах."
    )
    return result


def channel_shares(report, channels):
    """Рассчитать HHI только по доступным сопоставимым каналам с положительной выручкой."""
    from src.reports.owners.comparison import _points
    from src.reports.owners.presentation import CHANNELS

    metrics = _points(report, "current")
    selected = channels or report.sections[0].payload.total_channels
    values = {
        k: metrics[k][1].value
        for k in selected
        if k in metrics and metrics[k][1].value > 0
    }
    total = sum(values.values(), Decimal(0))
    if not total:
        raise ValueError("Нет подтверждённой положительной выручки")
    hhi = sum((v / total) ** 2 for v in values.values()) * 10000
    lines = [
        f"Концентрация HHI {fmt(hhi)}. Положительная выручка доступных каналов {fmt(total)} ₽. Каналов в расчёте {len(values)} из {len(selected)}."
    ]
    lines.extend(
        f"{CHANNELS[k]} · {fmt(v / total * 100)} %"
        for k, v in sorted(values.items(), key=lambda p: -p[1])
    )
    return lines, (report.id,)
