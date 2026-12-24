"""Использовать проверку только для того же источника, товара, уровня и горизонта."""

import hashlib
import sqlite3
from contextlib import closing
from decimal import localcontext

from src.analytics.forecast_candidates import alternatives
from src.analytics.sales_projection import NAMES, WEEK, HistoricalScore, _predict
from src.core.config import PROJECT_ROOT


def catalog_gaps(report, catalog, channels):
    from src.reports.owners.presentation import CHANNELS

    if catalog.report_id != report.id:
        return []
    lines = []
    for row in report.sections[3].payload.rows:
        if (
            row.channel not in catalog.incomplete
            or channels
            and row.channel not in channels
        ):
            continue
        items = [x for x in catalog.rows if x.channel == row.channel]
        messages = []
        for key, attr, unit in (
            ("revenue", "revenue", "₽"),
            ("realized_units", "units", "шт."),
        ):
            reference = next(
                (x.current.value for x in row.series if x.current.definition_id == key),
                None,
            )
            if (
                items
                and reference is not None
                and all(getattr(x, attr) is not None for x in items)
            ):
                delta = sum(getattr(x, attr) for x in items) - reference
                if delta:
                    messages.append(f"{delta:+.2f} {unit}")
        detail = (
            "Строки минус сводка " + ", ".join(messages)
            if messages
            else "Недостаточно строк для сверки"
        )
        lines.append(
            f"{CHANNELS[row.channel]} · {detail}. Итог канала взят из агрегата РАСК. Причина расхождения не установлена. Нельзя считать точными доли товаров или выпуск по этому каталогу."
        )
    return lines


def plan_evidence(plan, *, path=None):
    path = path or PROJECT_ROOT / "data/validation/evidence.sqlite3"
    if not path.is_file():
        return None
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            row = db.execute(
                "SELECT checked,exceptions FROM plan_checks WHERE id=? AND revision=? AND scope=?",
                (plan.id, plan.source_revision, plan.scope_id),
            ).fetchone()
            if row:
                return f"Независимый пересчёт этой версии. Проверок {int(row[0])}, ограничений или расхождений {int(row[1])}. Сверены нормы, остатки и расчёт пополнения. Фактическое исполнение оценивается отдельно."
    except (sqlite3.Error, ValueError, OSError, TypeError):
        return None
    return None


def fingerprint(report, channel):
    market = channel in {"wb", "ozon", "yandex"}
    needed = {"rask-" + channel} if market else {"retail-odata", "onec-product-lines"}
    if not market and channel != "retail":
        needed.add("onec-" + channel)
    bindings = {
        b.key: (b.provider, b.scope_id)
        for b in report.context.bindings
        if b.key in needed and b.mode == "live"
    }
    if set(bindings) != needed:
        return None
    return hashlib.sha256(repr(sorted(bindings.items())).encode()).hexdigest()


def lookup(report, channel, key, cutoff, horizon, *, path=None):
    source = fingerprint(report, channel)
    path = path or PROJECT_ROOT / "data/validation/evidence.sqlite3"
    if not source or not path.is_file():
        return None
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            row = db.execute(
                "SELECT score FROM verified WHERE source=? AND selection=? AND horizon=?",
                (source, key, horizon),
            ).fetchone()
            if row:
                score = HistoricalScore.model_validate_json(row[0])
                if (
                    score.start <= score.through < cutoff
                    and score.count == score.folds * horizon
                ):
                    return score
    except (sqlite3.Error, ValueError, OSError, TypeError):
        return None
    return None


def apply_verified(history, cutoff, horizon, method, predictions, score):
    if not score or not method or score.through >= cutoff:
        return method, predictions, None
    if score.method == "current":
        return method, predictions, score
    with localcontext() as ctx:
        ctx.prec = 48
        available = {
            m: v for m in NAMES if (v := _predict(history, cutoff, horizon, m))
        }
        guess = alternatives(history, cutoff, horizon, available).get(score.method)
    if not guess:
        return method, predictions, None
    return score.method, {cutoff + i * WEEK: v for i, v in enumerate(guess)}, score
