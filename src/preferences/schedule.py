"""Управление одной задачей этой установки под текущей учётной записью."""

import hashlib
import os
import subprocess
from datetime import datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

from src.preferences.profile import atomic_write
from src.reports.owners.schedule import MOSCOW, WeeklyReportSchedule, plan_weekly_report

DAYS = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)
XML_DAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def schedule_from(values):
    start = time.fromisoformat(values.get("SVODKA_TIME", "10:28"))
    if start.second or start.microsecond or start.tzinfo or start > time(23, 58):
        raise ValueError("Укажите часы и минуты до 23:59 по Москве.")
    deadline = datetime.combine(datetime.now(MOSCOW).date(), start) + timedelta(
        minutes=92
    )
    return WeeklyReportSchedule(
        weekday=int(values.get("SVODKA_WEEKDAY", "0")),
        start_time=start,
        ready_by=deadline.time() if deadline.time() > start else time(23, 59, 59),
    )


def task_xml(root, values):
    schedule = schedule_from(values)
    day = XML_DAYS[schedule.weekday]
    slot = plan_weekly_report(datetime.now(MOSCOW), schedule)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<Triggers><CalendarTrigger><StartBoundary>{slot.scheduled_at.isoformat()}</StartBoundary>
<ScheduleByWeek><WeeksInterval>1</WeeksInterval><DaysOfWeek><{day}/></DaysOfWeek></ScheduleByWeek>
</CalendarTrigger></Triggers>
<Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable></Settings>
<Actions Context="Author"><Exec><Command>{escape(str(root / "Svodka-cli.exe"))}</Command>
<Arguments>schedule --working --execute --use-profile</Arguments>
<WorkingDirectory>{escape(str(root))}</WorkingDirectory></Exec></Actions></Task>"""


def apply_schedule(root: Path, values):
    if not (root / "Svodka-cli.exe").is_file():
        raise ValueError("Управление расписанием доступно в установленной Сводке.")
    task = (
        "Svodka-"
        + hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()[:20]
    )

    def run(*args):
        return subprocess.run(
            [str(Path(os.environ["SystemRoot"]) / "System32" / "schtasks.exe"), *args],
            capture_output=True,
            timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )

    if values.get("SVODKA_SCHEDULE") != "true":
        run("/Delete", "/TN", task, "/F")
        return
    with TemporaryDirectory() as tmp:
        xml = Path(tmp) / "weekly.xml"
        xml.write_text(task_xml(root, values), encoding="utf-16")
        run("/Create", "/TN", task, "/XML", str(xml), "/F")


def schedule_status(root, values):
    if values.get("SVODKA_SCHEDULE") != "true":
        return "Расписание выключено."
    slot = plan_weekly_report(datetime.now(MOSCOW), schedule_from(values))
    log = root / "data" / "last-release.txt"
    last = log.read_text(encoding="utf-8") if log.is_file() else "не выполнялся"
    return f"Последний запуск — {last}. Следующий по расписанию — {slot.next_scheduled_at:%d.%m.%Y %H:%M} МСК."


def record_execution(root, status):
    stamp = datetime.now(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
    atomic_write(root / "data" / "last-release.txt", f"{stamp} · {status}".encode())
