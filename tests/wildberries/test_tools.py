"""Публикация одних контрактов в PydanticAI и MCP, без настоящей модели."""

import pytest
from fastmcp import Client
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from src.agent.runtime import create_runtime
from src.integrations.wildberries.models import WBDataset
from src.mcp.server import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def runtime(monkeypatch, wb_settings):
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("WB_PAGE_SIZE", "2")
    monkeypatch.setenv("WB_MOCK_SCENARIO", "normal")
    monkeypatch.setenv("WB_MAX_PAGES", "100")
    monkeypatch.setenv("WB_DB_PATH", str(wb_settings.db_path))
    return create_runtime()


async def test_wb_registration_is_opt_in(monkeypatch):
    monkeypatch.setenv("WB_ENABLED", "false")
    assert "get_wb_dataset" not in create_runtime().tools.names


async def test_agent_and_mcp_publish_constraints_and_descriptions(runtime):
    agent_tools = {t.name: t for t in runtime.tools.agent_tools()}
    tool = agent_tools["get_wb_dataset"]
    assert tool.sequential
    async with Client(create_server(runtime)) as client:
        published = {t.name: t for t in await client.list_tools()}
    assert set(published) == set(agent_tools)
    for name in ("get_wb_dataset", "get_wb_saved_run"):
        direct, mcp = agent_tools[name], published[name]
        assert direct.description
        assert mcp.description
        assert mcp.annotations.read_only_hint is True
        for schema in (direct.function_schema.json_schema, mcp.input_schema):
            assert schema["type"] == "object"
            assert schema["required"]
            assert all(p.get("description") for p in schema["properties"].values())
        # Парсеры убирают секции Returns: поэтому ключевая семантика результата
        # должна оставаться и в описании, которое действительно видит модель.
        for description in (direct.description, mcp.description):
            assert "mode" in description
            assert "status" in description
        if name == "get_wb_dataset":
            assert "partial" in direct.description
            assert "partial" in mcp.description
        else:
            assert "None" in direct.description
            assert "running" in mcp.description
    for schema in (tool.function_schema.json_schema, published[tool.name].input_schema):
        fields = schema["properties"]
        assert fields["start"]["format"] == fields["end"]["format"] == "date"
        assert set(fields["kind"]["enum"]) == {
            "finance",
            "reports",
            "report_details",
            "orders",
            "sales",
        }
        assert any(p.get("exclusiveMinimum") == 0 for p in fields["report_id"]["anyOf"])
    assert published[tool.name].output_schema


async def test_mcp_load_save_and_invalid_arguments(runtime, install_transport):
    requests = install_transport()
    async with Client(create_server(runtime)) as client:
        result = await client.call_tool(
            "get_wb_dataset",
            {"kind": "orders", "start": "2026-11-23", "end": "2026-11-29"},
        )
        assert not result.is_error
        data = result.structured_content
        assert data["status"] == "complete"
        assert data["mode"] == "mock"
        assert (
            data["aggregates"]["order_counts"]["orders_total_including_cancelled"] == 4
        )
        count = len(requests)
        saved = await client.call_tool("get_wb_saved_run", {"run_id": data["run_id"]})
        assert saved.data["result"]["run_id"] == data["run_id"]
        assert len(requests) == count
        for args in (
            {"kind": "unknown", "start": "2026-11-23", "end": "2026-11-29"},
            {"kind": "orders", "start": "bad-date", "end": "2026-11-29"},
            {
                "kind": "report_details",
                "start": "2026-11-23",
                "end": "2026-11-29",
                "report_id": -1,
            },
        ):
            failed = await client.call_tool(
                "get_wb_dataset", args, raise_on_error=False
            )
            assert failed.is_error
        assert len(requests) == count


async def test_agent_receives_wb_tool_result_and_continues(runtime):
    def respond(messages, info):
        returned = [
            p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
        ]
        if not returned:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "get_wb_dataset",
                        {"kind": "orders", "start": "2026-11-23", "end": "2026-11-29"},
                        "wb-call",
                    )
                ]
            )
        payload = returned[-1].content
        assert isinstance(payload, WBDataset)
        assert payload.status == "complete"
        assert (
            payload.aggregates["order_counts"]["orders_total_including_cancelled"] == 4
        )
        return ModelResponse(
            parts=[TextPart("Демонстрационные данные: 4 заказанные единицы.")]
        )

    agent = Agent(FunctionModel(respond), tools=runtime.tools.agent_tools())
    result = await agent.run("Заказы за 23–29 ноября 2026")
    assert "4" in result.output
    returned = [
        p
        for m in result.all_messages()
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    ]
    assert len(returned) == 1
    assert returned[0].tool_name == "get_wb_dataset"
