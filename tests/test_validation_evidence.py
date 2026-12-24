import sqlite3
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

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


@pytest.mark.anyio
async def test_chat_explains_persisted_forecast_for_matching_version(
    tmp_path, monkeypatch
):
    from src.reports import historical_evidence, product_forecast
    from src.reports.forecast_review import explain
    from src.reports.owners.hybrid import hybrid_archive
    from src.tools.analysis import tasks

    cutoff = date(2026, 12, 21)
    store = hybrid_archive(tmp_path / "report.db", "test")
    context = SimpleNamespace(
        owner_id="test",
        periods=SimpleNamespace(current=SimpleNamespace(end=cutoff - WEEK // 7)),
    )
    report = SimpleNamespace(id="report", context=context)
    item = SimpleNamespace(key="code", group="group", channel="wb", coverage=None)
    catalog = SimpleNamespace(
        id="catalog", report_id="report", rows=[item], incomplete=[]
    )

    async def history(*args):
        return {cutoff - i * WEEK: Decimal(i % 9) for i in range(1, 105)}, []

    def score(owner, channel, key, at, h):
        assert (owner, channel, key, at, h) == (
            report,
            "wb",
            product_forecast.selection(item, "channel", 8),
            cutoff,
            8,
        )
        return HistoricalScore(
            method="median",
            folds=3,
            count=24,
            start=date(2025, 12, 22),
            through=date(2026, 12, 20),
            run_digest="0" * 64,
            mae=1,
            wape=20,
            bias=0,
        )

    monkeypatch.setattr(product_forecast, "market_history", history)
    monkeypatch.setattr(historical_evidence, "lookup", score)
    made = await product_forecast.create_projection(
        store, report, catalog, item, "channel", 8
    )
    archived = await product_forecast.get_projection(store, catalog, item, "channel", 8)
    assert made == archived and archived.method == "median"
    intent = SimpleNamespace(
        prompt="Насколько точный прогноз?", article=None, actions=[], metrics=[]
    )
    assert tasks(intent) == ["review_forecast"]
    answer = " ".join(explain(archived))
    assert (
        "WAPE 20.00%" in answer
        and "Медиана" in answer
        and "отдельном периоде" in answer
    )
    catalog.incomplete = ["wb"]
    partial = await product_forecast.create_projection(
        store, report, catalog, item, "channel", 8
    )
    assert not partial.validation and partial.issues


def test_published_review_schemas_use_fixed_question():
    from src.tools.analysis import current, register_analysis
    from src.tools.registry import ToolRegistry

    request = SimpleNamespace(
        prompt="Проверь качество прогноза",
        actions=("quality",),
        article=None,
        metrics=(),
    )
    token = current.set(request)
    registry = ToolRegistry()
    try:
        register_analysis(registry, None, None, None, None, None)
    finally:
        current.reset(token)
    published = {tool.name: tool for tool in registry.agent_tools()}
    for key, text in [("review_forecast", "WAPE"), ("check_coverage", "рублях")]:
        assert published[key].function_schema.json_schema["properties"] == {}
        assert text in published[key].description
