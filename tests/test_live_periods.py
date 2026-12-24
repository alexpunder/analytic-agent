from datetime import date

import pytest

from src.reports.owners.blueprint import build_monthly_periods
from src.reports.owners.calendar_data import chunks
from src.reports.owners.models import MonthlyOwnerReportRequest


@pytest.mark.parametrize(
    ("kind", "start", "through", "prev", "count"),
    [
        ("year", "2024-01-01", "2024-02-29", "2023-02-28", 2),
        ("year", "2025-01-01", "2025-12-31", "2024-12-31", 12),
        ("half_year", "2026-07-01", "2026-11-05", "2026-05-05", 5),
        ("half_year", "2026-01-01", "2026-06-30", "2025-12-31", 6),
        ("month", "2026-02-01", "2026-02-28", "2026-01-31", 1),
    ],
)
def test_comparison(kind, start, through, prev, count):
    request = MonthlyOwnerReportRequest(
        kind=kind, month_start=start, through=through, include_yoy=True
    )
    periods = build_monthly_periods(request, as_of=date(2027, 1, 1))
    assert periods.previous.end.isoformat() == prev
    assert periods.year_ago is not None
    assert (periods.year_ago == periods.previous) == (kind == "year")
    assert len(periods.distinct_periods) == (2 if kind == "year" else 3)
    pieces = chunks(periods.current)
    assert len(pieces) == count
    assert (
        sum((p.end - p.start).days + 1 for p in pieces)
        == (periods.current.end - periods.current.start).days + 1
    )


@pytest.mark.parametrize("kind", ["year", "half_year"])
def test_period_rejects_bad_start(kind):
    with pytest.raises(ValueError):
        MonthlyOwnerReportRequest(
            kind=kind, month_start="2026-03-01", through="2026-05-02"
        )


@pytest.mark.anyio
async def test_open_month_reloads_even_on_same_day_and_closed_period_reuses_cache(
    tmp_path,
):
    from datetime import datetime, timedelta

    from src.integrations.marketplaces.rask_data import RaskValues
    from src.reports.owners.calendar_data import MOSCOW, cached
    from src.reports.owners.models import DateSpan

    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return RaskValues(revenue=calls)

    now = datetime.now(MOSCOW).date()
    current = DateSpan(start=now.replace(day=1), end=now)
    last = current.start - timedelta(days=1)
    previous = DateSpan(start=last.replace(day=1), end=last)

    async def read(span):
        return (
            await cached(tmp_path / "months.db", "owner", span, RaskValues, load)
        ).revenue

    assert await read(current) == 1
    assert await read(current) == 2
    assert await read(previous) == 3
    assert await read(previous) == 3
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "months.db")) as db:
        db.execute(
            "UPDATE owner_month_cache SET captured=?", (f"{last}T13:00:00+00:00",)
        )
        db.commit()
    assert await read(previous) == 4
