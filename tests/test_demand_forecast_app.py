"""Проверки чтения готового прогноза в интерфейсе и чате."""

from datetime import date
from pathlib import Path

import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.analytics.demand_forecast import build_demand_forecast
from src.analytics.demand_history import DemandHistoryInput
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.reports.demand_forecast import POLICY, TOOL_NAME, forecast_parts
from src.ui.demand_forecast import PAGE

APP_PATH = Path(__file__).resolve().parents[1] / "src" / "main.py"


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    history = DemandHistoryInput.model_validate(
        {
            "source_revision": "demo-forecast",
            "mode": "synthetic",
            "channel": "retail",
            "skus": ["A"],
            "start": "2026-09-07",
            "end_exclusive": "2026-09-21",
            "movements": [
                {
                    "row_id": "sale:1",
                    "sku": "A",
                    "day": "2026-09-07",
                    "kind": "sale",
                    "units": "8",
                },
                {
                    "row_id": "sale:2",
                    "sku": "A",
                    "day": "2026-09-14",
                    "kind": "sale",
                    "units": "10",
                },
            ],
            "complete_weeks": [
                {"sku": "A", "week_start": "2026-09-07"},
                {"sku": "A", "week_start": "2026-09-14"},
            ],
        }
    )
    result = build_demand_forecast(history, date(2026, 9, 14), 1, actuals=history)
    path = tmp_path / "forecast.json"
    path.write_text(result.model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("AGENT_DEMAND_FORECAST_PATH", str(path))
    return path


def test_forecast_page_reads_local_snapshot(snapshot):
    app = AppTest.from_file(str(APP_PATH))
    app.session_state["app_section"] = PAGE
    app.run()
    assert not app.exception
    assert app.title[0].value == PAGE
    assert app.dataframe[0].value.to_dict("records") == [
        {"Неделя": "2026-09-14", "Факт, шт.": "10", "Прогноз, шт.": "8"}
    ]


@pytest.mark.anyio
async def test_chat_answers_from_snapshot_instead_of_model_draft(snapshot, monkeypatch):
    runtime = create_runtime()

    async def generate(messages, info):
        if not forecast_parts(messages):
            yield {
                0: DeltaToolCall(
                    name=TOOL_NAME, json_args='{"sku":"A"}', tool_call_id="forecast"
                )
            }
            return
        yield "Неподтверждённое число 999777 шт."

    monkeypatch.setattr("src.llm.create_runtime", lambda: runtime)
    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *args, **kwargs: FunctionModel(stream_function=generate),
    )
    history, status = [], ReplyStatus()
    response = [
        part
        async for part in stream_reply(
            "Покажи прогноз продаж",
            history,
            ChatSettings(_env_file=None),
            status=status,
        )
    ]
    assert len(response) == 1
    assert "Прогноз за период 8 шт." in response[0]
    assert "999777" not in response[0]
    assert status.grounding_policy == POLICY
    assert status.fact_count == 1
    assert forecast_parts(history)


@pytest.mark.anyio
async def test_forecast_prevents_sending_local_snapshot_to_remote_model(snapshot):
    with pytest.raises(ValueError, match="только с локальной моделью"):
        async for _ in stream_reply(
            "Покажи прогноз продаж",
            [],
            ChatSettings(_env_file=None, base_url="https://model.example.test/v1"),
        ):
            pytest.fail("Запрос к удалённой модели вышел за пределы локального контура")
