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
