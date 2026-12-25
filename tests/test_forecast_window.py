from datetime import date
from decimal import Decimal as D

import pytest

from src.analytics.forecast_candidates import intermittent_candidates
from src.analytics.sales_projection import WEEK, window_forecast
from src.analytics.season import ForecastWindow
from src.chat.intents import understand


def test_season_cutoff_and_preparation():
    request = understand(
        "Дай прогноз продаж WB на октябрь–январь по данным за июнь 2026 года"
    )
    assert request.season and request.period.end == date(2026, 6, 30)
    cutoff = date(2026, 6, 29)
    season = ForecastWindow.season(cutoff)
    assert (season.start, season.end) == (date(2026, 9, 28), date(2027, 1, 31))
    history = {cutoff - i * WEEK: D(i % 7) for i in range(1, 105)}
    result = season.project(history)
    assert result == season.project(
        {**history, cutoff: D(500), season.start: D(100000)}
    )
    _, target, scores, prep = result
    assert len(prep) == 13 and len(target) == 18 and scores
    assert max(prep) + WEEK == min(target)
    assert sum(s.weekday() for s in target) == 0
    assert all(s.count == s.folds * 18 for s in scores)


def test_season_boundaries_and_decay():
    d = date(2026, 1, 5)
    with pytest.raises(ValueError):
        window_forecast({}, d, d + WEEK, 52)
    with pytest.raises(ValueError):
        ForecastWindow.season(d)
    seq = {d - i * WEEK: D(8 if i == 12 else 0) for i in range(1, 13)}
    candidates = intermittent_candidates(seq, d, 4)
    assert 0 < candidates["tsb"][0] < 8
    assert not intermittent_candidates({**seq, d - WEEK: D(-1)}, d, 4)
