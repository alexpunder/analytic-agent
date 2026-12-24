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
