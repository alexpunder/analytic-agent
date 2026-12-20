"""Проверить реальный инструмент OData через MCP или локальный чат."""

import argparse
import asyncio
import json
import os
from datetime import date

from fastmcp import Client

from src.agent.runtime import create_runtime
from src.analytics.onec_grounding import onec_parts
from src.integrations.onec.odata import ODATA_TOOL, ODataReceiptProbe
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.mcp.server import create_server


async def check(args: argparse.Namespace) -> int:
    """Запустить только явно одобренный однодневный технический сценарий."""
    os.environ["ONEC_ODATA_ENABLED"] = "true"
    os.environ["ONEC_ODATA_PILOT_DAY"] = args.day.isoformat()
    if args.agent:
        settings = ChatSettings(
            _env_file=None,
            base_url=f"http://127.0.0.1:{args.port}/v1",
            api_key="local",
            model=args.model,
            max_tokens=1024,
            timeout_seconds=90,
        )
        prompt = (
            f"Проверь реальное подключение к 1С через OData за {args.day:%d.%m.%Y}. "
            "Покажи количество проведённых чеков продажи и возврата."
        )
        history, status = [], ReplyStatus()
        answer = "".join(
            [
                chunk
                async for chunk in stream_reply(
                    prompt, history, settings, status=status
                )
            ]
        )
        matches = [p for p in onec_parts(history) if p.tool_name == ODATA_TOOL]
        if not matches:
            print("Локальная модель не получила результат инструмента OData.")
            return 1
        probe = ODataReceiptProbe.model_validate(
            json.loads(matches[-1].content)
            if isinstance(matches[-1].content, str)
            else matches[-1].content
        )
        if status.fact_count:
            print(answer)
    else:
        async with Client(create_server(create_runtime())) as client:
            result = await client.call_tool(ODATA_TOOL, {"day": args.day.isoformat()})
            probe = ODataReceiptProbe.model_validate(result.structured_content)
    print(probe.model_dump_json(indent=2))
    return int(probe.status != "complete")


def main() -> int:
    """Принять дату пилота и режим проверки, не копируя доступы из .env."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument(
        "--agent", action="store_true", help="Проверить выбор инструмента моделью"
    )
    parser.add_argument("--model", default="qwen3-4b-smoke")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    try:
        return asyncio.run(check(args))
    except Exception as exc:
        print(f"Проверка остановилась: {type(exc).__name__}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
