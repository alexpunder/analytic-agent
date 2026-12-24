import pytest

from src.validation.archive import Run, checksum, compare
from src.validation.pipeline import execute
from src.validation.protocol import counts, protocol


def test_protocol_preserves_missing_and_protects_results(tmp_path):
    run = Run.open("replay", True, tmp_path)
    run.put("test", {"x": 0})
    run.seal()
    selection = run.folder / "selection.json"
    selection.write_bytes(b"{}")
    run.result("coverage", {"wb": {"date": True}})
    run.result("analytics", {"periods": {}, "markets": {}, "invoices": {}})
    run.result(
        "forecast",
        {
            "scores": {},
            "nominated": {},
            "verdict": {},
            "series": {},
            "saved": {},
            "selection": checksum(selection.read_bytes()),
        },
    )
    run.result("production", {"status": "missing"})
    execute(run, "protocol")
    execute(run, "protocol")
    data, _ = run.verified("protocol")
    assert len(data["missing_periods"]) == 10 and not data["business_verified"]
    assert data["production"]["tested"] == 0 and data["weeks"] == {"wb": 1}
    assert (run.folder / "protocol.md").is_file()
    assert counts(
        [compare("cost", None, None), compare("rate", None, None, applies=False)]
    ) == {"missing": 1, "na": 1}
    selection.write_bytes(b"[]")
    with pytest.raises(ValueError):
        protocol(run)
    path = run.folder / "analytics.result.json"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        run.verified("analytics")


def test_assemble_only_compatible_unambiguous_versions(tmp_path):
    a, b, c = (Run.open(n, True, tmp_path) for n in "abc")
    a.meta["scope"] = b.meta["scope"] = "source"
    c.meta["scope"] = "other"
    for r in (a, b, c):
        r.put("w51", {"version": r.folder.name})
    with pytest.raises(ValueError):
        a.include(b)
    b.put("h2", {})
    a.import_reports(b, {"h2"})
    assert a.meta["source_runs"] == {"h2": "b"} and a.read("w51") == {"version": "a"}
    with pytest.raises(ValueError):
        a.include(c)
    with pytest.raises(ValueError):
        a.put("../out", [])
    a.seal()
    with pytest.raises(ValueError):
        a.issue("later", "changed")
    a.meta["files"].pop("w51")
    with pytest.raises(ValueError):
        a.seal()
