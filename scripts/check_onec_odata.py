"""Проверить реальный инструмент OData через MCP или локальный чат."""

import argparse
import asyncio
import json
import os
from datetime import date

from fastmcp import Client

from src.agent.runtime import create_runtime
from src.analytics.onec_grounding import onec_parts
from src.integrations.onec.odata import ODATA_TOOL, ODATA_WEEK_TOOL, ODataReceiptProbe
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.mcp.server import create_server
from src.reports.onec_odata import ODataWeekReports, ODataWeekResult


async def check(args: argparse.Namespace) -> int:
    """Запустить явно выбранный дневной или недельный пилот OData."""
    os.environ["ONEC_ODATA_ENABLED"] = "true"
    if args.week_start:
        tool, parameter, date_value = ODATA_WEEK_TOOL, "week_start", args.week_start
        os.environ["ONEC_ODATA_PILOT_WEEK_START"] = date_value.isoformat()
        prompt = (
            f"Покажи недельную пилотную выручку розницы рабочей 1С через OData "
            f"за неделю с {date_value:%d.%m.%Y}. Используй {tool} с week_start "
            f"{date_value.isoformat()}."
        )
    else:
        tool, parameter, date_value = ODATA_TOOL, "day", args.day
        os.environ["ONEC_ODATA_PILOT_DAY"] = date_value.isoformat()
        prompt = (
            f"Проверь реальное подключение к 1С через OData за {date_value:%d.%m.%Y}. "
            "Покажи количество проведённых чеков продажи и возврата."
        )
    if args.agent:
        settings = ChatSettings(
            _env_file=None,
            provider="compatible",
            base_url=f"http://127.0.0.1:{args.port}/v1",
            api_key="local",
            model=args.model,
            max_tokens=1024,
            timeout_seconds=150 if args.week_start else 90,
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
        matches = [p for p in onec_parts(history) if p.tool_name == tool]
        if not matches:
            print("Локальная модель не получила результат инструмента OData.")
            return 1
        payload = (
            json.loads(matches[-1].content)
            if isinstance(matches[-1].content, str)
            else matches[-1].content
        )
        if status.fact_count:
            print(answer)
    else:
        async with Client(create_server(create_runtime())) as client:
            result = await client.call_tool(tool, {parameter: date_value.isoformat()})
            payload = result.structured_content
    if args.week_start:
        result = ODataWeekResult.model_validate(payload)
        if result.report is None:
            print(f"Недельный пилот недоступен ({result.issue}).")
            return 1
        runtime = create_runtime()
        reports = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
        restored = await reports.get(result.report.report_id)
        if restored != result.report or (
            args.agent and status.onec_odata_report_id != restored.report_id
        ):
            print("Локальный снимок не удалось подтвердить.")
            return 1
        print(f"Снимок {restored.report_id} прочитан из локальной SQLite.")
        return int(restored.audit.candidate is None)
    probe = ODataReceiptProbe.model_validate(payload)
    print(probe.model_dump_json(indent=2))
    return int(probe.status != "complete")


def main() -> int:
    """Принять дату пилота и режим проверки, не копируя доступы из .env."""
    parser = argparse.ArgumentParser(description=__doc__)
    period = parser.add_mutually_exclusive_group(required=True)
    period.add_argument("--day", type=date.fromisoformat)
    period.add_argument("--week-start", type=date.fromisoformat)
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
