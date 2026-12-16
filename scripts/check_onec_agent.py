"""Ручной smoke локальной LLM с mock-розницей, не эксперимент RES-001."""

import argparse
import asyncio
import hashlib
import json
import os
import time
import traceback
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from pydantic import ValidationError
from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ToolCallPart

from src.analytics.onec_grounding import POLICY, onec_parts
from src.analytics.onec_shipments import ChannelResult
from src.analytics.wb_grounding import tool_pairs_complete
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.tools.onec import RetailView


def _matches_case(payload, expected: str, channel: str | None) -> bool:
    """Проверить период и независимые demo-эталоны, а не только факт tool call."""
    try:
        if channel is None:
            view = RetailView.model_validate(payload)
            week = "2026-11-30" if expected == "complete" else "2026-12-07"
            if str(view.week_start) != week or view.status != expected:
                return False
            if expected == "unavailable":
                return bool(view.metrics) and all(
                    point.value is None for point in view.metrics.values()
                )
            values = {key: point.value for key, point in view.metrics.items()}
            reference = {
                "revenue": Decimal("1600.10"),
                "sale_checks": Decimal(2),
                "units": Decimal(2),
                "cost": None,
                "profit": None,
            }
        else:
            view = ChannelResult.model_validate(payload)
            if (
                view.channel != channel
                or str(view.period.start) != "2026-11-30"
                or str(view.period.end) != "2026-12-06"
                or view.status != expected
            ):
                return False
            values = view.metrics
            reference = {
                "online": {"revenue": Decimal(1400), "shipment_documents": Decimal(1)},
                "wholesale": {"revenue": Decimal(2100), "unique_clients": Decimal(6)},
                "golden_apple": {
                    "revenue": Decimal(2000),
                    "shipment_documents": Decimal(1),
                },
                "production": {
                    "output_units": Decimal(175),
                    "hours": None,
                    "estimated_labor": None,
                },
            }.get(channel)
            if reference is None:
                return False
        return all(
            key in values and values[key] == value for key, value in reference.items()
        )
    except (ValidationError, TypeError, ValueError):
        return False


async def check(case: str | None = None, repeat: int = 1) -> bool:
    """Проверить реальные tool calls на синтетике и сохранить трассу в data/.

    Локальный API модели обязателен. Рабочие пути/ключи 1С и WB не используются;
    изолированные SQLite создаются в новом каталоге. При недоступной модели
    результат blocked. Данные в 1С не отправляются. Вывод не содержит секретов.

    Args:
        case: None для шести случаев либо retail/unavailable/online/wholesale/
            golden_apple/production для диагностики одного сценария.
        repeat: Число отдельных диагностических повторов, 1–3; не эксперимент ВКРС.
    """
    if repeat not in (1, 2, 3) or case not in {
        None,
        "retail",
        "unavailable",
        "online",
        "wholesale",
        "golden_apple",
        "production",
    }:
        raise ValueError("Неизвестный сценарий или недопустимое число повторов")
    settings = ChatSettings()
    if urlparse(settings.api_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Разрешён только локальный API модели")
    directory = Path("data") / f"onec-agent-{uuid4()}"
    directory.mkdir(parents=True)
    os.environ.update(
        {
            "ONEC_ENABLED": "true",
            "ONEC_MODE": "mock",
            "ONEC_ACCESS_TOKEN": "",
            "ONEC_DATABASE_ID": "synthetic-agent-check",
            "ONEC_DB_PATH": str(directory / "onec.sqlite3"),
            "AGENT_OWNER_ID": "onec-smoke",
            "AGENT_MEMORY_DB_PATH": str(directory / "memory.sqlite3"),
            "WB_ENABLED": "false",
        }
    )
    record = {
        "checked_at": datetime.now(UTC).isoformat(),
        "model": settings.model,
        "policy": POLICY,
        "max_tokens": settings.max_tokens,
        "status": "blocked",
        "cases": [],
        "verification_version": "onec-smoke-v2",
        "package_versions": {
            name: version(name) for name in ("pydantic-ai-slim", "fastmcp")
        },
        "methodology_versions": [
            "onec-retail-demo-v1",
            "onec-shipments-demo-v1",
            "onec-production-demo-v1",
        ],
        "source_hashes": {
            name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
            for name in (
                "src/tools/onec.py",
                "src/analytics/onec_grounding.py",
                "skills/onec_retail/skill.toml",
                "skills/onec_retail/instructions.md",
            )
        },
        "sampling_parameters": "server_defaults_not_verified",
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
            record["server_model_ids"] = [
                x.get("id") for x in response.json().get("data", [])
            ]
    except (httpx.HTTPError, ValueError) as error:
        record["error_type"] = type(error).__name__
    else:
        cases = [
            (
                "Покажи сводку розницы 1С за неделю с 2026-11-30. Получи данные инструментом.",
                "complete",
                None,
            ),
            (
                "Покажи сводку розницы 1С за неделю с 2026-12-07. Получи данные инструментом и укажи ограничения.",
                "unavailable",
                None,
            ),
            (
                "Покажи выручку интернет-магазина в 1С за неделю с 2026-11-30, получи данные инструментом.",
                "complete",
                "online",
            ),
            (
                "Покажи сводку опта 1С за неделю с 2026-11-30, получи данные инструментом.",
                "complete",
                "wholesale",
            ),
            (
                "Покажи отгрузки Золотого яблока (ЗЯ) в 1С за неделю с 2026-11-30, получи данные инструментом.",
                "complete",
                "golden_apple",
            ),
            (
                "Покажи выпуск производства в 1С за неделю с 2026-11-30, получи данные инструментом.",
                "complete",
                "production",
            ),
        ]
        for prompt, expected, channel in cases * repeat:
            if (
                case is not None
                and (channel or ("retail" if expected == "complete" else "unavailable"))
                != case
            ):
                continue
            history, state, chunks = [], ReplyStatus(), []
            started = time.monotonic()
            item = {"prompt": prompt}
            captured = []
            try:
                with capture_run_messages() as captured:
                    async for delta in stream_reply(
                        prompt, history, settings, status=state
                    ):
                        chunks.append(delta)
                parts = onec_parts(history)
                payloads = [
                    p.content.model_dump(mode="json")
                    if hasattr(p.content, "model_dump")
                    else p.content
                    for p in parts
                ]
                good = any(_matches_case(p, expected, channel) for p in payloads)
                item.update(
                    passed=bool(
                        good
                        and tool_pairs_complete(history)
                        and state.grounding_policy == POLICY
                    ),
                    answer="".join(chunks),
                    draft=state.model_draft,
                    tools=[
                        {"name": p.tool_name, "args": p.args}
                        for m in history
                        for p in m.parts
                        if isinstance(p, ToolCallPart)
                    ],
                )
            except Exception as error:
                item.update(
                    passed=False,
                    error_type=type(error).__name__,
                    error_frames=[
                        {
                            "file": Path(frame.filename).name,
                            "function": frame.name,
                            "line": frame.lineno,
                        }
                        for frame in traceback.extract_tb(error.__traceback__)[-6:]
                    ],
                    tools=[
                        {"name": p.tool_name, "args": p.args}
                        for m in captured
                        for p in m.parts
                        if isinstance(p, ToolCallPart)
                    ],
                )
            item["seconds"] = round(time.monotonic() - started, 2)
            record["cases"].append(item)
            print(json.dumps({"passed": item["passed"], "seconds": item["seconds"]}))
        record["status"] = (
            "passed" if all(c["passed"] for c in record["cases"]) else "failed"
        )
    output = directory / "result.json"
    output.write_text(
        json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(json.dumps({"status": record["status"], "output": str(output)}))
    return record["status"] == "passed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Локальная модель и нормализованная синтетика 1С"
    )
    parser.add_argument(
        "--case",
        choices=(
            "retail",
            "unavailable",
            "online",
            "wholesale",
            "golden_apple",
            "production",
        ),
    )
    parser.add_argument("--repeat", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(check(args.case, args.repeat)) else 1)
