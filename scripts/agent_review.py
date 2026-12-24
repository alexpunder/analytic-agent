"""Локальная сверка первичных протоколов по сохранённым версиям и точкам графиков."""

import json
from datetime import date
from decimal import Decimal

from scripts.agent_baseline import read_cases
from scripts.agent_field import settings
from scripts.agent_field_cases import cases
from scripts.agent_field_score import contains, grade, normalize
from src.agent.runtime import create_runtime
from src.analytics.sales_projection import select_forecast
from src.chat.actions import archive
from src.chat.messages import Message
from src.reports.assortment import latest
from src.reports.historical_evidence import apply_verified, lookup
from src.reports.owners.summary import ForecastRef
from src.tools.products import archived_projection


def chart_matches(plots, projection):
    """Проверить все точки прогноза и отсутствие факта на будущих неделях."""
    for plot in plots:
        name = plot.get("forecast_label")
        if not name or name not in plot["series"]:
            continue
        data = plot["series"]
        series = {
            date.fromisoformat(d): Decimal(v)
            for d, v in data[name].items()
            if v is not None
        }
        if series != projection.predictions or "Факт" not in data:
            continue
        if data[name].keys() != data["Факт"].keys():
            continue
        if all(
            (Decimal(v) if v is not None else None)
            == projection.history.get(date.fromisoformat(d))
            for d, v in data["Факт"].items()
        ):
            return True
    return False


async def replay(store, msg):
    """Повторить выбор на том же ряду. Новая загрузка данных не требуется."""
    if not msg.get("forecast_ref"):
        return False, False
    p = await archived_projection(
        store, msg["owner_report_id"], ForecastRef.model_validate(msg["forecast_ref"])
    )
    if not p:
        return False, False
    method, pred, _ = select_forecast(p.history, p.cutoff, p.horizon)
    if p.validation:
        r = await store.get(p.report_id)
        evidence = lookup(r, p.channel, p.key, p.cutoff, p.horizon)
        method, pred, validation = apply_verified(
            p.history, p.cutoff, p.horizon, method, pred, evidence
        )
        if validation != p.validation:
            return False, chart_matches(msg.get("plots", ()), p)
    return method == p.method and pred == p.predictions, chart_matches(
        msg.get("plots", ()), p
    )


async def backtest(store, versions, previous, answer):
    """Сверить факт и ошибки ноябрьского прогноза по трём независимым каталогам."""
    if not previous.get("forecast_ref"):
        return False
    p = await archived_projection(
        store,
        previous["owner_report_id"],
        ForecastRef.model_validate(previous["forecast_ref"]),
    )
    if not p or p.channel != "wb" or p.horizon != 4 or p.level != "channel":
        return False
    text = normalize(answer["content"])
    errors = []
    total = Decimal(0)
    for k in ("w49", "w50", "w51"):
        version = versions[k]
        report = await store.get(version["report"])
        cat = await latest(store, report.id, version=version["catalog"])
        if not cat or "wb" in cat.incomplete:
            return False
        day = report.context.periods.current.start
        units = [x.units for x in cat.rows if x.channel == "wb" and x.units is not None]
        if day not in p.predictions or not units:
            return False
        actual = sum(units, Decimal(0))
        line = next(
            (x for x in text.splitlines() if f"{day:%d.%m.%Y}" in x and "прогноз" in x),
            "",
        )
        if not contains(line, actual) or not contains(line, p.predictions[day]):
            return False
        errors.append(p.predictions[day] - actual)
        total += abs(actual)
    absolute = sum(map(abs, errors))
    return bool(
        total
        and all(
            contains(text, n)
            for n in (absolute / 3, 100 * absolute / total, sum(errors) / 3)
        )
    )


async def review(folder):
    """Сверить сохранённые доказательства. Тексты и значения источников не печатать."""
    rows = read_cases(folder)
    if rows[0]["case"] not in ("card-week", "A01"):
        raise ValueError("Для сверки нужна серия field или answers")
    metadata = json.loads((folder / "versions.json").read_bytes())
    versions = metadata["versions"]
    if not all((folder / n).exists() for n in ("memory.db", "owners.db")):
        raise ValueError("Нет профиля")
    app = settings(folder)
    store = archive(app)
    memory = create_runtime(app).memory
    refs = 0
    forecast = 0
    issues = []
    revised = []
    previous = {}
    if rows[0]["case"] == "card-week":
        cat = await latest(
            store, versions["w51"]["report"], version=versions["w51"]["catalog"]
        )
        items = {x.uid: x for x in cat.rows}
        protocol = {
            c.key: c for c in cases(items[versions["wb"]], items[versions["retail"]])
        }
    for row in rows:
        key = row["case"]
        dialog = await memory.load_conversation(row["dialog"])
        if not dialog or dialog.messages[-1].get("id") != row["message"]:
            issues.append((key, "message"))
            continue
        msg = dialog.messages[-1]
        facts = msg.get("evidence", ())
        # trace() также добавляет общее предупреждение о полноте без ID факта.
        refs += sum("fact" in entry for entry in facts)
        expected = versions[row["period"]]["report"]
        if any(
            f.get("report") != expected
            or f.get("revision") != 1
            or not f.get("label")
            or ("fact" in f and (not f["fact"] or not f.get("refs")))
            for f in facts
        ):
            issues.append((key, "reference"))
        if key in {"F10", "F13", "B05"}:
            report = await store.get(expected)
            catalog = await latest(
                store, expected, version=versions[row["period"]]["catalog"]
            )
            checks = await grade(
                protocol[key],
                Message.model_validate(msg),
                row,
                store,
                report,
                catalog,
                metadata["forecast"],
                folder,
            )
            if all(checks.values()) != row["valid"]:
                revised.append((key, all(checks.values())))
        if key == "F10":
            previous = msg
        if key == "F11" and not await backtest(store, versions, previous, msg):
            issues.append((key, "actuals"))
        if key.startswith("F") and int(key[1:]) <= 10:
            correct, matched = await replay(store, msg)
            forecast += 1
            if not correct:
                issues.append((key, "replay"))
            if not matched:
                issues.append((key, "plot"))
    print(
        "evidence",
        refs,
        "forecasts",
        forecast,
        "review",
        issues,
        "changed_checks",
        revised,
    )
    return issues
