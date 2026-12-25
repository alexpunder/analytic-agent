"""Перенос выбранных прогнозов в проект производства. С источниками работает только код."""

import hashlib
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from src.analytics.demand_forecast import DemandForecast, ForecastPoint, ForecastSeries
from src.analytics.demand_history import WEEK, DemandCutoff
from src.core.config import MOSCOW
from src.integrations.onec.odata import ODataSettings
from src.integrations.onec.odata_planning import PlanningProfile
from src.reports.onec_odata import odata_report_scope_key
from src.reports.portfolio import capture_portfolio, portfolio_history
from src.reports.product_forecast import (
    get_projection,
    next_week,
    save_projection,
    selection,
)
from src.reports.product_links import link_for, scope
from src.reports.production_plan import ProductionPlanStore
from src.storage.sqlite import SQLiteDatabase


def merge_demand(entries, now):
    if not entries:
        raise ValueError("Нет подтверждённых прогнозов")
    totals = defaultdict(lambda: defaultdict(Decimal))
    versions = []
    seen = set()
    cutoff = now.date() - timedelta(days=now.weekday())
    horizon = entries[0][2].horizon
    expected = {cutoff + i * WEEK for i in range(horizon)}
    for row, link, pr in entries:
        sku = f"{link.item}:{link.characteristic}"
        if not link.item.int or (sku, row.channel) in seen:
            raise ValueError("Неоднозначное соответствие товара в канале")
        seen.add((sku, row.channel))
        if (
            pr.level != "product"
            or pr.channel != row.channel
            or pr.key != selection(row, "product", horizon)
            or pr.cutoff != cutoff
            or pr.horizon != horizon
            or set(pr.predictions) != expected
            or not pr.method
            or pr.captured > now
            or any(v < 0 for v in pr.predictions.values())
        ):
            raise ValueError(
                "Нужны полные прогнозы товара на текущую неделю и общий горизонт"
            )
        versions.append(pr.id)
        for day, value in pr.predictions.items():
            totals[sku][day] += value
    series = tuple(
        ForecastSeries(
            sku=k,
            method="selected",
            status="complete",
            paired_weeks=0,
            mae_units=None,
            volume_bias_units=None,
            points=tuple(
                ForecastPoint(week_start=d, predicted_units=v, actual_units=None)
                for d, v in sorted(values.items())
            ),
        )
        for k, values in sorted(totals.items())
    )
    digest = hashlib.sha256(
        (
            "/".join(sorted(versions)) + "".join(x.model_dump_json() for x in series)
        ).encode()
    ).hexdigest()
    return DemandForecast(
        forecast_id=digest,
        training_history_id=digest,
        actual_history_id=None,
        mode="observed",
        channel="selected_channels",
        cutoff=DemandCutoff(decision_at=now, availability="snapshot"),
        target_start=cutoff,
        horizon_weeks=horizon,
        series=series,
        source_versions=tuple(versions),
    )


async def create_product_plan(
    settings, store, report, catalog, selected, horizon, *, pinned=None
):
    if not settings.production_planning_enabled or not settings.production_profile_path:
        raise ValueError("Профиль производства отключён")
    odata = ODataSettings()
    profile = PlanningProfile.model_validate_json(
        settings.resolve_path(settings.production_profile_path).read_bytes()
    )
    if (
        catalog.report_id != report.id
        or report.context.owner_id != settings.owner_id
        or scope(report) != odata_report_scope_key(odata)
        or profile.publication_scope != scope(report)
    ):
        raise ValueError("Несовместимые источники 1С")
    rows = {r.uid: r for r in catalog.rows}
    missing = []
    entries = []
    now = datetime.now(MOSCOW)
    if next_week(report) != now.date() - timedelta(days=now.weekday()):
        raise ValueError("Для выпуска нужен отчёт на текущую дату отсечения")
    for row in selected:
        link = await link_for(store, report, row)
        pr = (
            pinned
            if pinned is not None
            else await get_projection(store, catalog, row, "product", horizon)
        )
        if (
            not link
            or (
                pr
                and (
                    pr.catalog_id != catalog.id
                    or pr.report_id != report.id
                    or pr.horizon != horizon
                )
            )
            or rows.get(row.uid) != row
            or row.channel in catalog.incomplete
        ):
            raise ValueError("Нужно проверить сопоставление и покрытие товара")
        if pr is None:
            missing.append((row, link))
        else:
            entries.append((row, link, pr))
    if len(missing) == 1:
        from src.reports.product_forecast import create_projection

        row, link = missing.pop()
        entries.append(
            (
                row,
                link,
                await create_projection(
                    store, report, catalog, row, "product", horizon
                ),
            )
        )
    if missing:
        from src.chat.events import progress

        end = next_week(report)
        history, failures = await portfolio_history(
            store,
            report,
            [r for r, _ in missing],
            end - 104 * WEEK,
            end,
            progress=progress.get(),
        )
        for row, link in missing:
            issues = [
                f"Не сверена неделя {d:%d.%m.%Y}"
                for c, d in failures
                if c == row.channel
            ]
            pr = await save_projection(
                store,
                report,
                catalog,
                row,
                "product",
                horizon,
                history[row.channel, row.key],
                issues,
            )
            entries.append((row, link, pr))
    forecast = merge_demand(entries, datetime.now(MOSCOW))
    inputs = await capture_portfolio(odata, forecast, profile)
    if any(s.sku not in inputs.recipes for s in forecast.series):
        raise ValueError("Нет однозначной спецификации 1С по выбранной номенклатуре")
    plans = ProductionPlanStore(
        SQLiteDatabase(settings.resolve_path(settings.production_plan_db_path)),
        settings.owner_id,
    )
    return await plans.create(forecast, inputs, "selected")
