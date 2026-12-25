from unittest.mock import patch

import pytest

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.chat.dialogue import restore
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat


@pytest.fixture
def local():
    with synthetic(fixed=True), patch("src.llm.yandex_provider") as model:
        yield Chat(create_runtime(), new_dialog())
        model.assert_not_called()


@pytest.mark.anyio
async def test_scope_and_reopening(local):
    await local.ask("Сколько выручки у WB?")
    assert restore(local.dialog.messages).pending == "period"
    reply = await local.ask("За первую неделю июня")
    state = restore((await open_dialog(local.runtime.memory, local.dialog.id)).messages)
    assert state.report == reply.owner_report_id
    assert state.task.channels == ("wb",)
    assert state.period.label == "01.06.2026–07.06.2026"
    assert not restore(new_dialog().messages)
    assert not restore([{"role": "assistant", "dialogue": {"version": 99}}])
    assert not restore([{"role": "assistant", "content": "архив"}])


@pytest.mark.anyio
async def test_correction_and_combined_scope(local):
    await local.ask("Какие каналы сильнее всего повлияли на выручку?")
    a = await local.ask("На первую неделю июня")
    b = await local.ask("А теперь только Ozon")
    assert a.owner_report_id == b.owner_report_id and "Ozon · Выручка" in b.content
    assert "25.05.2026" in b.content
    c = await local.ask("Нет, за ноябрь и только WB")
    assert "Wildberries · Выручка" in c.content and "01.11.2026" in c.content
    d = await local.ask("Я имел в виду маржу")
    assert restore(local.dialog.messages).task.channels == ("wb",)
    assert "Wildberries" in d.content
    await local.ask("Отмена")
    assert restore(local.dialog.messages) is None


@pytest.mark.anyio
async def test_clarify_forecast_object_and_horizon(local):
    assert "Укажите товар" in (await local.ask("Прогноз товара на 4 недели")).content
    assert restore(local.dialog.messages).pending == "object"
    await local.ask("Дай прогноз продаж канала WB на 6 недель")
    assert restore(local.dialog.messages).pending == "horizon"


@pytest.mark.anyio
async def test_proposed_steps_use_verified_facts(local):
    from src.chat.decision import DialogueDecision

    with patch(
        "src.chat.decision.propose",
        return_value=(
            DialogueDecision(metric="revenue", operations=["measure", "coverage"]),
            {"requests": 1},
        ),
    ):
        answer = await local.ask(
            "Сколько денег принёс WB за ноябрь и проверь полноту данных"
        )
        assert answer.model_usage["requests"] == 1
        assert "200 ₽" in answer.content
        assert {"measure_performance", "check_coverage"} <= {
            e.get("tool") for e in answer.evidence
        }
        denied = await local.ask("Сколько денег принёс WB?")
        assert "Уточните" in denied.content


@pytest.mark.anyio
async def test_two_dependent_steps_and_no_second_call_on_failure(local):
    await local.ask("Выручка WB за прошлую неделю")
    text = "Сделай прогноз продаж артикула TEA5 на WB на 4 недели и рассчитай план выпуска и сырья"
    answer = await local.ask(text)
    assert answer.execution == {
        "steps": ["analyze_products", "plan_products"],
        "completed": 2,
    }
    assert "прогноз" in answer.content.lower()
    assert "Лист" in answer.content
    assert answer.forecast_ref
    assert (await local.ask("Вернёмся к прогнозу")).forecast_ref == answer.forecast_ref
    denied = await local.ask(text.replace("TEA5", "MISSING77"))
    assert denied.execution["completed"] == 0 and "приостановлено" in denied.content
    assert "Лист" not in denied.content


def test_plan_has_no_cycles_or_unregistered_actions():
    from src.chat.plan import TaskPlan

    for jobs in (
        ["measure_performance"] * 2,
        ["email"],
        ["plan_products", "analyze_products"],
        ["check_coverage"] * 9,
    ):
        with pytest.raises(ValueError):
            TaskPlan(steps=jobs)


@pytest.mark.anyio
async def test_tied_channel_pauses_and_reuses_comparison(local, monkeypatch):
    from datetime import UTC, datetime

    from src.reports.assortment import Catalog, Product
    from src.tools import products

    async def paired(store, ident, *, progress):
        run = await store.status(ident)
        amounts = (50, 50, 50, 50) if run.period.start.day == 14 else (90, 60, 55, 20)
        return Catalog(
            id="products-" + str(run.period.start.day),
            report_id=ident,
            captured=datetime.now(UTC),
            rows=tuple(
                Product(label=f"Чай {i}", key=str(i), channel="wb", revenue=v)
                for i, v in enumerate(amounts)
            ),
        )

    monkeypatch.setattr(products, "collect_catalog", paired)
    a = await local.ask(
        "Сравни выручку за прошлую неделю, найди самый просевший канал, покажи три товара с наибольшим падением и объясни, что проверить."
    )
    assert a.execution["completed"] == 1 and "Уточните один канал" in a.content, (
        a.content
    )
    b = await local.ask("Только WB")
    assert b.owner_report_id == a.owner_report_id
    assert b.execution["completed"] == 2, b.content
    assert "Чай 0 — вклад -40 ₽" in b.content and "Чай 3" not in b.content
    assert "Рекомендация" in b.content and "не установлена" in b.content
    assert "Проверка падения" in b.content and "не хватает данных" in b.content
    assert {e["tool"] for e in b.evidence if "tool" in e} == {"product_contributions"}


def test_drilldown_tool_contract():
    from src.chat.intents import current, understand
    from src.tools.working_owners import working_chat_tools

    task = understand(
        "Сравни выручку за июнь с маем, найди самый просевший канал и три товара с наибольшим падением"
    )
    assert task.reference.start.month == 5
    token = current.set(task)
    try:
        tool = next(
            t
            for t in working_chat_tools(create_runtime()).agent_tools()
            if t.name == "product_contributions"
        )
        assert "равенстве" in tool.description and "каталог" in tool.description
        assert "замещения" in tool.description
        assert tool.function_schema.json_schema.get("properties", {}) == {}
    finally:
        current.reset(token)


@pytest.mark.anyio
async def test_resume_exact_topic_beyond_history_window(local):
    a = await local.ask("Вклад каналов в выручку за первую неделю июня")
    await local.ask("Сколько выручки у WB в ноябре?")
    for q in [
        "Топ-3 товаров WB по штукам",
        "А второй?",
        "Нет, первый товар",
        "Покажи выручку этого товара",
        "Почему данные частичные?",
    ]:
        reply = await local.ask(q)
        assert not reply.failed
        if q.startswith("Нет"):
            assert "TEA6" in reply.content
    local.dialog = await open_dialog(local.runtime.memory, local.dialog.id)
    latest = await local.ask("Вернёмся к анализу каналов")
    assert (
        latest.owner_report_id == a.owner_report_id and "01.06.2026" in latest.content
    )
    assert (await local.ask("Только Ozon")).owner_report_id == a.owner_report_id
    independent = Chat(local.runtime, new_dialog())
    assert (
        "нет подходящей"
        in (await independent.ask("Вернёмся к анализу каналов")).content
    )


@pytest.mark.anyio
async def test_forecast_does_not_change_after_detour(local):
    await local.ask("Покажи выручку Ozon за прошлую неделю")
    a = await local.ask("Прогноз продаж артикула TEA5 на WB на 4 недели")
    await local.ask("Покажи выручку WB за ноябрь")
    b = await local.ask("Вернёмся к прогнозу, объясни метод")
    assert b.forecast_ref == a.forecast_ref and b.forecast_ref
    c = await local.ask("Тогда на восемь")
    assert c.forecast_ref and c.forecast_ref != a.forecast_ref
    assert c.owner_report_id == a.owner_report_id


@pytest.mark.anyio
async def test_unverified_step_is_not_published_or_saved(local):
    async def no_trace(*args):
        pass

    with patch("src.chat.evidence.trace", no_trace):
        answer = await local.ask("Сколько выручки у WB за ноябрь")
    assert "основания" in answer.content and "200" not in answer.content
    assert not local.dialog.history
    assert not restore(local.dialog.messages)


@pytest.mark.anyio
async def test_ask_for_metric_then_period(local):
    await local.ask("Только WB")
    assert restore(local.dialog.messages).pending == "metric"
    await local.ask("Выручка")
    assert restore(local.dialog.messages).pending == "period"
    result = await local.ask("За прошлую неделю")
    assert "Wildberries" in result.content and "200 ₽" in result.content


@pytest.mark.anyio
async def test_no_spurious_metric_question_after_summary_card(local):
    from src.chat.summaries import summary_cards

    await local.ask("Неделя", card=summary_cards()[0])
    assert "TEA6" in (await local.ask("Покажи ABC WB")).content


def test_model_tools_are_limited_before_and_after_generation():
    from src.chat.decision import schema_for

    simple = schema_for("Сколько наторговали?")["properties"]["operations"]
    extended = schema_for("Сравни и проверь полноту данных")["properties"]["operations"]
    assert simple["maxItems"] == 1 and simple["items"]["enum"] == ["measure", "clarify"]
    assert "coverage" in extended["items"]["enum"]
    assert "recommend" not in extended["items"]["enum"]


@pytest.mark.anyio
async def test_named_group_and_product_ambiguity(local):
    await local.ask("Выручка WB за прошлую неделю")
    group = await local.ask("Прогноз продаж группы Чай на WB на четыре недели")
    assert group.forecast_ref and restore(local.dialog.messages).task.group == "Чай"
    ambiguous = await local.ask("Спрогнозируй продажи товара Чай на WB")
    assert "Уточните" in ambiguous.content and not ambiguous.forecast_ref


@pytest.mark.anyio
async def test_no_production_from_different_article(local):
    await local.ask("Выручка WB за прошлую неделю")
    a = await local.ask("Прогноз артикула TEA5 на WB на 4 недели")
    b = await local.ask("Покажи карточку WB по артикулу TEA4")
    assert a.forecast_ref and not b.selection["forecast"]
    c = await local.ask("Рассчитай план выпуска по этому прогнозу")
    assert "Укажите товар" in c.content and "Лист" not in c.content


@pytest.mark.anyio
async def test_anomaly_uses_pinned_forecast_without_new_channel(local):
    a = await local.ask("Дай прогноз продаж TEA6 для ВБ на 8 недель")
    assert a.forecast_ref
    result = await local.ask("Аномалии прогноза TEA6")
    assert "MAD" in result.content and "12 недель" in result.content


@pytest.mark.anyio
async def test_adaptive_turns_only_answer_expected_questions(local):
    question = "Сколько выручки у Ozon?"
    controls = {
        "period": "За первую неделю июня",
        "metric": "Выручку",
        "channel": "Ozon",
    }
    consumed = []
    for _ in range(4):
        answer = await local.ask(question)
        if answer.owner_report_id:
            break
        slot = restore(local.dialog.messages).pending
        assert slot in controls and slot not in consumed
        consumed.append(slot)
        question = controls[slot]
    assert consumed == ["period"] and "100 ₽" in answer.content
    assert "Wildberries" in (await local.ask("А теперь только WB")).content
    assert "15.12.2025" in (await local.ask("За 14–20 декабря 2026 год к году")).content


@pytest.mark.anyio
async def test_filter_changes_only_on_explicit_reset(local):
    await local.ask("Сколько выручки у Ozon за ноябрь 2026?")
    await local.ask("А теперь за прошлую неделю")
    assert restore(local.dialog.messages).task.channels == ("ozon",)
    await local.ask("А если сравнить с годом ранее?")
    state = restore(local.dialog.messages)
    assert state.task.channels == ("ozon",) and state.task.baseline == "year_ago"
    await local.ask("А теперь по всем каналам")
    state = restore(local.dialog.messages)
    assert state.task.channels == () and state.task.baseline == "year_ago"


@pytest.mark.anyio
async def test_scenario_research_parent_and_revisit(local):
    await local.ask("Выручка WB за прошлую неделю")
    await local.ask("Сценарий TEA5 WB цена +5%, объём -3%")
    initial = restore(local.dialog.messages)
    assert initial.choice.scenario
    second = await local.ask("Измени только цену +10%")
    assert "Всего условий — 2" in second.content
    current = restore(local.dialog.messages)
    assert current.research.parent and current.research.root == initial.research.root
    assert current.choice.scenario != initial.choice.scenario
    await local.ask("Выручка Ozon")
    answer = await local.ask("Вернись к сценарию")
    assert "сохранённому варианту" in answer.content
    assert restore(local.dialog.messages).choice.scenario == current.choice.scenario
