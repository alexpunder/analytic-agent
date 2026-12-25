from datetime import date
from types import SimpleNamespace

import pytest

from scripts.pilot09.fixtures import profile, seed
from scripts.pilot09.meter import session
from scripts.pilot_cases import cases
from src.analytics.margin import revenue_mix
from src.chat.continuation import resolve
from src.chat.intents import understand
from src.chat.messages import new_dialog
from src.chat.strategy import parameters
from src.chat.turn import Chat
from src.reports.production_plan import material_totals
from src.tools.calendar import PeriodIssue
from tests.test_margin_bridge import row


def test_mix_without_cost():
    before = [row("x", 5, 100, None), row("y", 5, 200, 50)]
    now = [row("x", 8, 100, None), row("y", 2, 200, 50)]
    text = " ".join(revenue_mix(before, now))
    assert "структура продаж -300 ₽" in text
    assert "Цена 0 ₽" in text and "объём 0 ₽" in text
    with pytest.raises(PeriodIssue):
        revenue_mix(before, now * 2)
    with pytest.raises(PeriodIssue):
        revenue_mix(before, [row("x", 0, 10, 5)])


def test_missing_purchase_not_zero_or_dated():
    item = SimpleNamespace(unit="г", label="Сырьё")
    lines = [
        SimpleNamespace(
            role="purchase", key="a", week=date(2026, 1, 5), demand=2, quantity=q
        )
        for q in (None, 1)
    ]
    plan = SimpleNamespace(items={"a": item}, rows=lines)
    text = next(material_totals(plan, "Срок поставки 1 неделя"))
    assert (
        "потребность 4 г" in text
        and "к закупке нет данных" in text
        and "дата заказа" not in text
    )


def test_missing_demand_when_supply_delayed():
    text = "Если поставка задержится на 2 недели, какие способы защиты выдержат и спад на 25%?"
    intent, _ = resolve(understand(text), None, text, anchored=True)
    s = parameters(intent).scenario
    assert s.demand_pct == -25 and s.delivery_delay == 14 and not s.purchase_pct


@pytest.mark.anyio
async def test_proven_steps_and_year_comparison(monkeypatch, tmp_path):
    from scripts.pilot09 import meter

    monkeypatch.setattr(meter, "BASE", tmp_path)
    with session("offline-changes"), profile(next(iter(cases()))) as (runtime, catalog):
        await seed(runtime, catalog)
        chat = Chat(runtime, new_dialog())
        a = await chat.ask("Выручка WB за прошлую неделю")
        b = await chat.ask("Сравни с годом ранее")
        assert "2025" in b.content
        await chat.ask("Топ-3 товаров WB")
        c = await chat.ask("Вернись к сравнению выручки")
        assert c.owner_report_id == a.owner_report_id and "2025" in c.content
        changed = await chat.ask(
            "Подними цену A12 в расчёте на 10%, количество снизь на 20%. Какова маржа?"
        )
        assert "528 ₽" in changed.content and "240 → вариант 240 ₽" in changed.content
        chat = Chat(runtime, new_dialog())
        await chat.ask("Хватит ли A12?")
        stock = await chat.ask("На четыре недели")
        assert (
            stock.execution["steps"] == ["analyze_products", "check_stock"]
            and stock.forecast_ref
        )
        plan = await chat.ask("Рассчитай выпуск")
        assert "48" in plan.content and plan.owner_report_id == stock.owner_report_id


@pytest.mark.anyio
async def test_growth_inherits_sku_without_cross_channel(monkeypatch, tmp_path):
    from scripts.pilot09 import meter
    from scripts.pilot09.run import inspect_turn

    monkeypatch.setattr(meter, "BASE", tmp_path)
    with session("scope-check"), profile(next(iter(cases()))) as (runtime, catalog):
        await seed(runtime, catalog)
        chat = Chat(runtime, new_dialog())
        forecast = await chat.ask("Прогноз A12 на 4 недели")
        assert forecast.forecast_ref
        snapshot = None
        for prompt, delay in [
            ("Спрос выше на 10%", 0),
            ("Задержи сырьё в сценарии на 1 нед.", 7),
            ("Сравни с исходным", 7),
            ("Сними только задержку", 0),
        ]:
            first = len(chat.dialog.history)
            ans = await chat.ask(prompt)
            t = (await inspect_turn(chat, first, ans))["study"]
            q = t["scenario"]
            assert q["sku"] and q["channel"] == "wb"
            if snapshot is None:
                snapshot = (q["sku"], t["snapshot"])
            assert (q["sku"], t["snapshot"]) == snapshot
            assert q["demand_pct"] == "10" and q["delivery_delay"] == delay
