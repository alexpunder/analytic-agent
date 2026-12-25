from decimal import Decimal as D

import pytest

from src.analytics.margin import explain_margin, margin_bridge
from src.reports.assortment import Product
from src.tools.calendar import PeriodIssue


def row(k, q, p, c, r=0):
    return Product(
        channel="wb",
        key=k,
        label=k,
        units=q,
        revenue=q * p,
        cost=None if c is None else c * q,
        returned=r,
        expenses=3,
    )


def test_margin_additive_with_returns_and_mix():
    total, effects, n, separate, expenses, _ = margin_bridge(
        [row("a", 10, 10, 6), row("b", 10, 12, 4)],
        [row("a", 7, 11, 5, 3), row("b", 20, 12, 4), row("c", 1, 5, 1)],
    )
    assert sum(effects.values()) == total == 86
    assert separate and effects["возвраты"] == D("-15")
    assert effects["структура"] > 0 and expenses == -3 and n == 0
    assert effects["цена"] == effects["себестоимость"] == D("8.5")


def test_margin_unknown_and_zero():
    a, b = row("a", 1, 2, 1), row("a", 1, 2, None)
    assert "не определена" in explain_margin([a], [b])[0]
    assert margin_bridge([a], [row("a", 0, 2, 1)])[1]["остаток"] == -1
    with pytest.raises(PeriodIssue):
        margin_bridge([a, a], [b])
