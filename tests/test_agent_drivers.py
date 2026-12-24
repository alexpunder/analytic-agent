from datetime import date, timedelta
from decimal import Decimal as D

from src.analytics.drivers import anomaly, product_changes, split_change
from src.reports.assortment import Product


def test_additive_including_unknown():
    assert split_change(D(100), D(240), D(10), D(20)) == (30, 110, 0)
    assert split_change(D(100), D(240), None, 20) == (0, 0, 140)
    a, b = [
        Product(channel="wb", label=k, key=k, revenue=v)
        for k, v in [("A", 20), ("B", 60)]
    ]
    assert "40" in product_changes([a], [b])[0]
    assert "-20" in product_changes([a], [b])[0]


def test_one_sided_mad():
    monday = date(2026, 1, 5)
    data = {monday + timedelta(weeks=i): D(10 + i % 3) for i in range(12)}
    assert "12" in anomaly(data)
    data[monday + timedelta(weeks=12)] = D(55)
    assert "возможный выброс" in anomaly(data)
    assert "нулю" in anomaly(dict.fromkeys(data, D(1)))
