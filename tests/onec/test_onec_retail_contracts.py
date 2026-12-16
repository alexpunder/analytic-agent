"""Границы нормализованной синтетики и запрет неточных чисел."""

import pytest
from pydantic import ValidationError

from src.analytics.onec_contracts import RetailLine, RetailQueryIntent


@pytest.fixture
def line():
    return {
        "line_id": "l",
        "document_id": "d",
        "store_id": "s",
        "organization_id": "o",
        "product_id": "p",
        "occurred_at": "2026-11-30T12:00:00+03:00",
        "operation": "sale",
        "category": "goods",
        "amount_after_discount": "10.10",
        "quantity": "2",
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"amount_after_discount": 0.1},
        {"quantity": True},
        {"amount_after_discount": "-1"},
        {"quantity": "NaN"},
        {"occurred_at": "2026-11-30T12:00:00"},
        {"currency": "USD"},
    ],
)
def test_invalid_normalized_line(line, patch):
    with pytest.raises(ValidationError):
        RetailLine(**(line | patch))


def test_query_intent_cannot_execute():
    assert not RetailQueryIntent(week_start="2026-11-30").executable
    with pytest.raises(ValidationError):
        RetailQueryIntent(week_start="2026-11-30", executable=True)
