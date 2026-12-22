"""Показать недельный слот ЛПР без создания отчёта."""

import argparse
from datetime import UTC, datetime, time

from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    defaults = WeeklyReportSchedule()
    parser.add_argument(
        "--as-of", type=datetime.fromisoformat, help="Момент проверки в ISO 8601"
    )
    parser.add_argument(
        "--start-time", type=time.fromisoformat, default=defaults.start_time
    )
    parser.add_argument(
        "--ready-by", type=time.fromisoformat, default=defaults.ready_by
    )
    args = parser.parse_args()
    try:
        plan = plan_weekly_report(
            args.as_of or datetime.now(UTC),
            WeeklyReportSchedule(start_time=args.start_time, ready_by=args.ready_by),
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(plan.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
