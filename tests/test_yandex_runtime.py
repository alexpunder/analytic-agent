"""Проверки рабочего контракта Qwen4 без сетевых вызовов."""

import asyncio
import json

import httpx2
import pytest
from pydantic_ai import models

from src.agent.yandex import (
    COMPLETIONS_URL,
    YandexSettings,
    require_ai_studio,
    yandex_provider,
)
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.reports.owners.models import ReportRunRef, WeekPeriod
from src.reports.owners.summary import OwnerReportView, ReportFactView
from src.tools.registry import ToolRegistry


def test_yandex_discussion_runs_the_tool_and_selects_only_confirmed_facts(monkeypatch):
    requests = []
    tools = ToolRegistry()

    async def get_report_facts() -> OwnerReportView:
        return OwnerReportView(
            run=ReportRunRef(
                id="test-report",
                revision=1,
                status="ready",
                data_status="partial",
                mode="hybrid",
                period=WeekPeriod(start="2026-12-14", end="2026-12-20"),
            ),
            facts=(
                ReportFactView(
                    id="test-fact",
                    section="Розница",
                    text="Выручка 100 ₽",
                    source_refs=("test-source",),
                ),
            ),
        )

    tools.register(get_report_facts)

    def handle(request):
        assert str(request.url) == COMPLETIONS_URL
        assert request.headers["x-data-logging-enabled"] == "false"
        payload = json.loads(request.content)
        assert payload["store"] is False
        assert payload["model"] == "gpt://b1g00000000000000000/qwen4-35b-a3b"
        requests.append(payload)
        if len(requests) == 1:
            assert [tool["function"]["name"] for tool in payload["tools"]] == [
                "get_report_facts"
            ]
            assert "response_format" not in payload
            message = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call1",
                        "type": "function",
                        "function": {"name": "get_report_facts", "arguments": "{}"},
                    }
                ],
            }
            reason = "tool_calls"
        else:
            assert len(requests) == 2
            assert payload["response_format"]["type"] == "json_schema"
            assert payload["tool_choice"] == "none"
            assert any(
                row["role"] == "tool" and "100" in row["content"]
                for row in payload["messages"]
            )
            message = {"role": "assistant", "content": '{"fact_ids":["test-fact"]}'}
            reason = "stop"
        return httpx2.Response(
            200,
            json={
                "id": "synthetic-completion",
                "object": "chat.completion",
                "created": 0,
                "model": payload["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": reason}],
                "usage": {
                    "prompt_tokens": 30,
                    "completion_tokens": 5,
                    "total_tokens": 35,
                },
            },
        )

    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    monkeypatch.setenv("PYDANTIC_AI_NO_BANNER", "1")
    monkeypatch.setenv("YANDEX_AISTUDIO_API_KEY", "synthetic-key")
    monkeypatch.setenv("YANDEX_AISTUDIO_FOLDER_ID", "b1g00000000000000000")
    monkeypatch.setattr("src.llm.discussion_tools", lambda *_: tools)
    monkeypatch.setattr(
        "src.llm.yandex_provider",
        lambda settings: yandex_provider(
            settings, transport=httpx2.MockTransport(handle)
        ),
    )

    async def run():
        status = ReplyStatus()
        answer = "".join(
            [
                part
                async for part in stream_reply(
                    "Какая выручка?",
                    [],
                    ChatSettings(provider="yandex", _env_file=None),
                    status=status,
                    report_id="test-report",
                )
            ]
        )
        assert "Выручка 100 ₽" in answer
        assert status.fact_count == 1
        assert status.model_usage == {
            "input_tokens": 60,
            "output_tokens": 10,
            "requests": 2,
        }

    asyncio.run(run())


def test_yandex_rejects_another_endpoint_and_missing_folder(monkeypatch):
    async def reject():
        with pytest.raises(ValueError, match="Chat Completions"):
            await require_ai_studio(
                httpx2.Request("POST", "https://example.test/v1/chat/completions")
            )

    asyncio.run(reject())
    monkeypatch.setenv("YANDEX_AISTUDIO_FOLDER_ID", "")
    with pytest.raises(ValueError, match="FOLDER_ID"):
        YandexSettings(_env_file=None, api_key="synthetic-key").credentials()
