"""Визуализация результатов тех же прикладных инструментов, без сети и модели."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, ToolReturnPart

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.chat.actions import archive, discuss
from src.chat.charts import revenue_trend
from src.chat.messages import Message, new_dialog
from src.chat.summaries import run_card, summary_cards
from src.chat.turn import Chat
from src.chat.visuals import builders
from src.reports.owners.focus import report_focus
from src.reports.owners.models import MonthPeriod
from src.tools.working_owners import working_chat_tools


def test_dates_bounded_and_no_zero_fill():
    end = date(2026, 1, 31)
    period = MonthPeriod(kind="month", start=end.replace(day=1), end=end)
    report = SimpleNamespace(
        context=SimpleNamespace(periods=SimpleNamespace(current=period)),
        revenue_trend={"wb": {end: 0, end - timedelta(days=2): 100, period.start: 80}},
    )
    chart = revenue_trend(report)
    assert chart.kind == "line" and "30" in chart.title
    values = chart.series["Wildberries"]
    assert len(values) == 30 and period.start.isoformat() not in values
    assert list(values.values())[-3:] == ["100", None, "0"]


@pytest.mark.anyio
async def test_summary_from_card_and_archive():
    with synthetic() as state:
        runtime = create_runtime()
        answer = await run_card(runtime, summary_cards()[0], [])
        assert answer.highlights[0].value == "300"
        assert answer.highlights[1].signed
        assert answer.plots[0].series["Выбранный период"] == {
            "Wildberries": "200",
            "Ozon": "100",
        }
        state.fail = True
        run = (await archive(runtime.settings).recent_ready())[0]
        dialog = await discuss(runtime, run)
        restored = Message.model_validate(dialog.messages[-1])
        assert (
            restored.plots == answer.plots and restored.highlights == answer.highlights
        )
        assert state.collections == 1


@pytest.mark.anyio
async def test_only_final_tool_result_is_shown(monkeypatch):
    async def stream(prompt, history, settings, **kwargs):
        tools = working_chat_tools(kwargs["runtime"], report_focus(history))
        functions = {t.name: t.function for t in tools.definitions}

        async def call(name, **args):
            view = await functions[name](**args)
            history.append(
                ModelRequest(parts=[ToolReturnPart(name, view.model_dump_json())])
            )
            return view

        view = await call("compare_revenue", baseline="previous")
        if "товар" in prompt:
            view = await call(
                "analyze_products",
                action="rank",
                channel="wb",
                sort_by="units",
                limit=5,
            )
        if "динамика" in prompt:
            view = await call(
                "analyze_products", action="trend", channel="wb", query="TEA6"
            )
        yield view.notice or "Сравнение"

    monkeypatch.setattr("src.chat.turn.stream_reply", stream)
    with synthetic() as state:
        runtime = create_runtime()
        chat = Chat(runtime, new_dialog())
        await run_card(runtime, summary_cards()[0], chat.dialog.history)
        answer = await chat.ask("Сравни с прошлой неделей")
        assert answer.plots, answer.saved()
        assert answer.plots[0].series["База сравнения"]["Wildberries"] == "225"
        result = await chat.ask("Пять товаров")
        assert builders.get() is None and len(result.plots) == 1
        assert list(result.plots[0].series["Реализация"].values()) == [
            "6",
            "5",
            "4",
            "3",
            "2",
        ]
        assert not (await chat.ask("Пять товаров без графиков")).plots
        trend = await chat.ask("динамика товара")
        assert list(trend.plots[0].series["Выручка"].values()) == ["10", "34"]
        saved = await runtime.memory.load_conversation(chat.dialog.id)
        assert Message.model_validate(saved.messages[-1]).plots == trend.plots
        assert state.collections == 1


def test_margin_uses_pdf_priority_and_identifies_partial_coverage():
    from src.chat.charts import margin_chart

    def row(channel, **metrics):
        return SimpleNamespace(
            channel=channel,
            series=[
                SimpleNamespace(current=SimpleNamespace(definition_id=k, value=v))
                for k, v in metrics.items()
            ],
        )

    payload = SimpleNamespace(
        rows=[
            row("retail", margin_percent=None, margin_percent_covered_rows=0),
            row("wb", rask_margin_percent="14.01"),
            row("online", margin_percent_covered_rows="70", margin_percent="58"),
            row("wholesale", margin_percent=None),
        ]
    )
    graph = margin_chart(payload)
    assert graph.series["Выбранный период"] == {
        "* Розница": "0",
        "Wildberries": "14.01",
        "Интернет-магазин": "58",
    }
    assert "* Только" in graph.caption and "РАСК — Wildberries" in graph.caption
