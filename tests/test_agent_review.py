import sqlite3
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.agent_field_cases import protocol
from scripts.agent_questions import copy_profile, questions
from scripts.agent_review import chart_matches


def test_questions_reuse_completed_dialogs():
    keys = {c.key for c in protocol()}
    extra = list(questions())
    assert len({c.key for c in extra}) == len(extra) == 16
    assert all(c.parent in keys and c.key not in keys for c in extra)


def test_checked_forecast_chart():
    p = SimpleNamespace(
        history={date(2026, 1, 5): Decimal(5)},
        predictions={date(2026, 1, 12): Decimal(4)},
    )
    past = "2026-01-05"
    future = "2026-01-12"
    lines = {"Факт": {past: "5", future: None}, "Прогноз": {past: None, future: "4"}}
    chart = {"forecast_label": "Прогноз", "series": lines}
    assert chart_matches([chart], p)
    assert not chart_matches([], p)
    lines["Факт"][future] = "4"
    assert not chart_matches([chart], p)
    lines["Факт"][future] = None
    lines["Прогноз"][future] = "4.01"
    assert not chart_matches([chart], p)


def test_question_profile_includes_wal_and_preserves_base(tmp_path, monkeypatch):
    from contextlib import closing

    base = tmp_path / "base"
    copy = tmp_path / "copy"
    base.mkdir()
    copy.mkdir()
    (base / "versions.json").write_text("{}")
    monkeypatch.setattr(
        "scripts.agent_questions.read_cases",
        lambda folder: [{"case": "card-week", "dialog": "test"}],
    )
    with closing(sqlite3.connect(base / "owners.db")) as original:
        original.execute("PRAGMA journal_mode=WAL")
        original.execute("CREATE TABLE sample(i)")
        original.execute("INSERT INTO sample VALUES (1)")
        original.commit()
        with closing(sqlite3.connect(base / "memory.db")) as db:
            db.execute("CREATE TABLE memo(i)")
        assert copy_profile(base, copy) == ({}, {"card-week": "test"})
        with closing(sqlite3.connect(copy / "owners.db")) as duplicate:
            assert duplicate.execute("SELECT i FROM sample").fetchone() == (1,)
            duplicate.execute("INSERT INTO sample VALUES (2)")
            duplicate.commit()
        assert original.execute("SELECT COUNT(*) FROM sample").fetchone() == (1,)
        with pytest.raises(ValueError):
            copy_profile(base, copy)


@pytest.mark.anyio
async def test_backtest_against_weekly_catalogs(monkeypatch):
    from scripts import agent_review as audit

    dates = {
        "w49": date(2026, 11, 30),
        "w50": date(2026, 12, 7),
        "w51": date(2026, 12, 14),
    }
    versions = {k: {"report": k, "catalog": "cat-" + k} for k in dates}
    predictions = {d: Decimal(40) for d in dates.values()}
    predictions[date(2026, 12, 21)] = Decimal(55)
    data = {"w49": 30, "w50": 40, "w51": 50}

    async def projection(*args):
        return SimpleNamespace(
            horizon=4, channel="wb", level="channel", predictions=predictions
        )

    async def get(key):
        return SimpleNamespace(
            id=key,
            context=SimpleNamespace(
                periods=SimpleNamespace(current=SimpleNamespace(start=dates[key]))
            ),
        )

    async def latest(store, report_id, version):
        assert version == "cat-" + report_id
        return SimpleNamespace(
            incomplete=[],
            rows=[SimpleNamespace(channel="wb", units=Decimal(data[report_id]))],
        )

    monkeypatch.setattr(audit, "latest", latest)
    monkeypatch.setattr(audit, "archived_projection", projection)
    monkeypatch.setattr(
        audit, "ForecastRef", SimpleNamespace(model_validate=lambda value: value)
    )
    store = SimpleNamespace(get=get)
    previous = {"owner_report_id": "nov", "forecast_ref": {"id": "a"}}
    content = "MAE 6,67 шт., WAPE 16,67 %, смещение 0 шт.\n" + "\n".join(
        f"С {day:%d.%m.%Y} прогноз 40 шт., факт {data[key]} шт."
        for key, day in dates.items()
    )
    assert await audit.backtest(store, versions, previous, {"content": content})
    assert not await audit.backtest(
        store, versions, previous, {"content": content.replace("16,67", "16,66")}
    )
    data["w51"] = 51
    assert not await audit.backtest(store, versions, previous, {"content": content})
