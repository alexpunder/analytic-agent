"""Временные ряды для карточек и каналов с привязкой к исходному отчёту."""

import hashlib
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from src.analytics.sales_projection import WEEK, Projection, select_forecast
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.marketplaces.rask_live import (
    MARKET_IDS,
    LiveRask,
    RaskError,
    combine,
    slices,
)
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_products import WeeklyProducts, read_weekly_products
from src.integrations.onec.odata_shipments import load_shipment_profile
from src.reports.assortment import latest, save_version, seller_scope
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.calendar_data import archive_cache_key, cached
from src.reports.owners.models import DateSpan
from src.reports.owners.presentation import CHANNELS
from src.reports.product_links import scope


def selection(row, level, horizon):
    key = {"product": row.key, "group": row.group, "channel": "*"}[level]
    if not key:
        raise ValueError("Нет ключа выбранного товара или группы")
    return hashlib.sha256(f"{row.channel}/{level}/{key}/{horizon}".encode()).hexdigest()


def next_week(report):
    end = report.context.periods.current.end + timedelta(days=1)
    return end - timedelta(days=end.weekday())


async def market_history(report, row, level, start, cutoff):
    settings = MarketplaceSettings()
    seller = seller_scope(report).get(row.channel)
    if not seller or settings.rask_mode != "live":
        raise RaskError("Нет рабочего кабинета для истории")
    if level == "product" and not row.article:
        raise RaskError("Нет артикула для фильтра РАСК")
    async with LiveRask(settings.rask_api_key) as api:
        if (await api.sellers()).get(row.channel) != seller:
            raise RaskError("Кабинет РАСК изменился")
        parts = await api.weekly(
            row.channel,
            seller,
            start,
            cutoff - timedelta(days=1),
            article=row.article if level == "product" else None,
            category=row.group if level == "group" else None,
        )
    history = {}
    for i in range((cutoff - start) // WEEK):
        day = start + WEEK * i
        v = combine(parts, day, day + timedelta(days=6))
        if v is not None:
            history[day] = Decimal(v.realized_units)
    return history, []


async def onec_history(store, report, row, level, start, cutoff, progress, refresh):
    settings = ODataSettings()
    if scope(report) != odata_report_scope_key(settings):
        raise ODataIssue("history_profile_scope")
    profile = load_shipment_profile(settings.shipments_profile_path, scope(report))
    if not profile:
        raise ODataIssue("no_shipment_profile")
    totals = defaultdict(Decimal)
    activity = set()
    failed = set()
    issues = []

    def monday(day):
        return day - timedelta(days=day.weekday())

    for a, b in slices(start, cutoff - timedelta(days=1)):
        period = DateSpan(start=a, end=b)
        if progress:
            progress(f"История 1С · {a:%m.%Y}")

        async def collect(chunk=period):
            return await read_weekly_products(settings, chunk, profile)

        try:
            if not settings.permits_report(a, b):
                raise ODataIssue("outside_scope")
            part = await cached(
                store.path,
                report.context.owner_id
                + profile.model_dump_json()
                + archive_cache_key(settings, period),
                period,
                WeeklyProducts,
                collect,
                refresh=refresh,
            )
        except (ODataIssue, TimeoutError) as e:
            failed.update(
                monday(a + timedelta(days=i)) for i in range((b - a).days + 1)
            )
            issues.append(f"{a:%m.%Y} · {getattr(e, 'code', 'timeout')}")
            continue
        for sale in part.sales:
            if (
                sale.channel != row.channel
                or sale.units is None
                or sale.kind != "Запас"
            ):
                continue
            activity.update(monday(d) for d in sale.daily_units)
            if (level == "product" and str(sale.item) != row.key) or (
                level == "group" and sale.group != row.group
            ):
                continue
            for day, units in sale.daily_units.items():
                totals[monday(day)] += units
    known = totals.keys() - failed
    if not known:
        return {}, issues
    first = min(known)
    return {d: totals[d] for d in sorted(activity - failed) if d >= first}, issues


async def create_projection(
    store,
    report,
    catalog,
    row,
    level,
    horizon,
    *,
    progress=None,
    refresh=False,
    season=False,
):
    if (
        catalog.report_id != report.id
        or row not in catalog.rows
        or report.context.owner_id != store_owner(store)
    ):
        raise ValueError("Товар вне выбранного снимка")
    cutoff = next_week(report)
    start = cutoff - 104 * WEEK
    if row.channel in MARKET_IDS:
        history, issues = await market_history(report, row, level, start, cutoff)
    else:
        history, issues = await onec_history(
            store, report, row, level, start, cutoff, progress, refresh
        )
    return await save_projection(
        store, report, catalog, row, level, horizon, history, issues, season=season
    )


async def save_projection(
    store, report, catalog, row, level, horizon, history, issues, *, season=False
):
    """Выбрать метод на закреплённой истории и записать новую версию прогноза."""
    cutoff = next_week(report)
    preparation = {}
    origin = cutoff
    if season:
        from src.analytics.season import ForecastWindow

        window = ForecastWindow.season(cutoff)
        method, predictions, scores, preparation = window.project(history)
        cutoff, horizon = window.start, window.horizon
        issues.append(
            f"Сезон с октября по январь приближён полными неделями {cutoff:%d.%m.%Y}–{window.end:%d.%m.%Y}. История до {origin - timedelta(days=1):%d.%m.%Y} включительно."
        )
    else:
        method, predictions, scores = select_forecast(history, cutoff, horizon)
    from src.reports.historical_evidence import apply_verified, lookup

    verified = None
    if not season and method and not issues and row.channel not in catalog.incomplete:
        evidence = lookup(
            report, row.channel, selection(row, level, horizon), cutoff, horizon
        )
        method, predictions, verified = apply_verified(
            history, cutoff, horizon, method, predictions, evidence
        )
    if row.channel in catalog.incomplete:
        issues.append(row.coverage or "Товарная детализация расходится со сводкой.")
    if len(history) < 104:
        issues.append(f"Нет подтверждения {104 - len(history)} недель из 104.")
    if len(scores) and scores[0].folds < 2:
        issues.append("Доступно только одно контрольное окно.")
    label = CHANNELS[row.channel]
    if level != "channel":
        label += " · " + (row.label if level == "product" else row.group)
    value = Projection(
        id=str(uuid4()),
        report_id=report.id,
        catalog_id=catalog.id,
        key=selection(row, level, horizon),
        label=label,
        level=level,
        channel=row.channel,
        captured=datetime.now(UTC),
        cutoff=cutoff,
        history=history,
        horizon=horizon,
        method=method,
        predictions=predictions,
        scores=scores,
        validation=verified,
        history_cutoff=origin if season else None,
        preparation=preparation,
        issues=tuple(issues),
    )
    await save_version(
        store, report.id, "forecast", catalog.id + "/" + value.key, value
    )
    return value


def store_owner(store):
    import json

    return json.loads(store.scope)[0]


async def get_projection(store, catalog, row, level, horizon):
    return await latest(
        store,
        catalog.report_id,
        "forecast",
        catalog.id + "/" + selection(row, level, horizon),
        Projection,
    )
