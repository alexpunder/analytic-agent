"""Кандидаты на замену метода. Используют только историю до начала прогноза."""

from decimal import Decimal as D
from decimal import localcontext
from statistics import median

from src.analytics.sales_projection import WEEK
from src.reports.owners.calculations import rounded


def alternatives(history, start, horizon, methods):
    """Резерв для коротких рядов — действующий прогноз. Croston применим к неотрицательным продажам."""
    result = {
        "median": tuple(
            rounded(median(x))
            for x in zip(
                *(v for k, v in methods.items() if k != "current"), strict=True
            )
        )
    }
    seq = []
    for i in range(1, 105):
        v = history.get(start - i * WEEK)
        if v is None:
            break
        seq.append(D(v))
    seq.reverse()
    if len(seq) < 8:
        return result
    with localcontext() as ctx:
        ctx.prec = 48
        for alpha in (D(".1"), D(".6")):
            level = seq[0]
            for x in seq[1:]:
                level += alpha * (x - level)
            result[f"ses{alpha}"] = (rounded(max(level, D(0))),) * horizon
        if min(seq) >= 0 and seq.count(0) * 3 >= len(seq):
            first = next((i for i, x in enumerate(seq) if x), None)
            if first is not None:
                size, interval, last = seq[first], D(first + 1), first
                for i, x in enumerate(seq[first + 1 :], first + 1):
                    if x:
                        size += D(".1") * (x - size)
                        interval += D(".1") * (i - last - interval)
                        last = i
                result["sba"] = (rounded(D(".95") * size / interval),) * horizon
    return result


def intermittent_candidates(history, cutoff, horizon):
    """TSB и эмпирическая частота по доступной непрерывной части истории нетто."""
    seq = []
    for i in range(1, 105):
        v = history.get(cutoff - i * WEEK)
        if v is None:
            break
        if v < 0:
            return {}
        seq.append(D(v))
    seq.reverse()
    if len(seq) < 8 or seq.count(0) * 3 < len(seq) or not any(seq):
        return {}
    positive = [x for x in seq if x]
    first = seq.index(positive[0])
    probability = D(1) / (first + 1)
    size = positive[0]
    for x in seq[first + 1 :]:
        probability += D(".1") * (int(x > 0) - probability)
        if x:
            size += D(".1") * (x - size)
    return {
        "tsb": (rounded(probability * size),) * horizon,
        "occurrence": (
            rounded(D(len(positive)) / len(seq) * (sum(positive) / len(positive))),
        )
        * horizon,
    }
