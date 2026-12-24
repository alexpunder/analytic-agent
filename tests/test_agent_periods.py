from datetime import date

import pytest

from src.reports.owners.periods import report_request


@pytest.mark.parametrize(
    "kind,today,start,end",
    [
        ("week", "2021-01-04", "2020-12-28", None),
        ("week", "2026-12-24", "2026-12-14", None),
        ("month", "2024-03-01", "2024-02-01", "2024-02-29"),
        ("half_year", "2026-07-01", "2026-01-01", "2026-06-30"),
        ("half_year", "2027-01-01", "2026-07-01", "2026-12-31"),
        ("year", "2027-01-01", "2026-01-01", "2026-12-31"),
    ],
)
def test_last_closed(kind, today, start, end):
    req = report_request(kind, period="last_closed", today=date.fromisoformat(today))
    if end:
        assert (req.month_start, req.through) == (
            date.fromisoformat(start),
            date.fromisoformat(end),
        )
    else:
        assert req.week_start == date.fromisoformat(start)


def test_cutoff_and_incomplete():
    today = date(2026, 12, 24)
    cutoff = date(2026, 12, 22)
    for kind in ("month", "half_year", "year"):
        req = report_request(kind, period="current", available=cutoff, today=today)
        assert req.through == cutoff
    for args in [
        {"kind": "month", "period": "current", "today": date(2026, 1, 1)},
        {"kind": "month", "period": "current", "through": today},
        {"kind": "week", "start": date(2026, 12, 21)},
        {"kind": "week", "period": "current"},
        {"kind": "year", "start": date(2026, 7, 1)},
        {"kind": "half_year", "start": cutoff, "period": "current"},
        {"kind": "week"},
    ]:
        with pytest.raises(ValueError):
            report_request(**({"today": today} | args))
