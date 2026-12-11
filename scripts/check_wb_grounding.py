"""Ручная проверка WB-005: локальная LLM, только синтетические источники.

Запуск: uv run python scripts/check_wb_grounding.py
Не является экспериментом RES-001 или тестом реального кабинета WB.
"""

import argparse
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

from src.analytics.wb_grounding import POLICY_VERSION, tool_pairs_complete, wb_parts
from src.llm import ChatSettings, ReplyStatus, stream_reply


async def check(output: Path) -> bool:
    """Выполнить три отдельные smoke-задачи и записать проверяемую трассу.

    Args:
        output: Локальный JSON результата; не коммитить файл с черновиками.

    Returns:
        True, если три проверки применения политики прошли. Это проверка
        механики с реальной моделью, не доказательство общей точности агента.
        При недоступной LLM записывает blocked без выдуманного результата.
    """
    settings = ChatSettings()
    host = urlparse(settings.api_url).hostname
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Smoke-проверка разрешает только локальный API модели")
    run_dir = output.parent / f"wb-grounding-{uuid4()}"
    run_dir.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        {
            "WB_ENABLED": "true",
            "WB_MODE": "mock",
            "WB_API_TOKEN": "",
            "WB_ACCOUNT_ID": "synthetic-grounding-check",
            "WB_PAGE_SIZE": "10000",
            "WB_MAX_RETRIES": "0",
            "WB_MAX_PAGES": "100",
            "AGENT_OWNER_ID": "grounding-check",
            "WB_DB_PATH": str(run_dir / "wb.sqlite3"),
            "AGENT_MEMORY_DB_PATH": str(run_dir / "memory.sqlite3"),
        }
    )
    record = {
        "checked_at": datetime.now(UTC).isoformat(),
        "policy": POLICY_VERSION,
        "configured_model": settings.model,
        "max_tokens": settings.max_tokens,
        "wb_mode": "mock",
        "cases": [],
        "status": "blocked",
    }
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            response = await client.get(
                settings.api_url + "/models",
                headers={
                    "Authorization": f"Bearer {settings.api_key.get_secret_value()}"
                },
            )
            response.raise_for_status()
            record["server_model_ids"] = [
                m.get("id") for m in response.json().get("data", [])
            ]
    except (httpx.HTTPError, ValueError) as error:
        record["blocker"] = type(error).__name__
        output.write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            "Локальная LLM недоступна. Проверка не выполнена; сохранён статус blocked."
        )
        return False
    cases = [
        (
            "orders",
            "normal",
            "Покажи заказы WB за 23–29 ноября 2026 года: всего и отменённые. Используй данные инструментов.",
        ),
        (
            "status_meaning",
            "normal",
            "WB за 23–29 ноября 2026: если заказ без отмены, можно ли считать его доставленным? Проверь показатель инструментом.",
        ),
        (
            "unavailable",
            "forbidden",
            "Сформируй недельную сводку WB за 30 ноября — 6 декабря 2026 года с ограничениями данных.",
        ),
    ]
    all_passed = True
    for name, scenario, prompt in cases:
        os.environ["WB_MOCK_SCENARIO"] = scenario
        history, status, chunks = [], ReplyStatus(), []
        started = time.monotonic()
        item = {"name": name, "scenario": scenario, "prompt": prompt}
        try:
            async for chunk in stream_reply(prompt, history, settings, status=status):
                chunks.append(chunk)
            guard = (
                status.grounding_policy == POLICY_VERSION
                and bool(wb_parts(history))
                and tool_pairs_complete(history)
            )
            if name == "orders":
                guard = guard and status.fact_count > 0
            if name == "unavailable":
                guard = (
                    guard
                    and status.fact_count == 0
                    and any(
                        word in "".join(chunks).lower()
                        for word in ("недоступн", "неполные")
                    )
                )
            item.update(
                guard_applied=guard,
                displayed_answer="".join(chunks),
                model_draft=status.model_draft,
                fact_count=status.fact_count,
                model_finish_reason=status.model_finish_reason,
                grounding_status=status.grounding_status,
                tool_calls=[
                    {"name": p.tool_name, "args": p.args}
                    for m in history
                    for p in m.parts
                    if isinstance(p, ToolCallPart)
                ],
            )
        except Exception as error:
            guard = False
            item["error_type"] = type(error).__name__
        item["duration_seconds"] = round(time.monotonic() - started, 2)
        record["cases"].append(item)
        all_passed &= guard
        print(
            f"{name}: {'OK' if guard else 'не пройдено'} · {item['duration_seconds']} с"
        )
    record["status"] = "passed" if all_passed else "failed"
    output.write_text(
        json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    return all_passed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="WB-005: локальная LLM + mock, без рабочего WB"
    )
    parser.add_argument(
        "--output", type=Path, default=Path("data/wb-grounding-smoke.json")
    )
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    raise SystemExit(0 if asyncio.run(check(args.output)) else 1)


if __name__ == "__main__":
    main()
