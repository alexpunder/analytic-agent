"""Опт/ЗЯ: раздельные ID, концентрация по полному набору до ограничения вывода."""

from datetime import date
from decimal import Decimal

import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from src.analytics.onec_grounding import onec_parts
from src.integrations.onec.channels import ChannelService
from src.llm import ChatSettings, stream_reply

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "channel, expected, clients", [("wholesale", 2100, 6), ("golden_apple", 2000, 1)]
)
async def test_b2b_selection_and_full_concentration(
    settings, channel, expected, clients
):
    service = ChannelService(settings, "test-owner")
    result = await service.collect(channel, date(2026, 11, 30))
    assert result.metrics["revenue"] == expected
    assert result.metrics["unique_clients"] == clients
    assert result.metrics["shipment_documents"] == clients
    assert result.metrics["top5_share"] == (
        Decimal("95.24") if channel == "wholesale" else 100
    )
    assert len(result.customers) <= 5
    assert result.truncated == (channel == "wholesale")
    assert (await service.get(result.snapshot_id)) == result


@pytest.mark.parametrize(
    "channel, expected", [("wholesale", "2100"), ("golden_apple", "2000")]
)
async def test_b2b_agent_tool_and_presentation(monkeypatch, channel, expected):
    monkeypatch.setenv("ONEC_ENABLED", "true")

    async def generate(messages, info):
        if not onec_parts(messages):
            yield {
                0: DeltaToolCall(
                    name="get_onec_channel_summary",
                    json_args='{"channel":"' + channel + '","week_start":"2026-11-30"}',
                    tool_call_id=channel,
                )
            }
        else:
            yield "Прибыль 999777"

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    result = "".join(
        [
            c
            async for c in stream_reply(
                "Сводка опта и ЗЯ в 1С", [], ChatSettings(_env_file=None)
            )
        ]
    )
    assert expected in result and "999777" not in result
