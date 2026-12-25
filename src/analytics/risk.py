"""Условная частота в испытаниях. Не публикует вероятность события у компании."""

from decimal import Decimal as D
from time import monotonic

from src.analytics.sales_projection import WEEK, select_forecast
from src.analytics.simulation import trajectories
from src.reports.owners.base import Contract, Exact
from src.reports.owners.calculations import rounded


class RiskSummary(Contract):
    completed: int
    requested: int
    shortages: int
    # Минимум, среднее, максимум среди рассчитанных вариантов.
    ranges: dict[str, tuple[Exact, Exact, Exact]]
    checkpoints: dict[int, Exact]
    limited: bool
    shortage_distribution: dict[str, int] = {}


def rolling_errors(snapshot, histories):
    """Синхронные ошибки по непересекающимся окнам с полным известным фактом.

    Возвращается непрерывный хвост по всему составу. Для прерывистых рядов
    сохраняются нулевые события вместе с размерами продаж. Отрицательные
    реализации и длинный отложенный сезон требуют отдельной калибровки.
    """
    h = snapshot.horizon
    if h not in (1, 4, 8, 13, 26) or snapshot.target_offset:
        return ()
    result = []
    stop = snapshot.inputs.stock_at
    for _ in range(52 // h):
        start = stop - h * WEEK
        block = [[] for _ in range(h)]
        for row in snapshot.lines:
            values = histories.get(row.key, {})
            train = {d: v for d, v in values.items() if start - 104 * WEEK <= d < start}
            if not all(start - i * WEEK in train for i in range(1, 9)):
                return tuple(result)
            method, pred, _ = select_forecast(train, start, h)
            if not method:
                return tuple(result)
            for i, week in enumerate(block):
                d = start + i * WEEK
                if d not in values or values[d] < 0:
                    return tuple(result)
                week.append(values[d] - pred[d])
        result[:0] = [tuple(week) for week in block]
        stop = start
    return tuple(result)


def summarize_risk(snapshot, trial, *, deadline=None):
    """Ограничить число прогонов и показать устойчивость частоты дефицита по сотням."""
    if trial.count < 100 or len(trial.residuals) < max(16, 4 * trial.block_size):
        raise ValueError(
            "Недостаточно совместной истории. Доступны условные стресс-сценарии."
        )
    rows = []
    hits = 0
    checkpoints = {}
    for result in trajectories(snapshot, trial):
        row = {
            key: result.total(key)
            for key in ("fulfilled", "revenue", "margin", "shortage", "production")
        }
        row["stock"] = result.weeks[-1].end_stock
        row["hours"] = sum(sum(week.used_hours.values(), D(0)) for week in result.weeks)
        hits += row["shortage"] > 0
        rows.append(row)
        if len(rows) % 100 == 0:
            checkpoints[len(rows)] = rounded(D(hits) * 100 / len(rows))
        if deadline is not None and monotonic() >= deadline:
            break
    ranges = {}
    for key in rows[0]:
        seq = [r[key] for r in rows]
        if None not in seq and (key != "hours" or snapshot.capacity):
            ranges[key] = (min(seq), rounded(sum(seq) / len(seq)), max(seq))
    # Десять равных по ширине интервалов, общий край входит в правый.
    peak = max(row["shortage"] for row in rows)
    width = max(1, int(peak // 10) + 1)
    frequencies = {
        f"{i * width}–{(i + 1) * width - 1}": 0 for i in range(int(peak // width) + 1)
    }
    bins = list(frequencies)
    for row in rows:
        frequencies[bins[int(row["shortage"] // width)]] += 1
    return RiskSummary(
        shortage_distribution=frequencies,
        completed=len(rows),
        requested=trial.count,
        shortages=hits,
        ranges=ranges,
        checkpoints=checkpoints,
        limited=len(rows) < trial.count,
    )
