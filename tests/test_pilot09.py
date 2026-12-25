import hashlib
from pathlib import Path

import pytest

from scripts.pilot09.cases import ARCHIVE, batch, goals
from scripts.pilot09.fixtures import CHANNELS, MON, archive, profile, seed
from scripts.pilot_cases import cases
from src.reports.assortment import latest
from src.reports.business_snapshot import BusinessData
from src.reports.owners.comparison import _points


def test_pilot_partitions():
    assert (
        hashlib.sha256(
            Path("scripts/pilot_cases.py").read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        == "c415ddc9f9eba7287d35c710aaea18428301e68f0038984af830e4e5e2397c37"
    )
    all_cases = [*batch(False), *batch(True)]
    assert len({c.id for c in all_cases}) == 170
    assert len(ARCHIVE) == 12
    assert sum(c.closed for c in all_cases) == 70
    for c in all_cases:
        assert len(c.turns) == len(goals(c))


@pytest.mark.anyio
@pytest.mark.parametrize("index", range(5))
async def test_matching_reports_profiles(index):
    card = list(cases())[30 * index]
    with profile(card) as (runtime, catalog):
        await seed(runtime, catalog)
        store = archive(runtime.settings)
        versions = await store.recent_ready(all_versions=True)
        for ref in versions:
            report = await store.get(ref.id)
            cat = await latest(store, ref.id)
            assert _points(report, "current")[CHANNELS[card.channel]][1].value == sum(
                r.revenue for r in cat.rows
            )
            if ref.period.start == MON:
                saved = await latest(store, ref.id, "business", "v1/four", BusinessData)
                assert saved.snapshot.synthetic and len(saved.histories()) == 6
        assert len(versions) == 4


def test_evaluate_exact_period_units_and_proof():
    from scripts.pilot09.run import classify
    from scripts.pilot09.score import grade

    row = {
        "text": "Выручка WB 1 000 ₽",
        "tools": ["measure_performance"],
        "period": "2026-11-01",
        "failed": False,
        "verified": True,
        "grounded": True,
        "complete": True,
        "attachment": False,
        "questions": False,
        "report": "id",
    }
    case = list(cases())[1]
    assert all(grade(case, "month", row).values())
    for change in (
        {"period": "2026-10-01"},
        {"text": "WB 1 000 шт."},
        {"text": "WB 11 000 ₽"},
        {"tools": []},
        {"grounded": False},
        {"verified": False},
    ):
        other = row | change
        other["checks"] = grade(case, "month", other)
        assert classify(other) != "passed"


def test_no_series_reuse(tmp_path, monkeypatch):
    from scripts.pilot09 import meter

    monkeypatch.setattr(meter, "BASE", tmp_path)
    with meter.session("test") as (_, read):
        assert read()["http"] == 0
    with pytest.raises(FileExistsError), meter.session("test"):
        pass
