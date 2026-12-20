"""Проверка локальной модели на запросе демонстрационного отчёта."""

import argparse
import asyncio
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from pydantic_ai.messages import ToolCallPart

from src.agent.runtime import create_runtime
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.reports.owners.grounding import POLICY

PROMPT = (
    "Сформируй демонстрационный недельный отчёт руководителю за 30 ноября 2026 года."
)


async def check(*, tool_call_only: bool = False) -> bool:
    """Записать трассу запроса и проверить инструмент либо инструмент вместе с резюме."""
    settings = ChatSettings()
    if urlparse(settings.api_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Для проверки требуется локальный API модели")
    prompt = PROMPT
    if tool_call_only:
        prompt += (
            ' Вызови create_owner_report с аргументами {"week_start":"2026-11-30"}.'
        )
    directory = (Path("data") / f"owners-agent-{uuid4()}").resolve()
    directory.mkdir(parents=True)
    os.environ.update(
        AGENT_OWNER_REPORTS_ENABLED="true",
        AGENT_OWNER_REPORTS_DB_PATH=str(directory / "owners.sqlite3"),
        AGENT_OWNER_ID="owners-smoke",
        AGENT_MEMORY_DB_PATH=str(directory / "memory.sqlite3"),
        WB_ENABLED="true",
        WB_MODE="mock",
        WB_ACCOUNT_ID="owners-smoke",
        WB_API_TOKEN="",
        WB_MOCK_SCENARIO="normal",
        WB_DB_PATH=str(directory / "wb.sqlite3"),
        ONEC_ENABLED="true",
        ONEC_MODE="mock",
        ONEC_DATABASE_ID="owners-smoke",
        ONEC_ACCESS_TOKEN="",
        ONEC_MOCK_SCENARIO="normal",
        ONEC_DB_PATH=str(directory / "onec.sqlite3"),
    )
    trace = {
        "started_at": datetime.now(UTC).isoformat(),
        "model": settings.model,
        "max_tokens": settings.max_tokens,
        "packages": {name: version(name) for name in ("pydantic-ai-slim", "fastmcp")},
        "policy": POLICY,
        "case": prompt,
        "criterion": "tool_call" if tool_call_only else "grounded_summary",
        "status": "blocked",
    }
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get(
                settings.api_url + "/models",
                headers={
                    "Authorization": f"Bearer {settings.api_key.get_secret_value()}"
                },
            )
            response.raise_for_status()
    except httpx.HTTPError as exc:
        trace["reason"] = type(exc).__name__
    else:
        trace["status"] = "failed"
        history, status = [], ReplyStatus()
        try:
            trace["answer"] = "".join(
                [
                    chunk
                    async for chunk in stream_reply(
                        prompt, history, settings, status=status
                    )
                ]
            )
            trace["calls"] = [
                {"tool": p.tool_name, "args": p.args}
                for message in history
                for p in message.parts
                if isinstance(p, ToolCallPart)
            ]
            trace["reply"] = asdict(status)
            service = create_runtime().owner_reports
            report = (
                await service.get(status.owner_report_id)
                if status.owner_report_id
                else None
            )
            tool_verified = bool(
                report
                and report.context.request.week_start.isoformat() == "2026-11-30"
                and any(
                    call["tool"] == "create_owner_report" for call in trace["calls"]
                )
            )
            summary_verified = bool(
                tool_verified
                and status.grounding_policy == POLICY
                and status.fact_count
                and "Показано шаблонное резюме" not in trace["answer"]
            )
            trace["tool_call_verified"] = tool_verified
            trace["summary_verified"] = summary_verified
            passed = tool_verified if tool_call_only else summary_verified
            if passed:
                trace["status"] = "passed"
        except Exception as exc:
            trace["reason"] = type(exc).__name__
    trace["finished_at"] = datetime.now(UTC).isoformat()
    path = directory / "trace.json"
    path.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{trace['status']}: {path}")
    return trace["status"] == "passed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tool-call-only",
        action="store_true",
        help="Проверить фактический вызов и готовый mock-отчёт. Выбор фактов в резюме оценивается отдельно.",
    )
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(check(tool_call_only=args.tool_call_only)) else 1)
