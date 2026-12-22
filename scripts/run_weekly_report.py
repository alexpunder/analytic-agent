"""Выполнить один тик пилотного выпуска розничной сводки."""

import argparse
import asyncio
from datetime import UTC, datetime, time

from pydantic import ValidationError

from src.core.config import AppSettings
from src.integrations.onec.odata import ODataSettings
from src.reports.onec_odata import ODataWeekReports
from src.reports.onec_odata_schedule import run_weekly_report
from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report
from src.storage.sqlite import SQLiteDatabase


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    defaults = WeeklyReportSchedule()
    parser.add_argument(
        "--execute",
        action="store_true",
        required=True,
        help="Разрешить реальный сбор в открытом окне",
    )
    parser.add_argument(
        "--start-time", type=time.fromisoformat, default=defaults.start_time
    )
    parser.add_argument(
        "--ready-by", type=time.fromisoformat, default=defaults.ready_by
    )
    args = parser.parse_args()
    try:
        slot = plan_weekly_report(
            datetime.now(UTC),
            WeeklyReportSchedule(start_time=args.start_time, ready_by=args.ready_by),
        )
        app = AppSettings()
        settings = ODataSettings()
    except ValidationError:
        parser.error("Проверьте параметры расписания, приложения и OData")
    reports = ODataWeekReports(
        SQLiteDatabase(app.resolve_path(app.memory_db_path)), app.owner_id
    )
    result = asyncio.run(run_weekly_report(reports, settings, slot))
    print(result.model_dump_json(indent=2))
    return int(result.status in {"blocked", "partial", "failed"})


if __name__ == "__main__":
    raise SystemExit(main())
