"""Ручной smoke локальной LLM с mock-розницей, не эксперимент RES-001."""

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from pydantic_ai.messages import ToolCallPart

from src.analytics.onec_grounding import POLICY, onec_parts
from src.analytics.wb_grounding import tool_pairs_complete
from src.llm import ChatSettings, ReplyStatus, stream_reply


async def check() -> bool:
    """Проверить реальные tool calls на синтетике и сохранить трассу в data/.

    Локальный API модели обязателен. Рабочие пути/ключи 1С и WB не используются;
    изолированные SQLite создаются в новом каталоге. При недоступной модели
    результат blocked. Данные в 1С не отправляются. Вывод не содержит секретов.
    """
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
        for prompt, expected in [
            (
                "Покажи сводку розницы 1С за неделю с 2026-11-30. Получи данные инструментом.",
                "complete",
            ),
            (
                "Покажи сводку розницы 1С за неделю с 2026-12-07. Получи данные инструментом и укажи ограничения.",
                "unavailable",
            ),
        ]:
            history, state, chunks = [], ReplyStatus(), []
            started = time.monotonic()
            item = {"prompt": prompt}
            try:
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
                good = any(
                    isinstance(p, dict)
                    and p.get("kind") == "onec_retail"
                    and p.get("status") == expected
                    for p in payloads
                )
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
                item.update(passed=False, error_type=type(error).__name__)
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
    raise SystemExit(0 if asyncio.run(check()) else 1)
