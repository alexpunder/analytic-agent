import pytest

from src.validation.archive import Run
from src.validation.coverage import DAY, START, coverage, weekly


def test_missing_week_and_overlap(tmp_path):
    a = START
    b = a + DAY
    parts = {
        str(a): [str(a), {"realized_units": 0}],
        str(b): [str(a + 6 * DAY), {"realized_units": -1}],
    }
    assert weekly(parts, "realized_units") == {a: [0, -1]}
    parts[str(b + DAY)] = parts[str(b)]
    assert weekly(parts, "realized_units") == {}
    r = Run.open("sales", True, tmp_path)
    r.put(
        "onec-1",
        {
            "start": a,
            "end": b,
            "sales": [
                {
                    "kind": "Запас",
                    "units": "1",
                    "channel": "retail",
                    "daily_units": {str(a): 1},
                }
            ],
        },
    )
    assert not coverage(r)["retail"][str(a)]


def test_cross_profile(tmp_path):
    r = Run.open("a", True, tmp_path)
    b = Run.open("b", True, tmp_path)
    b.meta["scope"] = "different"
    with pytest.raises(ValueError):
        r.include(b)
