"""Локальный MCP-сервер: uv run python -m src.mcp.server (stdio)."""

from fastmcp import FastMCP
from fastmcp.tools import Tool

from src.agent.runtime import AgentRuntime, create_runtime


def create_server(runtime: AgentRuntime | None = None) -> FastMCP:
    runtime = runtime or create_runtime()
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
