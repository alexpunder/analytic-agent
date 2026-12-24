import sqlite3
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from src.analytics.sales_projection import WEEK, HistoricalScore, select_forecast
from src.reports.historical_evidence import apply_verified, fingerprint, lookup


def test_verified_index_is_not_shared(tmp_path):
    source = SimpleNamespace(
        provider="rask", key="rask-wb", scope_id="scope", mode="live"
    )
    report = SimpleNamespace(context=SimpleNamespace(bindings=[source]))
    cutoff = date(2026, 12, 21)
    score = HistoricalScore(
        method="median",
        folds=2,
        count=8,
        start=date(2025, 12, 22),
        through=date(2026, 12, 20),
        run_digest="0" * 64,
        mae=1,
        wape=102,
        bias=0,
    )
    path = tmp_path / "proof.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE verified(source,selection,horizon,score)")
        db.execute(
            "insert into verified values(?,?,?,?)",
            (fingerprint(report, "wb"), "this", 4, score.model_dump_json()),
        )

    def find(k="this", h=4, d=cutoff):
        return lookup(report, "wb", k, d, h, path=path)

    assert not find("another") and not find(h=8) and not find(d=cutoff - WEEK)
    assert find() == score
    past = {cutoff - i * WEEK: Decimal(i) for i in range(1, 32)}
    method, pred, _ = select_forecast(past, cutoff, 4)
    name, points, proof = apply_verified(past, cutoff, 4, method, pred, find())
    assert name == "median" and len(points) == 4 and "Высокая ошибка" in proof.label()
    source.scope_id = "another"
    assert find() is None


def test_unknown_index_is_not_used(tmp_path):
    path = tmp_path / "bad.db"
    path.write_bytes(b"bad")
    source = SimpleNamespace(
        provider="rask", key="rask-wb", scope_id="scope", mode="live"
    )
    report = SimpleNamespace(context=SimpleNamespace(bindings=[source]))
    assert lookup(report, "wb", "key", date.today(), 1, path=path) is None
