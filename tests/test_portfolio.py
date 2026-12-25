from datetime import date, timedelta
from uuid import UUID

import pytest

from src.reports.assortment import Product
from src.validation.portfolio import assess, summarize


@pytest.fixture
def product():
    return Product(
        channel="retail",
        key=str(UUID(int=4)),
        label="Товар",
        units=0,
        revenue=0,
        cost=0,
        stock=0,
    )


def test_portfolio_gaps_and_missing_links(product):
    monday = date(2026, 12, 14)
    points = {monday - timedelta(days=14): 3, monday: 0, monday + timedelta(days=7): 7}
    ready = assess(product, points, end=monday, complete=True, specs=1)
    assert (ready.observed, ready.gaps, ready.zeros) == (2, 1, 1)
    assert ready.eligible == ["sales", "forecast", "margin", "inventory"]
    assert "характеристика" in ready.blockers["output"]
    missing = assess(product, points, end=monday, complete=False)
    assert summarize([ready, missing])["forecast"] == 1


def test_portfolio_unknown_is_not_zero(product):
    row = assess(
        product.model_copy(update={"cost": None, "stock": None}),
        {},
        end=date(2026, 1, 5),
        complete=True,
    )
    assert row.eligible == ["sales"]
    assert row.last is None
