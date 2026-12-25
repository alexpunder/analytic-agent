from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest

from src.analytics.business_state import (
    POOL,
    BusinessSnapshot,
    BusinessState,
    Movement,
    SalesLine,
)
from src.analytics.production_plan import Component, Item, PlanningInputs, Recipe, Stock

MON = date(2026, 12, 28)


def company(q=100, material=120, lines=None):
    a = Item(id=UUID(int=1), label="A", piece=True, unit="шт")
    m = Item(id=UUID(int=2), label="M", piece=True, unit="шт")
    inputs = PlanningInputs(
        observed_at=datetime(2026, 12, 28, tzinfo=UTC),
        stock_at=MON,
        scope_id="org",
        revision="1",
        items={a.key: a, m.key: m},
        stock={a.key: Stock(physical=q), m.key: Stock(physical=material)},
        recipes={
            a.key: Recipe(
                version_id="r", components=(Component(key=m.key, per_unit=1),)
            )
        },
    )
    return BusinessSnapshot(
        id="b",
        report_id="r",
        catalog_id="c",
        forecast_ids=("f",),
        synthetic=True,
        inputs=inputs,
        lines=lines
        or (
            SalesLine(sku=a.key, channel="wb", units=(60,), price=400, cost=100),
            SalesLine(sku=a.key, channel="retail", units=(40,), price=600, cost=100),
        ),
    )


def test_stock_in_transit():
    snapshot = company()
    state = BusinessState(snapshot)
    line = snapshot.lines[0]
    transfer = Movement(
        id="transfer",
        sku=line.sku,
        site="wb",
        kind="transfer",
        due=MON + timedelta(days=2),
        quantity=90,
    )
    state.schedule(transfer)
    assert state.take((line.sku, POOL), 20) == 10
    assert state.take(line.key, 10) == 0
    with pytest.raises(ValueError):
        state.schedule(transfer)
    state.verify()
    state.advance(transfer.due)
    assert state.take(line.key, 120) == 90
    state.verify()
    with pytest.raises(ValueError):
        state.advance(MON)


def test_material_constrains_batches_and_output_dates():
    from decimal import Decimal

    from src.analytics.feasible_output import produce
    from src.analytics.production_plan import Lot

    snapshot = company(0, 37)
    line = snapshot.lines[0]
    state = BusinessState(snapshot)
    inputs = snapshot.inputs.model_copy(
        update={"lots": {line.sku: Lot(minimum=20, multiple=10, lead_days=3)}}
    )
    result = produce(state, inputs, line.sku, Decimal(50))
    assert result.produced == 30 and list(result.shortages.values()) == [13]
    assert state.free[line.sku, POOL] == 0
    assert produce(state, inputs, line.sku, Decimal(10)).produced == 0
    state.advance(MON + timedelta(days=3))
    assert state.free[line.sku, POOL] == 30
    state.verify()


def test_shared_workshop_limits_even_if_materials_available():
    from decimal import Decimal as D

    from src.analytics.capacity import ResourceCapacity, budgets
    from src.analytics.feasible_output import produce

    s = company(0)
    key = s.lines[0].sku
    area = ResourceCapacity(
        site="site",
        hours=(10,),
        rates={key: "0.5"},
        source="schedule",
        evidence=("order",),
    )
    s = s.model_copy(update={"capacity": (area,)})
    hours, rates = budgets(s, 0, -20)
    state = BusinessState(s)
    first = produce(state, s.inputs, key, D(10), available=hours, rates=rates)
    second = produce(state, s.inputs, key, D(10), available=hours, rates=rates)
    assert first.produced + second.produced == 16
    assert second.shortages["hours/site"] == 2
    assert hours["site"] == 0
    state.verify()


@pytest.mark.parametrize(
    "allocation,output,sold,stock,gross",
    [
        ("baseline", 0, 80, 20, 28000),
        ("adapt", 0, 100, 0, 34000),
        ("baseline", 20, 100, 20, 34000),
    ],
)
def test_shift_between_channels(allocation, output, sold, stock, gross):
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, Shift, simulate

    s = company()
    assert simulate(s, ScenarioDefinition(), DecisionPolicy()).total("margin") == 38000
    shift = Shift(source=s.lines[1].key, destination=s.lines[0].key, units=20)
    r = simulate(
        s,
        ScenarioDefinition(shifts=(shift,)),
        DecisionPolicy(allocation=allocation, output_pct=output),
    )
    assert r.total("demand") == 100
    assert (r.total("fulfilled"), r.weeks[-1].end_stock, r.total("margin")) == (
        sold,
        stock,
        gross,
    )


def test_return_and_late_shipment():
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate

    s = company()
    x = s.lines[0].model_copy(
        update={"shipping_days": 2, "returned": (3,), "restock": True}
    )
    r = simulate(
        s.model_copy(update={"lines": (x,)}), ScenarioDefinition(), DecisionPolicy()
    )
    assert r.total("fulfilled") == 0 and r.total("margin") == -900
    assert r.weeks[0].end_stock == 103


def delayed_company():
    from src.analytics.production_plan import Receipt

    s = company(0)
    line = s.lines[0].model_copy(update={"units": (40,) * 4})
    stocks = s.inputs.stock.copy()
    key = next(k for k in stocks if k != line.sku)
    stocks[key] = Stock(
        physical=120,
        receipts=(
            Receipt(
                id="supplier",
                kind="purchase",
                due=MON + timedelta(days=14),
                quantity=80,
            ),
        ),
    )
    return s.model_copy(
        update={
            "lines": (line,),
            "inputs": s.inputs.model_copy(update={"stock": stocks}),
        }
    )


def test_stress_combination_and_first_breach():
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
    from src.analytics.sensitivity import sensitivity, stress

    s = delayed_company()
    policy = DecisionPolicy(allocation="adapt")
    for args in ({}, {"demand_pct": 25}, {"delivery_delay": 7}):
        assert simulate(s, ScenarioDefinition(**args), policy).total("shortage") == 0
    both = ScenarioDefinition(demand_pct=25, delivery_delay=7)
    assert simulate(s, both, policy).total("shortage") == 30
    assert sensitivity(s, both)["delivery_delay"][0] == 30
    critical = stress(s, both, policy, "delivery_delay", range(8))[-1]
    assert critical.first == MON + timedelta(days=14) and critical.change == 1
    receipt = next(item for item in s.inputs.stock.values() if item.receipts)
    from src.analytics.production_plan import Receipt

    receipt_split = receipt.model_copy(
        update={
            "receipts": (
                Receipt(
                    id="early",
                    kind="purchase",
                    quantity=30,
                    due=MON + timedelta(days=7),
                ),
                receipt.receipts[0].model_copy(update={"quantity": 50}),
            )
        }
    )
    stocks = {
        k: receipt_split if v is receipt else v for k, v in s.inputs.stock.items()
    }
    revised = s.model_copy(
        update={"inputs": s.inputs.model_copy(update={"stock": stocks})}
    )
    assert simulate(revised, both, policy).total("shortage") == 0


def test_repeatable_trials_and_no_foresight():
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
    from src.analytics.simulation import Trial, fingerprint, trajectories

    snapshot = company()
    req = Trial(
        digest=fingerprint(snapshot),
        policy=DecisionPolicy(allocation="adapt"),
        scenario=ScenarioDefinition(),
        seed=13,
        count=3,
    )
    assert (
        list(trajectories(snapshot, req))
        == [simulate(snapshot, req.scenario, req.policy)] * 3
    )
    req = req.model_copy(update={"block_size": 1, "residuals": ((20, -20), (-20, 20))})
    replay = list(trajectories(snapshot, req))
    assert replay == list(trajectories(snapshot, req))
    assert all(r.weeks[0].shortage == 20 for r in replay)
    with pytest.raises(ValueError):
        list(trajectories(company(25), req))


def test_history_diagnostic_does_not_change_live_coverage():
    from scripts.replay_portfolio_risk import cohort
    from src.analytics.demand_history import WEEK

    base = company()
    s = base.model_copy(
        update={
            "lines": (base.lines[0], base.lines[1].model_copy(update={"price": None})),
            "forecast_ids": ("a", "b"),
        }
    )
    history = {r.key: {MON - i * WEEK: 0 for i in range(1, 25)} for r in s.lines}
    assert cohort(s, history, "all") is s
    assert cohort(s, history, "history") == s
    assert cohort(s, history, "priced").forecast_ids == ("a",)
    history[s.lines[0].key].pop(MON - WEEK)
    assert cohort(s, history, "history").forecast_ids == ("b",)
    with pytest.raises(ValueError):
        cohort(s, history, "priced")
    history[s.lines[1].key][MON - WEEK] = -1
    with pytest.raises(ValueError):
        cohort(s, history, "history")
    assert len(s.lines) == 2


def test_rolling_risk_rejects_gaps_and_missing_price():
    from src.analytics.demand_history import WEEK
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition
    from src.analytics.risk import rolling_errors, summarize_risk
    from src.analytics.simulation import Trial, fingerprint

    s = company()
    histories = {
        line.key: {MON - i * WEEK: 40 + i % 5 for i in range(1, 60)} for line in s.lines
    }
    matrix = rolling_errors(s, histories)
    req = Trial(
        digest=fingerprint(s),
        seed=47,
        policy=DecisionPolicy(),
        scenario=ScenarioDefinition(),
        residuals=matrix,
    )
    result = summarize_risk(s, req)
    assert result.completed == 100 and "hours" not in result.ranges
    assert 100 in result.checkpoints
    assert sum(result.shortage_distribution.values()) == 100
    histories[s.lines[0].key].pop(MON - WEEK)
    assert not rolling_errors(s, histories)
    with pytest.raises(ValueError):
        summarize_risk(s, req.model_copy(update={"residuals": matrix[:5]}))


def test_actions_and_unknown_margin_are_not_free():
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
    from src.analytics.policies import (
        OptimizationRequest,
        candidates,
        reject_action,
        reject_outcome,
    )

    s = company()
    req = OptimizationRequest(
        scenario=ScenarioDefinition(delivery_delay=7), min_margin=0
    )
    assert next(candidates(req)) == DecisionPolicy()
    assert reject_action(DecisionPolicy(advance_days=3), req)
    s = s.model_copy(update={"lines": (s.lines[0].model_copy(update={"cost": None}),)})
    result = simulate(s, req.scenario, DecisionPolicy())
    assert result.total("margin") is None
    assert reject_outcome(result, req)


def test_strategy_tool_binds_costs_to_question():
    from src.agent.runtime import create_runtime
    from src.chat.intents import current, understand
    from src.chat.strategy import resolve_study
    from src.tools.working_owners import working_chat_tools

    intent = resolve_study(
        understand("Предложи стратегию, перемещение 2 ₽/шт."), None, False
    )
    token = current.set(intent)
    try:
        tool = next(
            t
            for t in working_chat_tools(create_runtime()).agent_tools()
            if t.name == "search_strategies"
        )
        assert "Тарифы" in tool.description and "source_refs" in tool.description
        assert tool.function_schema.json_schema.get("properties", {}) == {}
    finally:
        current.reset(token)


def test_tariffs_change_ranking_without_replacing_gross_margin():
    from src.analytics.linked import ScenarioDefinition
    from src.analytics.optimization import optimize
    from src.analytics.policies import OptimizationRequest
    from src.chat.intents import understand
    from src.chat.strategy import parameters, resolve_study
    from src.tools.calendar import PeriodIssue

    text = "Предложи стратегию, спрос +25%, задержка сырья на неделю, перемещение 2 ₽/шт., хранение 1,50 ₽/шт./нед., ускорение 500 ₽"
    req = parameters(resolve_study(understand(text), None, False))
    assert (
        req.expedite_cost == 500
        and req.allow_expedite
        and req.transfer_rate == 2
        and req.holding_rate * 2 == 3
    )
    with pytest.raises(PeriodIssue):
        parameters(
            resolve_study(
                understand(text.replace("1,50 ₽/шт./нед.", "-10 ₽")), None, False
            )
        )
    s = delayed_company()
    search = optimize(s, req.model_copy(update={"limit": 200, "goal": "margin"}))
    win = search.selected[0]
    assert win.policy.advance_days == 7
    assert win.transferred == 200 and win.margin == 60000
    assert win.known_cost == 900
    expensive = optimize(
        s,
        req.model_copy(update={"limit": 200, "goal": "margin", "expedite_cost": 50000}),
    )
    assert not expensive.selected[0].policy.advance_days
    s = company(120)
    holding = OptimizationRequest(
        scenario=ScenarioDefinition(), holding_rate="2.55", transfer_rate="0.5"
    )
    assert optimize(s, holding).attempts[0].known_cost == 101


def test_verify_choice_and_separate_stress_limits():
    from time import monotonic

    from src.analytics.decision_worker import run_cases
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
    from src.analytics.optimization import verify_choice
    from src.analytics.policies import OptimizationRequest
    from src.reports.study import findings

    s = delayed_company()
    req = OptimizationRequest(
        scenario=ScenarioDefinition(demand_pct=25), max_shortage=0
    )
    result = run_cases(s, req, (), None, monotonic() + 15, lambda msg: None)
    item = result.search.selected[0]
    assert item.shortage == 0 and result.stresses["1/delay"].reason
    assert "1/capacity" not in result.stresses
    with pytest.raises(ValueError):
        verify_choice(s, req, item.model_copy(update={"margin": item.margin + 1}))
    lines = []
    findings(result, req, simulate(s, req.scenario, DecisionPolicy()), lines, [])
    assert any(
        "Задержка ещё на 7 дней" in line and "не прошёл" in line for line in lines
    )


def test_full_grid_and_infeasible_request():
    from src.analytics.linked import ScenarioDefinition, Shift
    from src.analytics.optimization import optimize
    from src.analytics.policies import OptimizationRequest

    s = company()
    req = OptimizationRequest(
        scenario=ScenarioDefinition(
            shifts=(Shift(source=s.lines[1].key, destination=s.lines[0].key, units=20),)
        ),
        limit=100,
    )
    solved = optimize(s, req)
    assert solved.exhausted and len(solved.attempts) == 60
    assert solved.attempts[0].margin == 28000
    assert solved.selected[0].margin == 34000 and solved.selected[0].inventory == 0
    assert len(solved.selected) == 1
    assert not optimize(s, req.model_copy(update={"min_margin": 100000})).selected
    assert optimize(s, req.model_copy(update={"limit": 4})).selected == solved.selected


@pytest.mark.anyio
async def test_strategy_feedback_limited_and_isolated():
    import json

    from src.agent.strategy_search import investigate
    from src.analytics.linked import ScenarioDefinition
    from src.analytics.policies import OptimizationRequest

    calls = []

    async def propose(data):
        assert len(data["attempts"]) == 1 + len(calls)
        assert "sku" not in json.dumps(data, default=str)
        calls.append(data)
        return json.dumps(
            {"allocation": "adapt", "output_pct": len(calls), "reserve_weeks": 0}
        ), {"requests": 1}

    req = OptimizationRequest(scenario=ScenarioDefinition())
    feedback = await investigate(company(), req, ask=propose)
    assert feedback.usage == {"requests": 2} and len(feedback.attempts) == 3

    async def reject(data):
        return '{"shell":"run"}', {"requests": 1}

    assert len((await investigate(company(), req, ask=reject)).attempts) == 1


@pytest.mark.anyio
async def test_study_roundtrip_and_selection(tmp_path, monkeypatch):
    from unittest.mock import patch

    from scripts.desktop_cases import synthetic
    from src.agent.runtime import create_runtime
    from src.chat.actions import archive
    from src.chat.dialogue import restore
    from src.chat.documents import document_path
    from src.chat.history import open_dialog
    from src.chat.messages import new_dialog
    from src.chat.turn import Chat
    from src.reports.assortment import Catalog, save_version
    from src.reports.business_snapshot import BusinessData
    from src.reports.study import read_study

    with (
        synthetic(fixed=True),
        patch("src.llm.yandex_provider") as model,
        patch("src.agent.strategy_search.yandex_provider") as proposals,
    ):
        chat = Chat(create_runtime(), new_dialog())
        anchor = await chat.ask("Выручка WB за прошлую неделю")
        report = anchor.owner_report_id
        store = archive(chat.runtime.settings)
        cat = Catalog(id="c", report_id=report, captured=datetime.now(UTC), rows=())
        await save_version(store, report, "catalog", "", cat)
        snap = company().model_copy(update={"report_id": report})
        data = BusinessData(id=snap.id, snapshot=snap, projections=(), excluded={})
        await save_version(store, report, "business", "c/four", data)
        first = await chat.ask(
            "Что если спрос WB вырастет на 30%, а поставка сырья задержится на неделю?"
        )
        assert "Условный расчёт" in first.content, first.content
        assert first.plots and first.evidence
        state = restore(chat.dialog.messages)
        study = await read_study(store, report, cat.id, state.choice.study_id)
        assert (
            study.request.scenario.demand_pct == 30
            and study.request.scenario.delivery_delay == 7
        )
        assert study.request.scenario.channel == "wb"
        chat.dialog = await open_dialog(chat.runtime.memory, chat.dialog.id)
        second = await chat.ask("Измени только задержку на 2 дня")
        assert "К предыдущему варианту" in second.content, second.content
        state = restore(chat.dialog.messages)
        revised = await read_study(store, report, cat.id, state.choice.study_id)
        assert revised.parent == study.id
        assert revised.request.scenario == study.request.scenario.model_copy(
            update={"delivery_delay": 2}
        )
        notified = []
        third = await chat.ask(
            "Предложи лучшую стратегию, перемещение 2 ₽/шт., хранение 1 ₽/шт./нед.",
            notify=notified.append,
        )
        assert (
            "Тарифы" in third.content and "известные расходы действий" in third.content
        ), third.content
        assert "Вариант 1" in third.content, third.content
        assert any("Сравниваю варианты" in t for t in notified)
        variant = await chat.ask("Возьми вариант 1 и измени только спрос +10%")
        assert "спрос 10%" in variant.content, variant.content
        await chat.ask("Выручка Ozon")
        back = await chat.ask("Вернись к исследованию")
        assert "спрос 10%" in back.content, back.content
        with patch("src.chat.turn.prepare_document"):
            pdf = await chat.ask("Пришли PDF")
        assert (
            pdf.attachment
            and pdf.selection["study_id"] == variant.selection["study_id"]
        )
        with (
            patch(
                "src.reports.owners.weasy_pdf.render_html_pdf",
                return_value=b"%PDF-local",
            ) as render,
            patch("src.reports.owners.pdf_exports.weasyprint_executable"),
        ):
            path = await document_path(chat.runtime.settings, pdf, directory=tmp_path)
            assert (
                "Исследование" in path.name and "спрос 10%" in render.call_args.args[0]
            )
            assert (
                await document_path(chat.runtime.settings, pdf, directory=tmp_path)
                == path
            )
            render.assert_called_once()
        model.assert_not_called()
        proposals.assert_not_called()


@pytest.mark.parametrize(
    ("text", "demand", "days"),
    [
        (
            "Что если спрос WB упадёт на 12,5%, а сырьё задержится на 14 дней?",
            "-12.5",
            14,
        ),
        ("Смоделируй плохой сценарий", "-20", 7),
        ("Смоделируй благоприятный сценарий", "20", 0),
        ("Что если поставка задержится на 2 нед.?", "0", 14),
    ],
)
def test_assumptions_in_first_message(text, demand, days):
    from decimal import Decimal

    from src.chat.intents import understand
    from src.chat.strategy import parameters, resolve_study

    task = resolve_study(understand(text), None, False)
    assert task.period.kind == "week"
    params = parameters(task)
    assert params.scenario.demand_pct == Decimal(demand)
    assert params.scenario.delivery_delay == days


@pytest.mark.parametrize(
    "text",
    [
        "Что если спрос на 20%?",
        "Что если спрос +20%, спрос -10%?",
        "Что если поставка задержится на 500 дней?",
        "Что если спрос WB и Ozon +40%?",
    ],
)
def test_study_does_not_guess_parameters(text):
    from src.chat.intents import understand
    from src.chat.strategy import parameters, resolve_study
    from src.tools.calendar import PeriodIssue

    with pytest.raises(PeriodIssue):
        parameters(resolve_study(understand(text), None, False))


@pytest.mark.anyio
async def test_cancel_search_joins_child():
    import asyncio
    import multiprocessing
    import time

    from src.analytics.decision_worker import compute
    from src.analytics.linked import ScenarioDefinition
    from src.analytics.policies import OptimizationRequest

    running = set(multiprocessing.active_children())
    request = OptimizationRequest(scenario=ScenarioDefinition())
    job = asyncio.create_task(
        compute(company(), request, (), None, time.monotonic() + 600, lambda _: None)
    )
    await asyncio.sleep(0.01)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert not set(multiprocessing.active_children()) - running


def test_confirmed_arrival_replaces_new_batch_and_does_not_cover_earlier_sales():
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
    from src.analytics.production_plan import Lot, Receipt

    s = delayed_company()
    sku = s.lines[0].sku
    stock = {
        **s.inputs.stock,
        sku: Stock(
            physical=0,
            receipts=(
                Receipt(
                    id="already",
                    quantity=40,
                    due=MON + timedelta(days=7),
                    kind="production",
                ),
            ),
        ),
    }
    inputs = s.inputs.model_copy(
        update={"lots": {sku: Lot(lead_days=7)}, "stock": stock}
    )
    result = simulate(
        s.model_copy(update={"inputs": inputs}), ScenarioDefinition(), DecisionPolicy()
    )
    assert [w.production for w in result.weeks] == [0, 40, 40, 0]
    assert [w.fulfilled for w in result.weeks] == [0, 40, 40, 40]
    assert result.weeks[-1].end_stock == 0
    assert result.total("shortage") == 40


def test_minimum_lot_cannot_overdraw_materials():
    from decimal import Decimal

    from src.analytics.feasible_output import produce
    from src.analytics.production_plan import Lot

    s = company(0, 8)
    key = s.lines[0].sku
    inputs = s.inputs.model_copy(update={"lots": {key: Lot(minimum=10)}})
    state = BusinessState(s)
    outcome = produce(state, inputs, key, Decimal(50))
    assert outcome.produced == 0 and outcome.shortages
    state.verify()


@pytest.mark.anyio
async def test_portfolio_isolates_bad_card_but_never_transport(monkeypatch):
    from collections import namedtuple
    from types import SimpleNamespace

    from src.integrations.onec.odata import ODataIssue
    from src.reports import portfolio as reader

    class Batch(namedtuple("Batch", ["series"])):
        def model_copy(self, *, update):
            return self._replace(**update)

    fore = Batch([SimpleNamespace(sku="bad"), SimpleNamespace(sku="known")])
    error = "planning_forecast_units_not_pieces"

    async def read(settings, piece, *args, **kwargs):
        if any(s.sku == "bad" for s in piece.series):
            raise ODataIssue(error)
        return company().inputs

    monkeypatch.setattr(reader, "capture_planning_inputs", read)
    rejected = {}
    inputs = await reader.capture_portfolio(None, fore, None, rejected=rejected)
    assert inputs == company().inputs and rejected == {"bad": error}
    error = "planning_transport"
    with pytest.raises(ODataIssue, match=error):
        await reader.capture_portfolio(None, fore, None, rejected={})


def test_transfer_scoped_to_shared_article():
    from src.analytics.linked import DecisionPolicy, simulate
    from src.chat.intents import understand
    from src.chat.strategy import parameters, resolve_study, scoped
    from src.reports.business_snapshot import BusinessData
    from src.tools.calendar import PeriodIssue

    s = company()
    bundle = BusinessData(
        id=s.id, snapshot=s, projections=(), articles=("AA42", "AA42"), excluded={}
    )
    task = resolve_study(
        understand("Перенеси спрос 20 шт. артикула AA42 из розницы в WB"), None, True
    )
    req = scoped(task, parameters(task), bundle)
    assert req.scenario.shifts[0].destination == s.lines[0].key
    assert simulate(s, req.scenario, DecisionPolicy()).total("margin") == 28000
    with pytest.raises(PeriodIssue, match="связи"):
        scoped(
            task,
            parameters(task),
            bundle.model_copy(update={"articles": ("OTHER", "OTHER")}),
        )
    with pytest.raises(PeriodIssue, match="покупателей"):
        resolve_study(
            understand(
                "Что если 20 покупателей перейдут из WB в опт и изменятся продажи?"
            ),
            None,
            True,
        )


def test_stock_turnover_is_conditional():
    from src.analytics.business import stock_diagnosis
    from src.reports.assortment import Product

    row = Product(label="Товар", channel="wb", key="a", stock=5, revenue=200, units=20)
    old = row.model_copy(update={"stock": 15})
    assert "2 оборота" in " ".join(stock_diagnosis(old, row))
    assert "не доказывает" in " ".join(stock_diagnosis(old, row))
    assert "нужны два" in " ".join(stock_diagnosis(None, row))


def test_partial_margin_not_used_for_ranking():
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
    from src.analytics.optimization import optimize
    from src.analytics.policies import OptimizationRequest

    s = company()
    s = s.model_copy(
        update={"lines": (s.lines[0].model_copy(update={"cost": None}), s.lines[1])}
    )
    res = simulate(s, ScenarioDefinition(), DecisionPolicy())
    assert res.total("margin") is None
    assert res.total("covered_margin") == 20000 and res.total("covered_sales") == 40
    assert not optimize(
        s, OptimizationRequest(goal="margin", scenario=ScenarioDefinition())
    ).selected
