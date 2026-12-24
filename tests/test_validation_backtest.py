from decimal import Decimal as D

import pytest

from src.validation.backtest import Errors, leakage, methods, windows
from src.validation.series import HOLDOUT, WEEK


def test_backtest_gap_is_not_zero():
    points = {HOLDOUT + i * WEEK: D(i % 10) for i in range(-120, 52)}
    assert len(list(windows(points, 26, test=True))) == 27
    d, h, y = next(windows(points, 4, test=True))
    assert d == HOLDOUT and len(h) == 104 and len(y) == 4 and max(h) < d
    assert all(a + 4 * WEEK <= HOLDOUT for a, _, _ in windows(points, 4, test=False))
    assert len(methods(h, d, 4)) == 6
    assert leakage(points, d, 4)
    with pytest.raises(ValueError):
        methods(points, d, 4)
    del points[d + WEEK]
    assert next(windows(points, 4, test=True))[0] > d + WEEK


def test_signed_error_and_zero():
    stats = Errors()
    stats.add([D(2), D(1)], [D(0), D(0)])
    assert stats.metrics()["wape"] is None
    stats.add([D(0), D(5)], [D(-1), D(9)])
    v = stats.metrics()
    assert v["wape"] == 80 and v["mae"] == 2 and v["bias"] == 0 and v["volume_mae"] == 3
