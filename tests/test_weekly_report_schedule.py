from datetime import date, datetime, time

import pytest

from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report


@pytest.mark.parametrize(
    ("utc_time", "phase", "next_monday"),
    [
        ("2026-12-28T07:27:59+00:00", "waiting", "2026-12-28"),
        ("2026-12-28T07:28:00+00:00", "due", "2027-01-04"),
        ("2026-12-28T08:59:59+00:00", "due", "2027-01-04"),
        ("2026-12-28T09:00:00+00:00", "late", "2027-01-04"),
    ],
)
def test_monday_window_and_year_boundary(utc_time, phase, next_monday):
    slot = plan_weekly_report(datetime.fromisoformat(utc_time), WeeklyReportSchedule())

    assert slot.period.start == date(2026, 12, 21)
    assert slot.period.end == date(2026, 12, 27)
    assert slot.scheduled_at.isoformat() == "2026-12-28T10:28:00+03:00"
    assert slot.phase == phase
    assert slot.next_scheduled_at.date() == date.fromisoformat(next_monday)


def test_period_follows_moscow_monday_not_utc_sunday():
    slot = plan_weekly_report(
        datetime.fromisoformat("2026-12-27T21:15:00+00:00"),
        WeeklyReportSchedule(start_time=time(10), ready_by=time(13)),
    )

    assert slot.period.start == date(2026, 12, 21)
    assert slot.phase == "waiting"
    assert slot.scheduled_at.hour == 10
    assert slot.deadline_at.hour == 13


def test_rejects_naive_time_and_deadline_before_start():
    with pytest.raises(ValueError, match="часовым поясом"):
        plan_weekly_report(datetime(2026, 12, 28, 10), WeeklyReportSchedule())
    with pytest.raises(ValueError, match="позже времени запуска"):
        WeeklyReportSchedule(start_time=time(13), ready_by=time(12))
