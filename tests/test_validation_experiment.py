from collections import defaultdict
from decimal import Decimal as D

from src.analytics.forecast_candidates import alternatives
from src.validation.backtest import Errors, methods
from src.validation.experiment import aggregate, decision, nominate
from src.validation.series import HOLDOUT, WEEK, Series


def test_freeze_is_invariant_to_future():
    points = {HOLDOUT + i * WEEK: D((i + 2) % 7) for i in range(-30, 7)}
    item = Series("wb", "channel", "*", points)
    before = aggregate([item], None, 1)[0]
    points[HOLDOUT] = D(999999)
    after = aggregate([item], None, 1)[0]
    assert before == after and nominate(before) == nominate(after)


def test_croston_and_short_fallback():
    series = {HOLDOUT - i * WEEK: D(2 if i % 3 == 0 else 0) for i in range(1, 21)}

    def predict():
        return alternatives(series, HOLDOUT, 4, methods(series, HOLDOUT, 4))

    assert predict()["sba"] == (D(".63"),) * 4
    series[HOLDOUT - WEEK] = D(-1)
    assert "sba" not in predict()


def test_improvement_requires_disjoint_windows():
    group = "wb/channel/4"
    scores = defaultdict(Errors)
    dates = {}
    for offset in (0, 1, 4):
        for name in ("last_week", "mean_4", "current", "challenger"):
            loss = D(1 if name == "challenger" else 3)
            scores[group, "gate/" + name].add([loss + D(1)], [D(1)])
            dates[group, HOLDOUT + offset * WEEK, name] = loss
        assert decision(group, scores, dates)["accepted"] == (offset == 4)
    for result in scores.values():
        result.actual = D(0)
    assert not decision(group, scores, dates)["accepted"]
