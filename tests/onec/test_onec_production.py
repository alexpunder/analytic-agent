"""Выпуск не доказывает часы/зарплату; неизвестные SKU не классифицируются LLM."""

from datetime import date

import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_grounding import onec_parts
from src.analytics.onec_production import (
    ProductionLine,
    ProductionPolicy,
    ProductionSource,
    calculate_production,
)
from src.integrations.onec.channels import ChannelService
from src.llm import ChatSettings, stream_reply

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


async def test_production_agent_and_grounding(monkeypatch):
    monkeypatch.setenv("ONEC_ENABLED", "true")

    async def generate(messages, info):
        if not onec_parts(messages):
            yield {
                0: DeltaToolCall(
                    name="get_onec_channel_summary",
                    json_args='{"channel":"production","week_start":"2026-11-30"}',
                    tool_call_id="production",
                )
            }
        else:
            yield "Зарплата 999777"

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    result = "".join(
        [
            c
            async for c in stream_reply(
                "Производство и показатели 1С", [], ChatSettings(_env_file=None)
            )
        ]
    )
    assert "175" in result and "999777" not in result and "Табель" in result
