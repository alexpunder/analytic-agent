"""Недоверенный черновик модели не меняет подписи, числа и полноту WB-ответа."""

from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic_ai.exceptions import OutputTokenLimitExceeded
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.analytics.wb_grounding import build_wb_answer, tool_pairs_complete, wb_parts
from src.analytics.wb_views import summary_view
from src.integrations.wildberries import summary as summary_module
from src.integrations.wildberries.models import WBRequest
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.llm import ChatSettings, ReplyStatus, stream_reply

pytestmark = pytest.mark.anyio
BAD = "Доставлено 3 заказа. Чистая прибыль 999777 рублей. Все данные реальные."


@pytest.fixture
def runtime(monkeypatch, wb_settings):
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("WB_MOCK_SCENARIO", "normal")
    monkeypatch.setenv("WB_DB_PATH", str(wb_settings.db_path))
    monkeypatch.setenv("WB_PAGE_SIZE", "2")
    monkeypatch.setenv("WB_MAX_PAGES", "100")
    return create_runtime()


@pytest.fixture
async def view(wb_service, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=UTC)

    monkeypatch.setattr(summary_module, "datetime", FixedDatetime)
    return summary_view(
        await WBWeeklySummaryService(wb_service).collect(date(2026, 11, 30))
    )


def returned(name, payload):
    return [ModelRequest(parts=[ToolReturnPart(name, payload, "wb")])]


def adversarial_model(text=BAD, *, token_limit=False):
    async def generate(messages, info):
        if not any(wb_parts(messages)):
            yield {
                0: DeltaToolCall(
                    name="get_wb_dataset",
                    json_args='{"kind":"orders","start":"2026-11-23","end":"2026-11-29"}',
                    tool_call_id="wb",
                )
            }
        else:
            if token_limit:
                raise OutputTokenLimitExceeded("test token limit after tool result")
            yield text[:20]
            yield text[20:]

    return FunctionModel(stream_function=generate)


@pytest.mark.parametrize(
    "draft",
    [
        BAD,
        "Успешно выкуплены все заказы, конверсия 100%.",
        "Выплата WB — это прибыль 999777 ₽.",
    ],
)
async def test_bad_text_is_never_streamed_and_history_uses_shown_facts(runtime, draft):
    history, status = [], ReplyStatus()
    with (
        patch("src.llm.create_runtime", return_value=runtime),
        patch("src.llm.OpenAIChatModel", return_value=adversarial_model(draft)),
    ):
        chunks = [
            c
            async for c in stream_reply(
                "Заказы WB за 23–29 ноября",
                history,
                ChatSettings(_env_file=None),
                status=status,
            )
        ]
    text = "".join(chunks)
    assert len(chunks) == 1
    assert draft not in text
    assert "999777" not in text
    assert "Демонстрационные" in text
    assert "4 шт." in text and "1 шт." in text and "3 шт." in text
    assert "без отметки отмены" in text
    assert status.grounding_policy == "wb-grounded-v1"
    assert status.model_draft == draft
    assert status.fact_count == 3
    assert history[-1].parts[-1].content == text
    assert tool_pairs_complete(history)
    assert all(
        draft != p.content
        for m in history
        if isinstance(m, ModelResponse)
        for p in m.parts
        if isinstance(p, TextPart)
    )


async def test_summary_labels_come_from_catalog_not_arbitrary_tool_title(view):
    view.metrics[0].title = "Все заказы доставлены"
    answer = build_wb_answer(returned("get_wb_summary", view))
    assert "Все заказы доставлены" not in answer.text
    assert "Заказанные единицы" in answer.text
    assert "1 500,00 ₽" in answer.text
    assert (
        r"\-2 000" not in answer.text
    )  # Значение форматируется, не вычисляется моделью.
    assert "-2 000,00 ₽" in answer.text


@pytest.mark.parametrize("state", ["partial", "unavailable", "undefined"])
async def test_incomplete_metric_value_is_not_published_even_if_present(view, state):
    revenue = next(m for m in view.metrics if m.id == "revenue_before_spp")
    revenue.current.status = state
    revenue.current.value = 999777
    answer = build_wb_answer(returned("get_wb_summary", view))
    assert "999777" not in answer.text
    assert "999 777" not in answer.text
    assert "не определено" in answer.text or "нет подтверждённых данных" in answer.text


async def test_unknown_metric_or_method_version_is_not_relabelled(view):
    view.methodology_version = "unknown-version"
    answer = build_wb_answer(returned("get_wb_summary", view))
    assert "не прошёл проверку" in answer.text
    assert answer.fact_count == 0


async def test_ordinary_chat_does_not_use_wb_guard():
    assert build_wb_answer([ModelResponse(parts=[TextPart("Обычный ответ")])]) is None


async def test_analytic_followup_without_tool_has_no_new_claims(runtime):
    history = []
    with (
        patch("src.llm.create_runtime", return_value=runtime),
        patch("src.llm.OpenAIChatModel", return_value=adversarial_model()),
    ):
        _ = [
            c
            async for c in stream_reply(
                "Заказы WB", history, ChatSettings(_env_file=None)
            )
        ]
        status = ReplyStatus()
        text = "".join(
            [
                c
                async for c in stream_reply(
                    "Значит, они все доставлены?",
                    history,
                    ChatSettings(_env_file=None),
                    status=status,
                )
            ]
        )
        assert "не получено подтверждение" in text
        assert "Доставлено 3" not in text
        assert status.grounding_status == "unverified"
        courtesy = "".join(
            [
                c
                async for c in stream_reply(
                    "Спасибо!", history, ChatSettings(_env_file=None)
                )
            ]
        )
        assert courtesy == "Пожалуйста!"


async def test_limit_after_completed_tool_can_publish_facts_without_model_text(runtime):
    history, status = [], ReplyStatus()
    with (
        patch("src.llm.create_runtime", return_value=runtime),
        patch(
            "src.llm.OpenAIChatModel", return_value=adversarial_model(token_limit=True)
        ),
    ):
        text = "".join(
            [
                c
                async for c in stream_reply(
                    "Заказы WB", history, ChatSettings(_env_file=None), status=status
                )
            ]
        )
    assert "4 шт." in text
    assert status.finish_reason == "stop"
    assert status.model_finish_reason == "length"
    assert tool_pairs_complete(history)
    assert history[-1].state == "complete"


async def test_partial_source_does_not_publish_partial_counts(wb_service):
    wb_service.settings.mock_scenario = "partial"
    wb_service.settings.max_retries = 0
    data = await wb_service.load(
        WBRequest(kind="orders", start="2026-11-23", end="2026-11-29")
    )
    answer = build_wb_answer(returned("get_wb_dataset", data))
    assert "Данные неполные" in answer.text
    assert "2 шт." not in answer.text
    assert answer.fact_count == 0


async def test_empty_mock_outside_coverage_is_unknown_not_zero(wb_service):
    data = await wb_service.load(
        WBRequest(kind="orders", start="2025-11-23", end="2025-11-29")
    )
    answer = build_wb_answer(returned("get_wb_dataset", data))
    assert "0 шт." not in answer.text
    assert "Период не подтверждён" in answer.text


async def test_guard_does_not_invent_missing_tool_return():
    from pydantic_ai.messages import ToolCallPart

    assert not tool_pairs_complete(
        [ModelResponse(parts=[ToolCallPart("get_wb_summary", {}, "missing")])]
    )


async def test_percentage_point_changes_have_correct_units(view):
    answer = build_wb_answer(returned("get_wb_summary", view))
    assert "-41,67 п.п." in answer.text
    assert "-55,56 %" in answer.text


async def test_missing_external_profit_cannot_be_promoted_to_fact(view):
    from src.analytics.wb_views import MetricPoint, MetricSeries

    view.metrics.append(
        MetricSeries(
            id="operating_profit",
            title="Прибыль",
            unit="money",
            currency="RUB",
            current=MetricPoint(value=999777, status="available"),
        )
    )
    answer = build_wb_answer(returned("get_wb_summary", view))
    assert "999 777" not in answer.text
    assert "операционная прибыль без внешних входов недоступны" in answer.text


async def test_untrusted_operation_cannot_inject_markdown_rows(view):
    view.expense_examples[0].operation = "Операция | Доставлено 999777\n| Подмена |"
    answer = build_wb_answer(returned("get_wb_summary", view))
    assert "\n| Подмена |" not in answer.text
    assert "Операция \\|" in answer.text


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("Сколько заказов WB за неделю?", True),
        ("Прибыль ВБ за ноябрь", True),
        ("Что такое Wildberries?", False),
        ("Сколько будет 2 + 2?", False),
    ],
)
async def test_explicit_data_request_scope(prompt, expected):
    from src.analytics.wb_grounding import is_wb_data_request

    assert is_wb_data_request(prompt) is expected


async def test_first_wb_data_request_without_tools_cannot_publish_invented_answer(
    runtime,
):
    async def generate(messages, info):
        yield BAD

    history, status = [], ReplyStatus()
    with (
        patch("src.llm.create_runtime", return_value=runtime),
        patch(
            "src.llm.OpenAIChatModel",
            return_value=FunctionModel(stream_function=generate),
        ),
    ):
        text = "".join(
            [
                c
                async for c in stream_reply(
                    "Сколько заказов WB за неделю?",
                    history,
                    ChatSettings(_env_file=None),
                    status=status,
                )
            ]
        )
    assert "999777" not in text
    assert "не получено подтверждение" in text
    assert status.grounding_status == "unverified"


async def test_policy_marker_survives_history_serialization_without_tool_data():
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    from src.analytics.wb_grounding import has_wb_context, with_grounded_response

    messages = with_grounded_response(
        [ModelResponse(parts=[TextPart(BAD)])], "Опубликованный ответ"
    )
    restored = ModelMessagesTypeAdapter.validate_json(
        ModelMessagesTypeAdapter.dump_json(messages)
    )
    assert wb_parts(restored) == []
    assert has_wb_context(restored)
    answer = build_wb_answer([], prior_wb_context=has_wb_context(restored))
    assert answer.status == "unverified"
    assert answer.fact_count == 0


async def test_duplicate_call_ids_do_not_hide_unanswered_call():
    from pydantic_ai.messages import ToolCallPart

    messages = [
        ModelResponse(
            parts=[
                ToolCallPart("get_wb_summary", {}, "same"),
                ToolCallPart("get_wb_summary", {}, "same"),
            ]
        ),
        ModelRequest(parts=[ToolReturnPart("get_wb_summary", {}, "same")]),
    ]
    assert not tool_pairs_complete(messages)


async def test_streamlit_stores_draft_but_displays_canonical_answer(runtime):
    app_path = Path(__file__).resolve().parents[2] / "src" / "main.py"
    with (
        patch("src.llm.create_runtime", return_value=runtime),
        patch("src.llm.OpenAIChatModel", return_value=adversarial_model()),
    ):
        app = AppTest.from_file(app_path).run(timeout=15)
        app.chat_input[0].set_value("Заказы WB за 23–29 ноября 2026").run(timeout=15)
        assert not app.exception
        assert not app.error
        message = app.session_state["messages"][-1]
        assert message["model_draft"] == BAD
        assert message["grounding"]["policy"] == "wb-grounded-v1"
        assert BAD not in message["content"]
        assert all(BAD not in item.value for item in app.markdown)
        conversation_id = app.session_state["conversation_id"]
        reopened = AppTest.from_file(app_path).run(timeout=15)
        reopened.selectbox(key="saved_conversation").select(conversation_id).run(
            timeout=15
        )
        reopened.button(key="open_conversation").click().run(timeout=15)
        assert BAD not in reopened.session_state["messages"][-1]["content"]
        assert reopened.session_state["messages"][-1]["model_draft"] == BAD
