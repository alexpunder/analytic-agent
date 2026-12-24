"""Явная публикация локального индекса. Записи доступны только для совпадающих привязок."""

import json
import sqlite3
from contextlib import closing
from decimal import localcontext

from src.analytics.forecast_candidates import alternatives
from src.analytics.sales_projection import HORIZONS, NAMES, HistoricalScore, _predict
from src.reports.historical_evidence import fingerprint
from src.reports.owners.models import OwnerReport
from src.validation.archive import BASE, PERIODS, checksum
from src.validation.backtest import Errors, windows
from src.validation.collect import END
from src.validation.experiment import bucket
from src.validation.series import HOLDOUT, build_series


def candidate_score(series, h, method):
    stats = Errors()
    with localcontext() as ctx:
        ctx.prec = 48
        for day, past, y in windows(series.points, h, test=True):
            available = {m: v for m in NAMES if (v := _predict(past, day, h, m))}
            variant = alternatives(past, day, h, available).get(method)
            if variant:
                stats.add(variant, y)
    return stats.metrics()


def activate_plans(run):
    result = json.loads((run.folder / "production.result.json").read_bytes())
    if not run.meta.get("sealed") or result["inputs"] != run.meta["sealed"]:
        raise ValueError("Разные входы планирования")
    inputs = {r["body"]["id"]: r["body"] for r in run.read("plans")}
    with closing(sqlite3.connect(BASE / "evidence.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS plan_checks(id TEXT,revision TEXT,scope TEXT,checked INTEGER,exceptions INTEGER,PRIMARY KEY(id,revision,scope))"
        )
        for record in result["data"]["archived"]:
            plan = inputs[record["plan"]]
            db.execute(
                "INSERT OR REPLACE INTO plan_checks VALUES(?,?,?,?,?)",
                (
                    plan["id"],
                    plan["source_revision"],
                    plan["scope_id"],
                    record["checked"],
                    len(record["exceptions"]),
                ),
            )


def activate(run, anchor):
    if (run.folder / "production.result.json").is_file() and "plans" in run.meta[
        "files"
    ]:
        activate_plans(run)
        if not (run.folder / "forecast.result.json").is_file():
            return
    if run.meta["scope"] != anchor.meta["scope"]:
        raise ValueError("Разные профили")
    reference = next(k for k in PERIODS if k in anchor.meta["files"])
    report = OwnerReport.model_validate(anchor.read(reference)["report"])
    raw = (run.folder / "forecast.result.json").read_bytes()
    result = json.loads(raw)
    if not run.meta.get("sealed") or result["inputs"] != run.meta["sealed"]:
        raise ValueError("Другая выборка")
    digest = checksum(raw)
    data = result["data"]
    if data["selection"] != checksum((run.folder / "selection.json").read_bytes()):
        raise ValueError("Версия методов изменилась")
    rows = []
    for s in build_series(run):
        source = fingerprint(report, s.channel)
        if not source:
            continue
        for horizon in HORIZONS:
            group = bucket(s, horizon)
            stats = data["series"][s.uid]["metrics"].get(str(horizon))
            if not stats:
                continue
            method = "current"
            if not s.retrospective_only and data["verdict"].get(group, {}).get(
                "accepted"
            ):
                method = data["nominated"][group]
                stats = candidate_score(s, horizon, method)
                if not stats["windows"]:
                    continue
            from decimal import Decimal

            from src.reports.owners.calculations import rounded

            record = HistoricalScore(
                method=method,
                start=HOLDOUT,
                through=END,
                run_digest=digest,
                mae=rounded(Decimal(stats["mae"]), 8),
                wape=rounded(Decimal(stats["wape"]), 8)
                if stats["wape"] is not None
                else None,
                bias=rounded(Decimal(stats["bias"]), 8),
                folds=stats["windows"],
                count=stats["n"],
            )
            key = checksum(f"{s.channel}/{s.level}/{s.key}/{horizon}".encode())
            rows.append((source, key, horizon, record.model_dump_json()))
    if not rows:
        raise ValueError("Нет проверенных объектов")
    with closing(sqlite3.connect(BASE / "evidence.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS verified(source TEXT,selection TEXT,horizon INTEGER,score TEXT,PRIMARY KEY(source,selection,horizon))"
        )
        db.executemany(
            "DELETE FROM verified WHERE source=?", [(s,) for s in {x[0] for x in rows}]
        )
        db.executemany("INSERT INTO verified VALUES(?,?,?,?)", rows)
    print("Проверенных сочетаний", len(rows))
