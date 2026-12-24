import json
from types import SimpleNamespace

import pytest

from scripts.agent_baseline import Measure, Regression


def test_usage_from_http_including_invisible_attempt(tmp_path):
    totals = [("different", "counted", 2, 3, 4, 0, 15)]
    meter = Measure(SimpleNamespace(series="current", totals=lambda: totals))
    assert not meter.usage()["http"]
    totals.append(("current", "counted", 2, 10, 5, 4, 25))
    output = tmp_path / "cases.jsonl"
    log = Regression(output, meter)
    line = json.dumps({"case": 31, "valid": False, "usage": None, "seconds": 1.5})
    log.write(line)
    assert not output.exists()
    log.write("\n")
    record = json.loads(output.read_text("utf8"))
    assert not record["valid"]
    assert record["meter"] == {
        "http": 2,
        "input": 10,
        "output": 5,
        "cached": 4,
        "charge": 25,
        "uncertain": False,
    }
    assert meter.usage()["charge"] == 0
    with pytest.raises(ValueError):
        log.write(line + "\n")


def test_unknown_stops_paid_run_after_logging(tmp_path):
    row = ("current", "unknown", 1, None, None, None, 1054720)
    meter = Measure(SimpleNamespace(series="current", totals=lambda: [row]))
    path = tmp_path / "cases.jsonl"
    with pytest.raises(RuntimeError):
        Regression(path, meter).write('{"case":32,"valid":false,"seconds":0}\n')
    assert json.loads(path.read_text("utf8"))["meter"]["uncertain"]


@pytest.mark.parametrize("ids", [("L1", "L2"), ("L1", "L1", "L3"), ("L1", "L2", "L3")])
def test_local_report_rejects_missing_or_repeated_cases(tmp_path, ids):
    from scripts.agent_baseline import read_cases

    with (tmp_path / "cases.jsonl").open("w") as log:
        for key in ids:
            print(json.dumps({"case": key, "meter": {"uncertain": False}}), file=log)
    if ids == ("L1", "L2", "L3"):
        assert len(read_cases(tmp_path)) == 3
    else:
        with pytest.raises(ValueError):
            read_cases(tmp_path)
