"""Выполнить один тик пилотного выпуска розничной сводки."""

import argparse
import asyncio
import json
import sqlite3
from datetime import UTC, datetime, time

from pydantic import ValidationError

from src.core.config import AppSettings
from src.integrations.onec.odata import ODataSettings
from src.reports.onec_odata import ODataWeekReports
from src.reports.onec_odata_schedule import run_weekly_report
from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report
from src.storage.sqlite import SQLiteDatabase


async def working_release(app, slot, recipient):
    """Формировать полный выпуск в том же окне и архиве, что и вручную."""
    from src.reports.owners.hybrid import hybrid_archive, working_report_service
    from src.reports.owners.models import OwnerReportRequest
    from src.reports.owners.smtp import (
        SmtpSettings,
        deliver_working_report,
        smtp_address,
    )

    if slot.phase != "due":
        return {"status": slot.phase}
    if recipient is not None:
        recipient = smtp_address(recipient)
        smtp = SmtpSettings()
    archive = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    run = await working_report_service(app, archive).create(
        OwnerReportRequest(week_start=slot.period.start, include_yoy=True)
    )
    result = {"id": run.id, "status": run.status, "data_status": run.data_status}
    if recipient and run.status == "ready":
        result["delivery"] = (
            await deliver_working_report(archive, run.id, smtp, recipient)
        ).status
    return result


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
    parser.add_argument(
        "--working",
        action="store_true",
        help="Собрать рабочую сводку 1С и маркетплейсов",
    )
    parser.add_argument(
        "--send-to", metavar="EMAIL", help="Отправить PDF рабочей сводки"
    )
    parser.add_argument(
        "--use-profile",
        action="store_true",
        help="Выполнить включённое расписание Windows",
    )
    args = parser.parse_args()
    if args.use_profile:
        from src.preferences.profile import Profile
        from src.preferences.schedule import record_execution, schedule_from

        if not (args.working and args.execute) or args.send_to:
            parser.error("Профиль используется только для настроенной задачи")
        profile = Profile()
        profile.activate()
        values = profile.values()
        if values.get("SVODKA_SCHEDULE") != "true":
            return 0
        if values.get("SVODKA_AUTO_SEND") == "true":
            args.send_to = values.get("SMTP_RECIPIENT", "")
        schedule = schedule_from(values)
        record_execution(profile.root, "запуск")
    if args.send_to is not None and not args.working:
        parser.error("--send-to требует --working")
    try:
        slot = plan_weekly_report(
            datetime.now(UTC),
            schedule
            if args.use_profile
            else WeeklyReportSchedule(
                start_time=args.start_time, ready_by=args.ready_by
            ),
        )
        app = AppSettings()
        settings = ODataSettings()
    except ValidationError:
        parser.error("Проверьте параметры расписания, приложения и OData")
    if args.working:
        try:
            release = asyncio.run(working_release(app, slot, args.send_to))
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            if args.use_profile:
                record_execution(profile.root, "ошибка")
            parser.exit(2, "Проверьте параметры источников, архива и SMTP.\n")
        if args.use_profile:
            record_execution(profile.root, release.get("delivery", release["status"]))
        print(json.dumps(release, ensure_ascii=False))
        return int(
            release["status"] not in ("waiting", "ready", "late")
            or release.get("delivery", "sent") != "sent"
        )
    reports = ODataWeekReports(
        SQLiteDatabase(app.resolve_path(app.memory_db_path)), app.owner_id
    )
    result = asyncio.run(run_weekly_report(reports, settings, slot))
    print(result.model_dump_json(indent=2))
    return int(result.status in {"blocked", "partial", "failed"})


if __name__ == "__main__":
    raise SystemExit(main())
