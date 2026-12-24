"""Рабочие схемы, навыки и границы доступа ассистента."""

from dataclasses import replace

import pytest

from src.agent.runtime import create_runtime
from src.mcp.server import create_server
from src.tools.working_owners import working_chat_tools


@pytest.mark.anyio
async def test_working_capabilities_match_published_schemas(monkeypatch):
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("ONEC_ENABLED", "true")
    runtime = create_runtime()
    tools = working_chat_tools(runtime)
    defs = {item.name: item.function for item in tools.definitions}
    assert not any(
        name.startswith(("get_wb", "get_onec", "search_memory")) for name in defs
    )
    assert defs["get_capabilities"]()["tools"] == tools.names
    for skill in defs["list_skills"]():
        assert not defs["read_skill"](skill.name).unavailable_tools
    server = create_server(replace(runtime, tools=tools))
    published = {t.name: t for t in await server.list_tools()}
    for t in tools.agent_tools():
        assert t.name in published and t.description and published[t.name].description
        assert (
            t.function_schema.json_schema["properties"].keys()
            == published[t.name].parameters["properties"].keys()
        )
    assert "refresh" in published["create_owner_report"].parameters["properties"]
    assert "selection" in published["get_owner_report"].parameters["properties"]
