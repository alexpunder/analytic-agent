"""Ручная проверка: локальная LLM → mock-tools WB/1С → Streamlit → история."""

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from pydantic_ai.messages import ToolCallPart
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.core.config import PROJECT_ROOT
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.service import WBService
from src.llm import ChatSettings
from src.reports.chat_charts import ChatChart, collect_chat_charts


def verify_saved_history() -> list[dict]:
    """Открыть свои диалоги из SQLite в новых AppTest-сессиях без LLM/API.

    Использует уже настроенную изолированную память smoke-процесса. Запрещает
    конструктор модели и операции сбора; сравнивает восстановленные JSON-снимки
    и число виджетов. Нет создания/обновления аналитических данных.
    """
    runtime = create_runtime()
    conversations = asyncio.run(runtime.memory.list_conversations())
    results = []

    def blocked(*args, **kwargs):
        raise AssertionError("Открытие истории вызвало модель или источник")

    with (
        patch("src.llm.OpenAIChatModel", blocked),
        patch.object(WBService, "load", blocked),
        patch.object(RetailService, "collect", blocked),
    ):
        for item in conversations:
            stored = asyncio.run(runtime.memory.load_conversation(item.id))
            expected = [c for m in stored.messages for c in m.get("charts", [])]
            restored = AppTest.from_file(
                PROJECT_ROOT / "src/main.py", default_timeout=20
            ).run()
            restored.selectbox(key="saved_conversation").set_value(item.id).run()
            restored.button(key="open_conversation").click().run()
            actual = [
                c for m in restored.session_state.messages for c in m.get("charts", [])
            ]
            results.append(
                {
                    "conversation_id": item.id,
                    "passed": bool(expected)
                    and not restored.exception
                    and actual == expected
                    and len(restored.get("plotly_chart")) == len(expected),
                }
            )
    return results


def check() -> bool:
    """Проверить два реальных запроса к локальной модели в изолированных SQLite.

    Одновременно включены оба набора инструментов, но только mode=mock; ключи
    источников очищены, .env не меняется. На каждый запрос создаётся новый диалог.
    Проверяются графики из настоящих возвратов, период и восстановление UI без
    модели/источников. AppTest проверяет виджеты; это не визуальный браузерный
    тест и не эксперимент RES-001. Трасса с draft/вызовами сохраняется в data/.

    Returns:
        True при двух успешных случаях, False при blocked/failed. Секреты и
        исходные настройки подключения не выводятся. Нет запросов к рабочим API.
    """
    settings = ChatSettings()
    if urlparse(settings.api_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Разрешён только локальный API модели")
    folder = PROJECT_ROOT / "data" / f"chat-visuals-{uuid4()}"
    folder.mkdir(parents=True)
    os.environ.update(
        {
            "WB_ENABLED": "true",
            "WB_MODE": "mock",
            "WB_API_TOKEN": "",
            "WB_ACCOUNT_ID": "visual-smoke",
            "WB_DB_PATH": str(folder / "wb.sqlite3"),
            "WB_MOCK_SCENARIO": "normal",
            "ONEC_ENABLED": "true",
            "ONEC_MODE": "mock",
            "ONEC_ACCESS_TOKEN": "",
            "ONEC_DATABASE_ID": "visual-smoke",
            "ONEC_DB_PATH": str(folder / "onec.sqlite3"),
            "AGENT_OWNER_ID": "visual-smoke",
            "AGENT_MEMORY_DB_PATH": str(folder / "memory.sqlite3"),
            "PYDANTIC_AI_NO_BANNER": "1",
        }
    )
    record = {
        "checked_at": datetime.now(UTC).isoformat(),
        "model": settings.model,
        "max_tokens": settings.max_tokens,
        "real_sources_used": False,
        "status": "blocked",
        "cases": [],
        "package_versions": {
            name: version(name) for name in ("streamlit", "plotly", "pydantic-ai-slim")
        },
    }
    output = folder / "result.json"

    def save():
        output.write_text(
            json.dumps(record, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )

    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            response = client.get(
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
        record["error_type"] = type(error).__name__
        save()
        print(json.dumps({"status": "blocked", "output": str(output)}))
        return False
    app = AppTest.from_file(
        PROJECT_ROOT / "src/main.py", default_timeout=settings.timeout_seconds + 30
    ).run()
    for source, prompt in (
        (
            "WB",
            "Покажи недельную сводку WB за неделю с 2026-11-30. Получи данные инструментом.",
        ),
        (
            "Розница 1С",
            "Покажи сводку розницы 1С за неделю с 2026-11-30. Получи данные инструментом.",
        ),
    ):
        item = {"source": source, "prompt": prompt, "passed": False}
        started = time.monotonic()
        try:
            if app.session_state.messages:
                next(b for b in app.button if b.label == "Новый диалог").click().run()
            app.chat_input[0].set_value(prompt).run()
            if app.exception:
                raise RuntimeError("Ошибка приложения")
            message = app.session_state.messages[-1]
            history = app.session_state.model_history
            charts = [ChatChart.model_validate(c) for c in message.get("charts", [])]
            valid = bool(charts) and any(c.source == source for c in charts)
            valid = valid and all(
                c.mode == "mock" and str(c.period.start) == "2026-11-30" for c in charts
            )
            valid = (
                valid
                and len(app.get("plotly_chart")) == len(charts)
                and not message.get("failed")
            )
            projected, _ = collect_chat_charts(history)
            valid = valid and projected == message.get("charts")

            def blocked(*args, **kwargs):
                raise AssertionError("Повторное открытие вызвало модель или источник")

            with (
                patch("src.llm.OpenAIChatModel", blocked),
                patch.object(WBService, "load", blocked),
                patch.object(RetailService, "collect", blocked),
            ):
                app.run()
                valid = (
                    valid
                    and not app.exception
                    and len(app.get("plotly_chart")) == len(charts)
                )
            item.update(
                passed=bool(valid),
                answer=message.get("content"),
                draft=message.get("model_draft"),
                grounding=message.get("grounding"),
                charts=message.get("charts"),
                tools=[
                    {"name": p.tool_name, "args": p.args}
                    for m in history
                    for p in m.parts
                    if isinstance(p, ToolCallPart)
                ],
            )
        except Exception as error:
            item["error_type"] = type(error).__name__
        item["seconds"] = round(time.monotonic() - started, 2)
        record["cases"].append(item)
        record["status"] = "running"
        save()
        print(
            json.dumps(
                {
                    "source": source,
                    "passed": item["passed"],
                    "seconds": item["seconds"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    record["saved_history"] = verify_saved_history()
    record["status"] = (
        "passed"
        if all(c["passed"] for c in record["cases"])
        and bool(record["saved_history"])
        and all(c["passed"] for c in record["saved_history"])
        else "failed"
    )
    save()
    print(json.dumps({"status": record["status"], "output": str(output)}))
    return record["status"] == "passed"


if __name__ == "__main__":
    raise SystemExit(0 if check() else 1)
