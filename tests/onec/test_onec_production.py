"""Выпуск не доказывает часы/зарплату; неизвестные SKU не классифицируются LLM."""

from datetime import date

import pytest

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_production import (
    ProductionLine,
    ProductionPolicy,
    ProductionSource,
    calculate_production,
)
from src.integrations.onec.channels import ChannelService

pytestmark = pytest.mark.anyio
WEEK = date(2026, 11, 30)


async def test_production_reference(settings):
    result = await ChannelService(settings, "test-owner").collect("production", WEEK)
    assert result.metrics["output_units"] == 175
    assert result.areas["candles"]["output_units"] == 100
    assert result.metrics["hours"] is None and result.metrics["estimated_labor"] is None
    assert result.methodology_version == "onec-production-demo-v1"


async def test_unmapped_and_duplicate_output():
    row = ProductionLine(
        line_id="l",
        document_id="d",
        product_id="unknown",
        occurred_at="2026-11-30T12:00:00+03:00",
        quantity="10",
    )
    source = ProductionSource(
        source_id="s",
        period=AnalysisPeriod(start=WEEK, end=date(2026, 12, 6)),
        status="complete",
        lines=(row, row),
    )
    policy = ProductionPolicy(product_areas={})
    assert (
        calculate_production(source, policy, WEEK, as_of=date(2026, 12, 16))["metrics"][
            "output_units"
        ]
        is None
    )
    policy = ProductionPolicy(product_areas={"unknown": "candles"})
    assert (
        calculate_production(source, policy, WEEK, as_of=date(2026, 12, 16))["metrics"][
            "output_units"
        ]
        == 10
    )
