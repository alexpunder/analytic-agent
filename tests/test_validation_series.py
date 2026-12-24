from src.validation.archive import Run
from src.validation.coverage import DAY, START, WEEK
from src.validation.series import build_series, classify


def test_observation_after_start_only(tmp_path):
    run = Run.open("dates", True, tmp_path)
    run.put(
        "onec-x",
        {
            "start": START,
            "end": START + 4 * WEEK - DAY,
            "sales": [
                {
                    "channel": "retail",
                    "kind": "Запас",
                    "group": "x",
                    "item": "first",
                    "units": 7,
                    "daily_units": {str(START): 7, str(START + 2 * WEEK): 0},
                },
                {
                    "channel": "retail",
                    "kind": "Запас",
                    "group": "x",
                    "item": "later",
                    "units": -2,
                    "daily_units": {str(START + WEEK): -2},
                },
            ],
        },
    )
    rows = {s.key: s.points for s in build_series(run)}
    assert rows["later"] == {START + WEEK: -2, START + 2 * WEEK: 0}
    assert rows["*"] == rows["x"] == {START: 7, START + WEEK: -2, START + 2 * WEEK: 0}


def test_history_classification():
    assert classify([0] * 4) == "short"
    assert classify([0, 2] * 10) == "intermittent"
    assert classify([1] * 104) == "regular"
    assert classify(list(range(1, 53)) * 2) == "seasonal"


def test_final_segment_uses_last_complete_week():
    from src.validation.series import END, Series

    history = {END + DAY - i * WEEK: 1 for i in range(1, 10)}
    assert Series("retail", "channel", "*", history).describe()["type"] == "regular"
