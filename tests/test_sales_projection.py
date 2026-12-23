from datetime import date
from decimal import Decimal

import pytest

from src.analytics.sales_projection import HORIZONS, WEEK, select_forecast


@pytest.mark.parametrize("horizon", HORIZONS)
def test_walk_forward_no_future(horizon):
    monday = date(2026, 12, 21)
    hist = {monday - i * WEEK: Decimal(i % 52 + 1) for i in range(1, 105)}
    method, values, scores = select_forecast(hist, monday, horizon)
    assert len(values) == horizon and method
    assert len({s.count for s in scores}) == 1
    assert scores[0].mae == min(s.mae for s in scores)
    assert (method, values, scores) == select_forecast(
        {**hist, monday: Decimal(999)}, monday, horizon
    )
    if horizon == 4:
        assert any(s.method == "holt_winters" for s in scores)


def test_no_sales_vs_no_history():
    monday = date(2026, 12, 21)
    hist = {monday - i * WEEK: Decimal(0) for i in range(1, 15)}
    _, values, scores = select_forecast(hist, monday, 4)
    assert all(v == 0 for v in values.values()) and scores[0].wape is None
    del hist[monday - WEEK]
    assert select_forecast(hist, monday, 4) == (None, {}, ())
    with pytest.raises(ValueError):
        select_forecast(hist, monday, 0)
