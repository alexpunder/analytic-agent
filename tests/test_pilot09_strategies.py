import json

import httpx2
import pytest

from scripts.pilot09.strategies import example
from src.agent import strategy_search
from src.agent.yandex import YandexSettings, yandex_provider


@pytest.mark.anyio
@pytest.mark.parametrize("finish", ["length", "stop"])
async def test_proposal_can_use_budget_but_rejects_truncation(monkeypatch, finish):
    def handle(request):
        body = json.loads(request.content)
        assert 1000 <= body["max_completion_tokens"] <= 2048
        assert body["store"] is False
        assert request.headers["x-data-logging-enabled"] == "false"
        assert not body.get("tools")
        result = {"allocation": "adapt", "output_pct": 15, "reserve_weeks": 1}
        return httpx2.Response(
            200,
            json={
                "id": "answer",
                "model": "test",
                "created": 0,
                "object": "chat.completion",
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 900,
                    "total_tokens": 1020,
                },
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(result)},
                        "finish_reason": finish,
                    }
                ],
            },
        )

    def fake(settings):
        return yandex_provider(
            YandexSettings(api_key="demo", folder_id="a" * 20),
            transport=httpx2.MockTransport(handle),
        )

    monkeypatch.setattr(strategy_search, "yandex_provider", fake)
    snapshot, request = example(0)
    feedback = await strategy_search.investigate(snapshot, request)
    assert len(feedback.attempts) == (1 if finish == "length" else 2)
    assert feedback.usage["requests"] == len(feedback.attempts)
    assert feedback.usage["output_tokens"] == 900 * len(feedback.attempts)
