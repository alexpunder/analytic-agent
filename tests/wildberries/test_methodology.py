"""Независимые эталоны вклада операций и точности методики WB-002."""

import json
from copy import deepcopy
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.analytics.wb_methodology import (
    WBMethodology,
    exact_decimal,
    get_wb_methodology,
    get_wb_metric_definition,
    normalize_finance_contribution,
    round_wb_money,
)

REFERENCES = json.loads(
    (Path(__file__).parent / "fixtures" / "metric_reference.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize("case", REFERENCES, ids=lambda case: case["name"])
def test_finance_contribution_matches_independent_reference(case):
    row = deepcopy(case["row"])
    result = normalize_finance_contribution(row)
    expected = case["expected"]
    assert result.kind == expected["kind"]
    assert result.net_units == expected["net_units"]
    amount = expected["revenue_before_spp"]
    assert result.revenue_before_spp == (None if amount is None else Decimal(amount))
    assert row == case["row"]
    if result.kind in ("invalid", "unsupported"):
        assert result.reason


@pytest.mark.parametrize(
    "value", [0.1, True, None, "NaN", "Infinity", "-Infinity", "text"]
)
def test_inexact_or_non_finite_money_is_rejected(value):
    with pytest.raises(ValueError):
        exact_decimal(value)


@pytest.mark.parametrize("price", [0.1, True, None, "NaN", "Infinity"])
def test_invalid_price_does_not_fall_back_to_payment(price):
    row = REFERENCES[0]["row"] | {"retailPriceWithDisc": price}
    result = normalize_finance_contribution(row)
    assert result.kind == "invalid"
    assert result.net_units == 1
    assert result.revenue_before_spp is None


@pytest.mark.parametrize("quantity", [True, "1", 0, -1, 2])
def test_unsupported_quantity_does_not_silently_change_revenue(quantity):
    result = normalize_finance_contribution(
        REFERENCES[0]["row"] | {"quantity": quantity}
    )
    assert result.kind == "invalid"
    assert result.net_units is None


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1.005", "1.01"),
        ("-1.005", "-1.01"),
        ("0.004", "0.00"),
        ("123456789012345678901234567890.125", "123456789012345678901234567890.13"),
    ],
)
def test_half_up_rounding_including_large_values(value, expected):
    assert round_wb_money(Decimal(value)) == Decimal(expected)


def test_round_only_after_summing():
    rows = [REFERENCES[0]["row"] | {"retailPriceWithDisc": "0.005"} for _ in range(2)]
    total = sum(
        (normalize_finance_contribution(row).revenue_before_spp for row in rows),
        Decimal(0),
    )
    assert round_wb_money(total) == Decimal("0.01")


def test_return_does_not_lose_digits_to_decimal_context():
    row = REFERENCES[1]["row"] | {
        "retailPriceWithDisc": "123456789012345678901234567890.12345"
    }
    with localcontext() as context:
        context.prec = 10
        assert normalize_finance_contribution(row).revenue_before_spp == Decimal(
            "-123456789012345678901234567890.12345"
        )


def test_sale_return_reference_total_uses_pre_spp_price():
    rows = [
        REFERENCES[0]["row"],
        REFERENCES[0]["row"] | {"retailPriceWithDisc": "1500", "retailAmount": "1100"},
        REFERENCES[1]["row"],
    ]
    parts = [normalize_finance_contribution(row) for row in rows]
    assert sum(part.net_units for part in parts) == 1
    # Оплата покупателя 700 + 1100 - 600 имеет другую базу.
    total = sum((part.revenue_before_spp for part in parts), Decimal(0))
    assert round_wb_money(total) == Decimal("1700.00")


def test_catalog_is_immutable_and_rejects_ambiguous_operations():
    method = get_wb_methodology()
    with pytest.raises(ValidationError):
        method.version = "edited"
    data = method.model_dump()
    data["operation_rules"] += (data["operation_rules"][0],)
    with pytest.raises(ValidationError, match="Повтор"):
        WBMethodology.model_validate(data)


def test_duplicate_metric_ids_are_rejected():
    data = get_wb_methodology().model_dump()
    data["metrics"] += (data["metrics"][0],)
    with pytest.raises(ValidationError, match="Повтор"):
        WBMethodology.model_validate(data)


def test_unknown_metric_cannot_match_by_similar_name():
    with pytest.raises(KeyError):
        get_wb_metric_definition("profit")


def test_source_raw_aggregates_remain_unmodified(demo):
    from src.analytics.wb import WBAggregator
    from src.integrations.wildberries.models import WBRequest

    row = demo["datasets"]["finance"][0] | {
        "retailAmount": "700",
        "retailPriceWithDisc": "1000",
    }
    aggregate = WBAggregator(
        WBRequest(kind="finance", start="2026-11-23", end="2026-11-29")
    )
    aggregate.add([row])
    sums = next(iter(aggregate.result()["groups"].values()))["sums"]
    assert sums["retailAmount"] == "700"
    assert normalize_finance_contribution(row).revenue_before_spp == Decimal("1000")
