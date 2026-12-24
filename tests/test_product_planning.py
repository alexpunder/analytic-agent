from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from src.analytics.sales_projection import Projection
from src.reports.assortment import Product
from src.reports.product_forecast import selection
from src.reports.product_links import ProductLink
from src.reports.product_planning import merge_demand


def test_consolidation_checks_sku_and_channel():
    now = datetime(2026, 12, 22, tzinfo=UTC)
    start = date(2026, 12, 21)
    link = ProductLink(id="link", item=UUID(int=12), label="Товар", evidence="проверка")

    def entry(channel):
        item = Product(channel=channel, key="a", article="A", label="Товар", revenue=10)
        value = Projection(
            id=channel,
            level="product",
            horizon=1,
            key=selection(item, "product", 1),
            cutoff=start,
            captured=now,
            label="Товар",
            channel=channel,
            method="mean_4",
            report_id="one",
            catalog_id="cat",
            predictions={start: Decimal(2)},
            scores=(),
            history={},
        )
        return item, link, value

    retail, wb = entry("retail"), entry("wb")
    merged = merge_demand([retail, wb], now)
    assert len(merged.series) == 1 and merged.series[0].points[0].predicted_units == 4
    with pytest.raises(ValueError):
        merge_demand([wb, wb], now)
    with pytest.raises(ValueError):
        merge_demand([retail], now.replace(day=29))
    with pytest.raises(ValueError):
        merge_demand([(*wb[:2], wb[2].model_copy(update={"level": "group"}))], now)
