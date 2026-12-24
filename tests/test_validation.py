from decimal import Decimal

import pytest

from src.validation.archive import Run, compare, request


def test_freeze(tmp_path):
    run = Run.open("test", True, tmp_path)
    run.put("a", {"sale": Decimal("1.37")})
    run.seal()
    other = Run.open("test", root=tmp_path)
    assert other.read("a") == {"sale": "1.37"}
    assert other.result("analytics", [1]) == run.result("analytics", [1])
    with pytest.raises(ValueError):
        other.put("b", {})
    with pytest.raises(ValueError):
        other.result("analytics", [2])
    (other.folder / "a.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        other.read("a")
    with pytest.raises(ValueError):
        Run.open("../test", root=tmp_path)


def test_control_status():
    assert request("w51").week_start.day == 14
    assert request("dec").through.day == 23
    assert compare("x", 0, 0)["status"] == "match"
    assert compare("x", 0, 1)["percent"] is None
    assert compare("x", None, 0)["status"] == "missing"
    assert compare("x", 1, 2, applies=False)["status"] == "na"
