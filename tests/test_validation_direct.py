from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from src.integrations.onec.odata_products import CostSale
from src.validation.direct import audit_cost, ratio


def test_independent_cost_returns_and_coverage():
    period = SimpleNamespace(start=date(2026, 12, 1), end=date(2026, 12, 31))
    book = {
        "profile": {
            "version": "1",
            "valid_from": "2026-11-01",
            "valid_through": "2026-12-06",
            "pilot_through": "2026-12-31",
            "links": [],
        },
        "book": {},
    }
    row = CostSale(
        channel="retail",
        item="12345678-0000-0000-0000-000000000001",
        kind="Запас",
        label="X",
        coffee=True,
        units=-1,
        revenue="-20.02",
        cost="-5.01",
    )
    other = row.model_copy(
        update={
            "coffee": False,
            "cost": None,
            "revenue": Decimal("15"),
            "units": Decimal("2"),
        }
    )
    data = audit_cost([row, other], book, "retail", period)
    assert data["checks"][0]["status"] == "match"
    assert data["piece_coverage"] == Decimal("33.33")
    assert data["cost"] is None and data["pilot"] and len(data["missing"]) == 1
    assert ratio(100, 0) is None
