"""Документы ИМ считаются отдельно от строк; отбор только по явным ID."""

import json
from datetime import date
from decimal import Decimal

import pytest
from fastmcp import Client

from src.agent.runtime import create_runtime
from src.analytics.onec_shipments import (
    ShipmentPolicy,
    ShipmentSource,
    calculate_shipments,
)
from src.integrations.onec.channels import ChannelService
from src.mcp.server import create_server

pytestmark = pytest.mark.anyio
WEEK = date(2026, 11, 30)


async def test_online_reference_and_snapshot(settings):
    service = ChannelService(settings, "test-owner")
    result = await service.collect("online", WEEK)
    assert result.metrics["revenue"] == 1400
    assert result.metrics["shipment_documents"] == 1
    assert result.metrics["average_shipment"] == 1400
    assert (await service.get(result.snapshot_id)) == result
    assert await ChannelService(settings, "other").get(result.snapshot_id) is None
    assert (await service.collect("online", date(2026, 12, 7))).metrics[
        "revenue"
    ] is None


async def test_online_mcp_and_grounding(monkeypatch):
    monkeypatch.setenv("ONEC_ENABLED", "true")
    async with Client(create_server(create_runtime())) as client:
        reply = await client.call_tool(
            "get_onec_channel_summary", {"channel": "online", "week_start": str(WEEK)}
        )
        assert not reply.is_error
        data = json.loads(reply.content[0].text)
        assert data["metrics"]["shipment_documents"] == "1"
        reopened = await client.call_tool(
            "get_onec_channel_summary",
            {
                "channel": "online",
                "week_start": str(WEEK),
                "snapshot_id": data["snapshot_id"],
            },
        )
        assert json.loads(reopened.content[0].text) == data


async def test_shipments_selection_conflict_and_empty(settings):
    service = ChannelService(settings, "test-owner")
    result = await service.collect("online", WEEK)
    import json

    async with service.store.connect() as db:
        async with db.execute(
            "SELECT inputs FROM onec_channel_snapshots WHERE id=?",
            (result.snapshot_id,),
        ) as cursor:
            inputs = json.loads((await cursor.fetchone())[0])
    source = ShipmentSource.model_validate(inputs["source"])
    policy = ShipmentPolicy.model_validate(inputs["policy"])

    def calculate(data, rules=policy):
        return calculate_shipments(data, rules, WEEK, as_of=date(2026, 12, 16))

    assert (
        calculate(source.model_copy(update={"lines": ()}))["metrics"][
            "average_shipment"
        ]
        is None
    )

    assert (
        calculate(source, ShipmentPolicy(organization_ids=(), buyer_ids=()))["metrics"][
            "revenue"
        ]
        is None
    )
    assert (
        calculate(
            source, policy.model_copy(update={"excluded_buyer_ids": ("online-demo",)})
        )["metrics"]["revenue"]
        == 0
    )
    repeated = source.model_copy(update={"lines": (*source.lines, source.lines[0])})
    assert calculate(repeated)["metrics"]["revenue"] == Decimal(1400)
    conflicting = source.lines[0].model_copy(update={"quantity": Decimal(10)})
    assert (
        calculate(source.model_copy(update={"lines": (*source.lines, conflicting)}))[
            "metrics"
        ]["revenue"]
        is None
    )


async def test_online_agent_uses_channel_result(monkeypatch):
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    from src.analytics.onec_grounding import onec_parts
    from src.llm import ChatSettings, stream_reply

    monkeypatch.setenv("ONEC_ENABLED", "true")

    async def generate(messages, info):
        if not onec_parts(messages):
            yield {
                0: DeltaToolCall(
                    name="get_onec_channel_summary",
                    json_args='{"channel":"online","week_start":"2026-11-30"}',
                    tool_call_id="online",
                )
            }
        else:
            yield "Прибыль 999777"

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    history = []
    text = "".join(
        [
            c
            async for c in stream_reply(
                "Выручка ИМ в 1С", history, ChatSettings(_env_file=None)
            )
        ]
    )
    assert "1400" in text and "999777" not in text
