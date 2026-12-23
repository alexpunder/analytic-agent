"""Локальный MCP-сервер: uv run python -m src.mcp.server (stdio)."""

from fastmcp import FastMCP
from fastmcp.tools import Tool

from src.agent.runtime import AgentRuntime, create_runtime


def create_server(runtime: AgentRuntime | None = None) -> FastMCP:
    if runtime is None:
        runtime = create_runtime()
        from src.integrations.marketplaces.config import MarketplaceSettings

        if MarketplaceSettings().rask_mode == "live":
            from dataclasses import replace

            from src.tools.working_owners import working_chat_tools

            runtime = replace(runtime, tools=working_chat_tools(runtime))
    server = FastMCP("Analytic Agent")
    for definition in runtime.tools.definitions:
        annotations = {"readOnlyHint": definition.read_only}
        if definition.creates_local_snapshot:
            annotations.update(
                destructiveHint=False,
                idempotentHint=definition.idempotent,
                openWorldHint=definition.open_world,
            )
        server.add_tool(
            Tool.from_function(
                definition.function,
                annotations=annotations,
            )
        )
    return server


if __name__ == "__main__":
    create_server().run(transport="stdio")
