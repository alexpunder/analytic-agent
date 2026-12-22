"""Выполнить один тик недельного выпуска на синтетических данных."""

import argparse
import asyncio
import sqlite3
from datetime import UTC, datetime, time
from pathlib import Path

from pydantic import StrictBool, ValidationError

from src.reports.owners.base import ID, Contract
from src.reports.owners.demo_service import demo_report_service
from src.reports.owners.release import run_demo_release
from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report


class DemoReleaseConfig(Contract):
    db_path: Path
    owner: ID = "local"
    wb_account: ID = "owners-demo-wb"
    onec_database: ID = "owners-demo-onec"
    pending_costs: StrictBool = False
    start_time: time = time(10, 28)
    ready_by: time = time(12)


def main() -> int:
    """Прочитать JSON профиля и вывести результат тика в JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, required=True, help="Путь к JSON демо-профиля"
    )
    parser.add_argument(
        "--as-of", type=datetime.fromisoformat, help="Время демо в ISO 8601"
    )
    args = parser.parse_args()
    try:
        path = args.config.resolve()
        config = DemoReleaseConfig.model_validate_json(path.read_bytes())
        slot = plan_weekly_report(
            args.as_of or datetime.now(UTC),
            WeeklyReportSchedule(
                start_time=config.start_time, ready_by=config.ready_by
            ),
        )
        service = demo_report_service(
            (path.parent / config.db_path).resolve(),
            owner=config.owner,
            wb_account=config.wb_account,
            onec_database=config.onec_database,
        )
        result = asyncio.run(
            run_demo_release(service, slot, pending_costs=config.pending_costs)
        )
    except (ValidationError, ValueError):
        parser.exit(2, "Проверьте JSON демо-профиля и параметры расписания.\n")
    except (OSError, sqlite3.Error):
        parser.exit(2, "Не удалось открыть демо-профиль или SQLite.\n")
    print(result.model_dump_json(indent=2))
    return int(
        result.status == "failed"
        or result.report_delivery not in (None, "sent")
        or result.delay_delivery not in (None, "sent")
    )


if __name__ == "__main__":
    raise SystemExit(main())
