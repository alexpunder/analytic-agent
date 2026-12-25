from unittest.mock import patch

import pytest
from pydantic_ai.messages import ToolCallPart

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.chat.history import open_dialog
from src.chat.intents import current, understand
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.skills.routing import scope_tools
from src.tools.working_owners import working_chat_tools

QUESTION = "Какие каналы сильнее всего повлияли на выручку?"


@pytest.fixture
def local_chat():
    with synthetic(fixed=True) as state, patch("src.llm.yandex_provider") as model:
        yield Chat(create_runtime(), new_dialog()), state
        model.assert_not_called()


def last_call(chat):
    return next(
        part
        for msg in reversed(chat.dialog.history)
        for part in msg.parts
        if isinstance(part, ToolCallPart)
    )


@pytest.mark.anyio
async def test_resume_channel_comparison_after_reopening(local_chat):
    chat, state = local_chat
    first = await chat.ask(QUESTION)
    assert first.period_question_id == chat.dialog.messages[0]["id"]
    assert "период" in first.content and not first.owner_report_id
    assert not state.collections
    chat.dialog = await open_dialog(chat.runtime.memory, chat.dialog.id)
    reply = "на первую неделю июня"
    result = await chat.ask(reply)
    assert state.collections == 1
    assert not result.failed and not result.attachment and result.owner_report_id
    assert result.evidence and not result.period_question_id
    assert chat.dialog.messages[-2]["content"] == reply
    call = last_call(chat)
    assert call.tool_name == "compare_revenue"
    assert call.args_as_dict()["baseline"] == "previous"
    assert call.args_as_dict()["detail"] == "channels"
    assert str(call.args_as_dict()["start"]) == "2026-06-01"
    assert call.args_as_dict()["kind"] == "week"
    assert "01.06.2026–07.06.2026" in result.content
    assert "25.05.2026–31.05.2026" in result.content
    assert "Wildberries (-25 ₽), Ozon (-25 ₽)" in result.content
    assert "Исключены" in result.content
    assert result.plots[0].series["Выбранный период"] == {
        "Wildberries": "200",
        "Ozon": "100",
    }
    chat.dialog = await open_dialog(chat.runtime.memory, chat.dialog.id)
    answer = await chat.ask(QUESTION)
    assert answer.owner_report_id == result.owner_report_id
    assert state.collections == 1 and not answer.period_question_id


@pytest.mark.anyio
async def test_direct_contribution_and_signed_ranking(local_chat, monkeypatch):
    chat, _ = local_chat
    from scripts import desktop_cases

    monkeypatch.setattr(desktop_cases, "month_delta", lambda span, i: -10 if i else 0)
    answer = await chat.ask(
        "Вклад каналов в изменение выручки за первую неделю июня 2026 года"
    )
    assert "Wildberries (+10 ₽), Ozon (+10 ₽)" in answer.content
    assert "Наибольший вклад" in answer.content
    assert last_call(chat).tool_name == "compare_revenue"


@pytest.mark.anyio
async def test_invalid_period_allows_retry_and_keeps_baseline(local_chat):
    chat, state = local_chat
    first = await chat.ask("Покажи вклад каналов в выручку год к году")
    invalid = await chat.ask("за пятую неделю февраля 2026")
    assert invalid.period_question_id == first.period_question_id
    assert not state.collections and not invalid.owner_report_id
    answer = await chat.ask("за 1–7 июня 2026")
    assert last_call(chat).args_as_dict()["baseline"] == "year_ago"
    assert "01.06.2026–07.06.2026" in answer.content
    assert state.collections == 1


@pytest.mark.anyio
async def test_period_reply_is_only_used_for_pending_question(local_chat):
    chat, state = local_chat
    await chat.ask(QUESTION)
    new = await chat.ask("Сколько выручки у Ozon за первую неделю июня?")
    assert last_call(chat).tool_name == "measure_performance"
    assert "Ozon · Выручка" in new.content and "вклад" not in new.content.lower()
    assert state.collections == 1
    other = Chat(chat.runtime, new_dialog())
    prompt = await other.ask("Сколько выручки у Ozon?")
    assert prompt.period_question_id
    result = await other.ask("за июнь 2026")
    assert (
        "Ozon · Выручка" in result.content and "01.06.2026–30.06.2026" in result.content
    )
    assert last_call(other).tool_name == "measure_performance"


def test_channel_contract():
    intent = understand(QUESTION)
    token = current.set(intent)
    try:
        tools = scope_tools(working_chat_tools(create_runtime()).agent_tools(), intent)
    finally:
        current.reset(token)
    assert [t.name for t in tools] == ["compare_revenue"]
    tool = tools[0]
    assert "period_required" in tool.description and "модулю" in tool.description
    schema = tool.function_schema.json_schema["properties"]
    assert schema["baseline"]["default"] == "previous"
    assert schema["detail"]["default"] == "channels"
    assert "понедельник" in schema["start"]["description"]


@pytest.mark.anyio
async def test_rank_by_change_in_rubles_not_by_revenue(local_chat, monkeypatch):
    from scripts import desktop_cases

    chat, _ = local_chat
    original = desktop_cases.WeeklyObservation

    def observed(channel, metric, value, source, **kw):
        if channel == "ozon" and value == 125:
            value = 140
        return original(channel, metric, value, source, **kw)

    monkeypatch.setattr(desktop_cases, "WeeklyObservation", observed)
    answer = await chat.ask(QUESTION + " за первую неделю июня")
    assert "Наибольший вклад в изменение выручки — Ozon (-40 ₽)." in answer.content
    assert answer.content.index("Ozon ·") < answer.content.index("Wildberries ·")
    assert "изменение -65 ₽" in answer.content


@pytest.mark.anyio
async def test_comparison_source_failure_is_not_a_period_question(local_chat):
    chat, state = local_chat
    await chat.ask(QUESTION)
    state.fail = True
    result = await chat.ask("на первую неделю июня")
    assert "РАСК недоступен" in result.content
    assert not result.period_question_id
    assert not result.attachment and not result.plots and not result.owner_report_id
    assert "вклад" not in result.content.lower()
