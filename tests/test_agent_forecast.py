from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from src.reports.forecast_review import compare, explain
from src.tools.calendar import PeriodIssue


def test_closed_weeks_only():
    d = date(2026, 1, 5)
    w = timedelta(days=7)
    f = SimpleNamespace(
        label="SKU",
        cutoff=d,
        captured=datetime.now(UTC),
        history={d - w: D(12)},
        horizon=2,
        predictions={d: D(10), d + w: D(14)},
        scores=(),
        method="last_week",
        issues=[],
    )
    assert "непрерывно перед прогнозом 1" in explain(f)[0]
    with pytest.raises(PeriodIssue):
        compare(f, {d: 10}, d)
    text = compare(f, {d: D(8), d + w: D(400)}, d + w)[0]
    assert "25" in text and "1 из 2" in text
    assert "не определена" in compare(f, {d: 0}, d + w)[0]
    f.history[d] = D(999)
    with pytest.raises(PeriodIssue):
        compare(f, {d: 8}, d + w)


def test_chart_of_closed_weeks_preserves_gaps():
    from datetime import date
    from types import SimpleNamespace

    from src.chat.charts import forecast_chart

    day = date(2026, 1, 5)
    plan = SimpleNamespace(
        label="Товар",
        history={},
        cutoff=day,
        horizon=2,
        predictions={day: 10, date(2026, 1, 12): 11},
    )
    graph = forecast_chart(plan, {day: 0, date(2026, 1, 19): 98})
    actual = graph.series["Закрытый факт"]
    assert actual["2026-01-05"] == "0"
    assert actual["2026-01-12"] is None
    assert "2026-01-19" not in actual
    assert graph.series["Прогноз"]["2026-01-05"] == "10"
