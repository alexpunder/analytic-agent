from copy import deepcopy

import pytest

from scripts.pilot09.report import series, summarize


def test_count_entire_failed_task_and_preserve_cost_of_preparation():
    local = {"http": 0, "input": 0, "output": 0, "cached": 0, "charge": 0, "routes": []}
    warm = {
        "http": 1,
        "input": 10,
        "output": 20,
        "cached": 5,
        "charge": 70,
        "routes": ["agent"],
    }
    start = {
        "meter": local,
        "seconds": 1,
        "steps": None,
        "checks": {"version": True},
        "status": "passed",
    }
    stop = deepcopy(start)
    stop.update(
        meter=warm,
        seconds=2,
        status="partial",
        steps={"completed": 1, "steps": ["first", "second"]},
        complete=False,
    )
    result = summarize(
        [
            {
                "group": "free",
                "warm": [{"meter": warm}],
                "turns": [start, stop],
                "passed": False,
            }
        ]
    )
    assert result["tasks"] == result["multi"] == result["compound_steps"] == "0/1"
    assert result["usage"]["http"] == 2
    assert result["rub"] == "0.014"
    assert result["model_turns"] == 1


def test_duplicate_is_not_an_independent_result(tmp_path, monkeypatch):
    from scripts.pilot09 import report

    monkeypatch.setattr(report, "BASE", tmp_path)
    root = tmp_path / "pilot09-copy"
    root.mkdir()
    (root / "cases.jsonl").write_text('{"case":"same"}\n' * 2, encoding="utf-8")
    with pytest.raises(ValueError, match="Повтор"):
        series("copy")
