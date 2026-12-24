from decimal import Decimal

from src.reports.assortment import Product
from src.reports.product_pdf import catalog_classes
from src.validation.markets import catalog_deltas, reconcile


def test_missing_detail_and_returns():
    result = reconcile(
        [{"units": 10, "revenue": "110.21"}, {"units": -2, "revenue": "-30.21"}],
        {"revenue": 80, "realized_units": 8},
    )
    assert all(r["status"] == "match" for r in result)
    assert reconcile([], {"revenue": 0})[1]["status"] == "missing"


def test_same_money_different_composition():
    def snap(key):
        return {
            "period": "w",
            "data": {
                "rows": [{"channel": "wb", "key": key, "units": "1", "revenue": "2"}]
            },
            "captured": "",
            "bindings": {"rask-wb": "a"},
            "policy": "p",
        }

    result = catalog_deltas(snap("A"), snap("B"))["channels"]["wb"]
    assert result["added"] == ["B"] and result["lost"] == ["A"]
    assert result["checks"][0]["status"] == "match"


def test_partial_catalog_disables_full_abc():
    rows = [Product(channel="wb", key="test", label="test", revenue=Decimal(10))]
    assert catalog_classes(rows, ["wb"]) == {}
    assert catalog_classes(rows, ["yandex"])[rows[0].uid] == "A"
