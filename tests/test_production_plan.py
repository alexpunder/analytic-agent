from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest

from src.analytics.demand_forecast import DemandForecast, ForecastPoint, ForecastSeries
from src.analytics.demand_history import (
    DemandCoverage,
    DemandCutoff,
    DemandHistoryInput,
    DemandMovement,
)
from src.analytics.production_evidence import Location, LocationStock
from src.analytics.production_plan import (
    Adjustment,
    Component,
    Item,
    Lot,
    PlanningInputs,
    Receipt,
    Recipe,
    Stock,
    build_production_plan,
)
from src.analytics.production_uncertainty import evaluate_forecast
from src.integrations.onec.odata_planning import (
    AMOUNT,
    BALANCES,
    STOCK,
    PlanningProfile,
    _Reader,
)
from src.reports.production_plan import ProductionPlanStore
from src.storage.sqlite import SQLiteDatabase
from src.tools.production_plan import register_production_plan_tool
from src.tools.registry import ToolRegistry

WEEK = date(2026, 12, 21)
NOW = datetime(2026, 12, 22, tzinfo=UTC)
PRODUCT = Item(id=UUID(int=1), label="Готовое изделие", unit="шт", piece=True)
MATERIAL = Item(id=UUID(int=2), label="Сырьё", unit="кг")


def scenario():
    forecast = DemandForecast(
        forecast_id="forecast",
        training_history_id="history",
        actual_history_id=None,
        mode="synthetic",
        channel="retail",
        cutoff=DemandCutoff(decision_at=NOW, availability="synthetic"),
        target_start=WEEK,
        horizon_weeks=2,
        series=(
            ForecastSeries(
                sku=PRODUCT.key,
                method="mean_4",
                status="complete",
                points=tuple(
                    ForecastPoint(
                        week_start=WEEK + timedelta(weeks=i),
                        predicted_units=Decimal(10),
                        actual_units=None,
                    )
                    for i in range(2)
                ),
                paired_weeks=0,
                mae_units=None,
                volume_bias_units=None,
            ),
        ),
    )
    inputs = PlanningInputs(
        observed_at=NOW,
        stock_at=WEEK,
        scope_id="scope",
        revision="confirmed-source",
        items={PRODUCT.key: PRODUCT, MATERIAL.key: MATERIAL},
        recipes={
            PRODUCT.key: Recipe(
                version_id="recipe-1",
                components=(Component(key=MATERIAL.key, per_unit=2),),
            )
        },
        stock={
            PRODUCT.key: Stock(
                physical=2,
                protected=1,
                receipts=(
                    Receipt(id="production", due=WEEK, quantity=3, kind="production"),
                ),
            ),
            MATERIAL.key: Stock(
                physical=8,
                protected=3,
                receipts=(
                    Receipt(id="purchase", due=WEEK, quantity=3, kind="purchase"),
                    Receipt(
                        id="future",
                        due=WEEK + timedelta(weeks=1),
                        quantity=5,
                        kind="purchase",
                    ),
                ),
            ),
        },
        lots={
            PRODUCT.key: Lot(multiple=5),
            MATERIAL.key: Lot(minimum=13, multiple=4, lead_days=2),
        },
    )
    return forecast, inputs


def test_plan_explodes_only_net_production_and_moves_planned_lots_forward():
    forecast, inputs = scenario()
    plan = build_production_plan(forecast, inputs, "mean_4")
    product, material, next_product, next_material = plan.rows
    assert (
        product.opening,
        product.receipts,
        product.shortage,
        product.quantity,
        product.expected_end,
    ) == (1, 3, 6, 10, 4)
    assert (
        material.demand,
        material.opening,
        material.receipts,
        material.shortage,
        material.quantity,
        material.expected_end,
    ) == (20, 5, 3, 12, 16, 4)
    assert material.requirements[0].recipe_id == "recipe-1"
    assert material.order_by == WEEK - timedelta(days=2)
    assert (next_product.opening, next_product.receipts, next_product.quantity) == (
        4,
        0,
        10,
    )
    assert (next_material.opening, next_material.receipts, next_material.shortage) == (
        4,
        5,
        11,
    )


def test_unknown_stock_propagates_and_cyclic_specifications_are_rejected():
    forecast, inputs = scenario()
    missing = inputs.model_copy(
        update={"stock": {MATERIAL.key: inputs.stock[MATERIAL.key]}}
    )
    result = build_production_plan(forecast, missing, "mean_4")
    assert all(r.quantity is None for r in result.rows)
    cyclic = inputs.model_copy(
        update={
            "recipes": {
                **inputs.recipes,
                MATERIAL.key: Recipe(
                    version_id="recursion",
                    components=(Component(key=PRODUCT.key, per_unit=1),),
                ),
            }
        }
    )
    with pytest.raises(ValueError, match="Цикл"):
        build_production_plan(forecast, cyclic, "mean_4")


@pytest.mark.anyio
async def test_adjustment_and_approval_preserve_previous_snapshot(tmp_path):
    forecast, inputs = scenario()
    database = SQLiteDatabase(tmp_path / "production.sqlite3")
    store = ProductionPlanStore(database, "manager")
    original = await store.create(forecast, inputs, "mean_4")
    assert (await store.approve(original.plan.id)).approved_at is not None
    change = Adjustment(
        key=PRODUCT.key, week=WEEK, demand_delta=5, reason="Разовый заказ"
    )
    revised = await store.revise(original.plan.id, change)
    assert revised.parent_id == original.plan.id and revised.approved_at is None
    assert (revised.plan.rows[0].quantity, revised.plan.rows[1].demand) == (15, 30)
    reverted = await store.revise(
        revised.plan.id, change.model_copy(update={"demand_delta": Decimal(0)})
    )
    assert (
        reverted.plan.rows == original.plan.rows
        and reverted.plan.id != original.plan.id
    )
    assert reverted.approved_at is None
    assert (
        await ProductionPlanStore(database, "someone-else").get(revised.plan.id) is None
    )
    registry = ToolRegistry()
    register_production_plan_tool(registry, store)
    tool = next(
        item for item in registry.definitions if item.name == "get_production_plan"
    )
    result = await tool.function(plan_id=revised.plan.id, sku=MATERIAL.key)
    assert tool.read_only and result.fact_count == 2 and "Сырьё" in result.text
    assert set(registry.names) == {
        "get_production_plan",
        "get_production_plan_line",
        "get_production_plan_validation",
    }


def test_timing_keeps_friday_delivery_out_of_monday_and_prior_suggestions_out_of_firm_stock():
    forecast, inputs = scenario()
    destination = Location(organization=UUID(int=5), warehouse=UUID(int=6))
    remote = Location(organization=UUID(int=5), warehouse=UUID(int=7))
    stocks = {
        **inputs.stock,
        MATERIAL.key: Stock(
            physical=8,
            protected=3,
            location_coverage=True,
            locations=(
                LocationStock(
                    organization=remote.organization,
                    warehouse=remote.warehouse,
                    physical=8,
                    protected=3,
                ),
            ),
            receipts=(
                Receipt(
                    id="friday",
                    due=WEEK + timedelta(days=4),
                    quantity=20,
                    kind="purchase",
                    location=remote,
                ),
            ),
        ),
    }
    plan = build_production_plan(
        forecast,
        inputs.model_copy(update={"stock": stocks, "target": destination}),
        "mean_4",
    )
    weeks = [r for r in plan.rows if r.key == MATERIAL.key]
    assert weeks[0].shortage == 0
    assert weeks[0].timing.early_gap == 15 and weeks[0].timing.arrivals_later == 20
    assert weeks[0].timing.target_gap == 20
    assert weeks[0].timing.state == "late" and weeks[
        0
    ].timing.available_on == WEEK + timedelta(days=4)
    assert weeks[1].timing.firm_opening == 5
    products = [r for r in plan.rows if r.key == PRODUCT.key]
    assert products[1].opening == 4 and products[1].timing.firm_opening == -6
    same_day = stocks[MATERIAL.key].model_copy(
        update={
            "receipts": (
                Receipt(
                    id="monday", due=WEEK, quantity=20, kind="purchase", location=remote
                ),
            )
        }
    )
    monday = build_production_plan(
        forecast,
        inputs.model_copy(update={"stock": {**stocks, MATERIAL.key: same_day}}),
        "mean_4",
    )
    material = next(row for row in monday.rows if row.key == MATERIAL.key)
    assert (
        material.timing.state == "same_day_unverified"
        and material.timing.early_gap == 15
    )
    assert material.timing.arrivals_by_need == 20 and material.shortage == 0


def _validation_history(points):
    start = WEEK - timedelta(weeks=len(points))
    weeks = [start + timedelta(weeks=i) for i in range(len(points))]
    return DemandHistoryInput(
        source_revision="closed",
        mode="synthetic",
        channel="retail",
        skus=(PRODUCT.key,),
        start=start,
        end_exclusive=WEEK,
        movements=tuple(
            DemandMovement(
                row_id=f"row-{i}", sku=PRODUCT.key, day=day, kind="sale", units=units
            )
            for i, (units, day) in enumerate(zip(points, weeks, strict=True))
        ),
        complete_weeks=tuple(
            DemandCoverage(sku=PRODUCT.key, week_start=day) for day in weeks
        ),
    )


def test_uncertainty_uses_earlier_calibration_and_reports_short_or_poor_holdout():
    forecast, _ = scenario()
    short = evaluate_forecast(forecast, "mean_4", _validation_history([10] * 12))
    quiet = evaluate_forecast(forecast, "mean_4", _validation_history([10] * 36))
    shifted = evaluate_forecast(
        forecast, "mean_4", _validation_history([10] * 28 + [85] * 8)
    )
    assert [r.status for r in short] == ["insufficient_history"] * 2
    assert all(r.upper is None for r in short)
    assert quiet[0].status == "evaluated" and quiet[0].covered_weeks == 8
    assert quiet[0].wilson_lower < Decimal("0.95")
    assert shifted[0].status == "coverage_below_target"
    assert (
        shifted[0].lower == quiet[0].lower and shifted[0].upper == quiet[0].upper == 10
    )


@pytest.mark.anyio
async def test_observed_plan_requires_reviewer_comment_and_chat_has_no_model_call(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    import src.llm as llm

    forecast, inputs = scenario()
    store = ProductionPlanStore(
        SQLiteDatabase(tmp_path / "production.sqlite3"), "owner"
    )
    saved = await store.create(
        forecast.model_copy(update={"mode": "observed"}), inputs, "mean_4"
    )
    with pytest.raises(ValueError, match="предупреждениям"):
        await store.approve(saved.plan.id)
    confirmed = await store.approve(saved.plan.id, "Срок проверяется отдельно")
    assert confirmed.review_note == "Срок проверяется отдельно"
    assert (
        await store.approve(saved.plan.id, "Перезаписать")
    ).review_note == confirmed.review_note
    registry = ToolRegistry()
    register_production_plan_tool(registry, store)
    monkeypatch.setattr(llm, "create_runtime", lambda: SimpleNamespace(tools=registry))
    monkeypatch.setattr(
        llm,
        "OpenAIProvider",
        lambda *a, **k: pytest.fail("Ответ по плану вызывает модель"),
    )
    history = []
    first = "".join(
        [
            part
            async for part in llm.stream_reply(
                f"Проверь план сырья {saved.plan.id}", history, llm.ChatSettings()
            )
        ]
    )
    assert "покрытия" in first and saved.plan.id in first
    followup = "".join(
        [
            part
            async for part in llm.stream_reply(
                f"Почему {MATERIAL.key} {WEEK}", history, llm.ChatSettings()
            )
        ]
    )
    assert "Ранний дефицит" in followup and saved.plan.id in followup
    ambiguous = "".join(
        [
            part
            async for part in llm.stream_reply(
                f"Почему {MATERIAL.key} {WEEK} {WEEK + timedelta(weeks=1)}",
                history,
                llm.ChatSettings(),
            )
        ]
    )
    assert "одну неделю" in ambiguous


@pytest.mark.anyio
async def test_odata_balance_projections_stay_in_selected_scope():
    org, warehouse = UUID(int=4), UUID(int=5)

    def handle(request):
        assert request.method == "GET" and not request.content
        assert request.url.host == "onec.example.test"
        assert f"Организация_Key eq guid''{org}''" in request.url.path
        assert f"СтруктурнаяЕдиница_Key eq guid''{warehouse}''" in request.url.path
        row = dict.fromkeys(BALANCES[STOCK], str(UUID(int=0)))
        row.update(
            Организация_Key=str(org),
            СтруктурнаяЕдиница_Key=str(warehouse),
            Номенклатура_Key=str(PRODUCT.id),
        )
        row[AMOUNT] = 17
        return httpx.Response(200, json={"odata.count": "1", "value": [row]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        reader = _Reader(
            "https://onec.example.test/odata/standard.odata",
            client,
            PlanningProfile(organizations=(org,), warehouses=(warehouse,)),
        )
        rows = await reader.balances(STOCK, [PRODUCT.id], WEEK)
    assert rows[0][AMOUNT] == 17
