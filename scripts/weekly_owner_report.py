"""Собрать или открыть недельный отчёт из OData и API маркетплейсов."""

import argparse
import asyncio
import sqlite3
import sys
from datetime import date

from pydantic import ValidationError

from src.core.config import AppSettings
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.onec.odata import ODataSettings
from src.integrations.wildberries.config import WBSettings
from src.reports.onec_odata import ODataWeekReports
from src.reports.owners.hybrid import HybridWeekService, hybrid_archive
from src.reports.owners.models import MonthlyOwnerReportRequest, OwnerReportRequest
from src.reports.owners.workbooks import WeeklyWorkbookFiles
from src.storage.sqlite import SQLiteDatabase


async def _run(args, app):
    store = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    if args.action == "get":
        return await store.get(args.id)
    if args.action == "status":
        return await store.status(args.id)
    service = HybridWeekService(
        store,
        ODataWeekReports(
            SQLiteDatabase(app.resolve_path(app.memory_db_path)), app.owner_id
        ),
        onec=ODataSettings(),
        wb=WBSettings(),
        marketplace=MarketplaceSettings(),
        workbooks=WeeklyWorkbookFiles.from_settings(app),
        inventory_profile_path=(
            app.resolve_path(app.production_profile_path)
            if app.production_profile_path
            else None
        ),
    )
    if args.action == "refresh":
        parent = await store.get(args.id)
        if parent is None:
            return None
        return await service.create(parent.context.request, refresh_id=args.id)
    if args.action == "create-month":
        return await service.create(
            MonthlyOwnerReportRequest(
                month_start=args.month_start,
                through=args.through,
                include_yoy=args.yoy,
            )
        )
    return await service.create(
        OwnerReportRequest(week_start=args.week_start, include_yoy=args.yoy)
    )


def main() -> int:
    """Запустить CLI. Get и status читают архив даже при выключенных API."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("create")
    create.add_argument("week_start", type=date.fromisoformat)
    create.add_argument("--yoy", action="store_true")
    month = commands.add_parser("create-month")
    month.add_argument("month_start", type=date.fromisoformat)
    month.add_argument("--through", required=True, type=date.fromisoformat)
    month.add_argument("--yoy", action="store_true")
    for action in ("get", "status", "refresh"):
        commands.add_parser(action).add_argument("id")
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args, AppSettings()))
    except ValidationError:
        parser.exit(2, "Проверьте параметры периода и настройки источников.\n")
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(2, "Не удалось открыть локальный архив.\n")
    if result is None:
        print("Отчёт недоступен.", file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return int(result.status == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
