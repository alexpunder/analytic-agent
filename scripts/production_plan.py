"""Сборка, чтение и подтверждение локального плана производства и закупок."""

import argparse
import asyncio
import sqlite3
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from src.analytics.demand_forecast import METHODS, DemandForecast
from src.analytics.production_plan import Adjustment
from src.core.config import AppSettings
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_planning import (
    PlanningProfile,
    capture_planning_inputs,
    forecast_from_onec,
)
from src.reports.demand_forecast import read_forecast_snapshot
from src.reports.production_plan import ProductionPlanStore, read_calibration_history
from src.storage.sqlite import SQLiteDatabase


async def _run(args, app):
    store = ProductionPlanStore(
        SQLiteDatabase(app.resolve_path(app.production_plan_db_path)), app.owner_id
    )
    if args.action == "create":
        profile_path = args.profile or app.production_profile_path
        if profile_path is None:
            raise ValueError("Укажите профиль контура 1С")
        profile = PlanningProfile.model_validate_json(
            app.resolve_path(profile_path).read_bytes()
        )
        settings = ODataSettings()
        forecast_path = args.forecast or (
            None if profile.demand_items else app.demand_forecast_path
        )
        forecast = (
            read_forecast_snapshot(app.resolve_path(forecast_path))
            if forecast_path
            else await forecast_from_onec(settings, profile, args.method, args.weeks)
        )
        if not isinstance(forecast, DemandForecast):
            raise ValueError("Для плана нужен одиночный прогноз")
        inputs = await capture_planning_inputs(settings, forecast, args.method, profile)
        history_path = args.history or app.production_history_path
        history = (
            read_calibration_history(app.resolve_path(history_path))
            if history_path
            else None
        )
        return await store.create(forecast, inputs, args.method, history=history)
    if args.action == "revise":
        return await store.revise(
            args.id,
            Adjustment(
                key=args.sku,
                week=args.week,
                demand_delta=args.delta,
                reason=args.reason,
            ),
        )
    if args.action == "approve":
        return await store.approve(args.id, args.note)
    return await store.get(args.id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("create")
    create.add_argument("--forecast", type=Path)
    create.add_argument("--profile", type=Path)
    create.add_argument("--history", type=Path)
    create.add_argument("--method", choices=METHODS, default="mean_4")
    create.add_argument("--weeks", type=int, choices=range(1, 13), default=4)
    for action in ("show", "approve", "revise"):
        p = sub.add_parser(action)
        p.add_argument("id")
        if action == "approve":
            p.add_argument("--note")
        if action == "revise":
            p.add_argument("sku")
            p.add_argument("week", type=date.fromisoformat)
            p.add_argument("delta", type=Decimal)
            p.add_argument("reason")
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args, AppSettings()))
    except ODataIssue as exc:
        print(f"Сбор данных для плана недоступен ({exc.code}).", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, InvalidOperation):
        print("Проверьте файлы, архив и числовые параметры.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if result is None:
        print("План недоступен.", file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
