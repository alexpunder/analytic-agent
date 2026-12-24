"""Условный баланс по наблюдаемой рознице. Никакой записи рабочих версий и утверждения."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal as D

from src.analytics.demand_forecast import DemandForecast, ForecastPoint, ForecastSeries
from src.analytics.demand_history import DemandCutoff
from src.analytics.forecast_candidates import alternatives
from src.analytics.production_plan import PlanningInputs, Stock, build_production_plan
from src.integrations.onec.odata import MOSCOW
from src.validation.archive import checksum, compare
from src.validation.backtest import methods, training
from src.validation.requirements import archived, verify
from src.validation.series import WEEK, build_series


def simulated_forecast(start, values, scenario):
    series = []
    for sku, pred in sorted(values.items()):
        series.append(
            ForecastSeries(
                sku=sku,
                method="selected",
                status="complete",
                paired_weeks=0,
                mae_units=None,
                volume_bias_units=None,
                points=tuple(
                    ForecastPoint(
                        week_start=start + i * WEEK,
                        predicted_units=v,
                        actual_units=None,
                    )
                    for i, v in enumerate(pred)
                ),
            )
        )
    return DemandForecast(
        forecast_id=checksum(str((start, scenario, series)).encode()),
        training_history_id="validation",
        actual_history_id=None,
        mode="synthetic",
        channel="retail",
        cutoff=DemandCutoff(
            decision_at=datetime.combine(start, datetime.min.time(), MOSCOW),
            availability="retrospective",
        ),
        target_start=start,
        horizon_weeks=4,
        series=tuple(series),
    )


def consequences(plan, observed, *, factor=D(1), lag=False, missing_material=False):
    """Продажи нетто уменьшают доступный остаток. Дефицит учитывается однократно как упущенное количество."""
    balance = {k: s.physical - s.protected for k, s in plan.stock.items()}
    materials = defaultdict(D)
    shortages = defaultdict(D)
    production = defaultdict(D)
    delayed = defaultdict(D)
    lost = defaultdict(D)
    for row in plan.rows:
        k = row.key
        if row.quantity is None or row.demand is None or k not in balance:
            raise ValueError("Неполная строка условного расчёта")
        if k in observed:
            production[k] += row.quantity
            demand = observed[k][(row.week - plan.stock_at) // WEEK] * factor
            balance[k] += row.quantity + row.receipts - demand
            if balance[k] < 0:
                lost[k] += -balance[k]
                balance[k] = D(0)
        else:
            materials[k] += row.demand
            arrival = delayed[k] if lag else row.quantity
            delayed[k] = row.quantity
            balance[k] += (
                row.receipts + (0 if missing_material else arrival) - row.demand
            )
            if balance[k] < 0:
                shortages[k] += -balance[k]
                balance[k] = D(0)
    return {
        "lost_units": sum(lost.values()),
        "remaining_units": sum(balance[k] for k in observed),
        "output": dict(production),
        "material_need": dict(materials),
        "material_shortage": dict(shortages),
        "early_gaps": sum(bool(r.timing and r.timing.early_gap) for r in plan.rows),
        "late_orders": sum(
            bool(r.order_by and r.order_by < plan.stock_at) for r in plan.rows
        ),
    }


def actuals(block, inputs, eligible):
    if block["movements"] is None:
        return None
    outputs, consumed, standard = defaultdict(D), defaultdict(D), defaultdict(D)
    for doc in block["movements"]:
        for _, k, direction, v in doc:
            if k in eligible and direction in ("Receipt", "Приход"):
                outputs[k] += D(v)
            elif direction in ("Expense", "Расход"):
                consumed[k] += D(v)
    for k, n in outputs.items():
        for part in inputs.recipes[k].components:
            standard[part.key] += n * part.per_unit
    return {
        "output": dict(outputs),
        "shared_document_expense": dict(consumed),
        "norm_for_observed_output": dict(standard),
        "expense_attributable": False,
    }


def scenario(block, inputs, series, roots):
    start = date.fromisoformat(block["day"])
    stocks = {k: Stock.model_validate(v) for k, v in block["stock"].items()}
    test_inputs = inputs.model_copy(
        update={
            "stock_at": start,
            "stock": stocks,
            "revision": "scenario-" + str(start),
            "control": None,
        }
    )
    choices = defaultdict(dict)
    skipped = {}
    for key in roots:
        item = inputs.items[key]
        s = series.get(str(item.id))
        if item.characteristic.int or not s or key not in inputs.recipes:
            skipped[key] = "mapping"
            continue
        observed = tuple(s.points.get(start + i * WEEK) for i in range(4))
        past = training(s.points, start)
        forecasts = methods(past, start, 4)
        if None in observed or "mean_4" not in forecasts:
            skipped[key] = "history"
            continue
        options = alternatives(past, start, 4, forecasts)
        choices["current"][key] = forecasts["current"]
        choices["median_trial"][key] = options["median"]
        choices["mean_4"][key] = forecasts["mean_4"]
        choices["oracle"][key] = observed
    results = {}
    observation = actuals(block, inputs, choices.get("current", {}))
    for label, values in choices.items():
        forecast = simulated_forecast(start, values, label)
        plan = build_production_plan(forecast, test_inputs, "selected")
        differences = [
            r for r in verify(forecast, test_inputs, plan) if r["status"] != "match"
        ]
        if differences:
            raise ValueError("Не совпала независимая проверка баланса")
        result = consequences(plan, choices["oracle"])
        if observation is not None:
            result["output_difference"] = {
                k: n - observation["output"].get(k, 0)
                for k, n in result["output"].items()
            }
        if label == "current":
            result["stress"] = {
                "sales_plus_20": consequences(plan, choices["oracle"], factor=D("1.2")),
                "delivery_lag": consequences(plan, choices["oracle"], lag=True),
                "no_supply": consequences(
                    plan, choices["oracle"], missing_material=True
                ),
            }
        results[label] = result
    return {
        "start": start,
        "conditional": True,
        "skipped": skipped,
        "comparisons": results,
        "observed": observation,
        "no_available_stock": [
            k for k in roots if stocks[k].physical <= stocks[k].protected
        ],
    }


def production(run):
    if "plans" not in run.meta["files"]:
        return {"status": "missing"}
    records = run.read("plans")
    previous = PlanningInputs.model_validate(records[-1]["inputs"])
    fresh = (
        PlanningInputs.model_validate(run.read("fresh"))
        if "fresh" in run.meta["files"]
        else None
    )
    roots = records[-1]["body"]["forecast_skus"]
    series = {
        s.key: s
        for s in build_series(run)
        if s.level == "product" and s.channel == "retail"
    }
    blocks = [
        run.read(k) for k in sorted(run.meta["files"]) if k.startswith("balance-")
    ]
    return {
        "archived": archived(records),
        "fresh_recipes": compare(
            "versions", True, fresh.recipes == previous.recipes if fresh else None
        ),
        "movement_control": compare(
            "stock_register",
            "matched",
            fresh.control.state if fresh and fresh.control else None,
        ),
        "positions": len(roots),
        "materials": len(previous.items) - len(roots),
        "historical_spec_confirmed": False,
        "scheduled_receipts_in_history": False,
        "dates": [scenario(b, previous, series, roots) for b in blocks],
    }
