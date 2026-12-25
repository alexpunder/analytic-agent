"""Общий срез для расчёта ассортимента. Границы запросов не разделяют ресурсы."""

import hashlib
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import batched
from uuid import uuid4

from src.analytics.demand_history import WEEK
from src.analytics.production_plan import PlanningInputs
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.marketplaces.rask_live import (
    MARKET_IDS,
    LiveRask,
    combine,
    slices,
)
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_planning import capture_planning_inputs
from src.integrations.onec.odata_products import WeeklyProducts, read_weekly_products
from src.integrations.onec.odata_shipments import load_shipment_profile
from src.reports.assortment import latest, market_products, save_version, seller_scope
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.base import Contract, Exact
from src.reports.owners.calendar_data import archive_cache_key, cached
from src.reports.owners.models import DateSpan
from src.reports.product_links import scope

DAY = timedelta(days=1)


class WeekUnits(Contract):
    by_key: dict[str, Exact]


def reconciled_week(rows, total):
    """Не распределять разницу между агрегатом и неполными товарными строками."""
    if (
        total is None
        or total.realized_units is None
        or total.revenue is None
        or any(r.units is None for r in rows)
        or len({r.key for r in rows}) != len(rows)
        or sum(r.units for r in rows) != total.realized_units
        or sum(r.revenue for r in rows) != total.revenue
    ):
        raise ValueError("Товарная неделя РАСК не сходится со сводкой")
    return WeekUnits(
        by_key={
            r.key: r.units
            for r in rows
            if r.article.strip() and not r.key.startswith("unassigned/")
        }
    )


async def portfolio_history(
    store, report, rows, start, cutoff, *, refresh=False, progress=None
):
    """Получить недельные ряды для всего отбора. Пропуски РАСК остаются пропусками."""
    from src.reports.product_forecast import next_week, store_owner

    if (
        start.weekday()
        or cutoff.weekday()
        or not start < cutoff <= next_week(report)
        or cutoff - start > 104 * WEEK
        or store_owner(store) != report.context.owner_id
    ):
        raise ValueError("Недопустимый срез истории")
    selected = {(r.channel, r.key) for r in rows}
    if not selected or len(selected) != len(rows):
        raise ValueError("Нужны уникальные пары канала и SKU")
    data = {pair: defaultdict(Decimal) for pair in selected}
    issues = []
    channels = {c for c, _ in selected}
    direct = channels - MARKET_IDS.keys()
    if direct:
        settings = ODataSettings()
        source = scope(report)
        profile = load_shipment_profile(settings.shipments_profile_path, source)
        if not profile or source != odata_report_scope_key(settings):
            raise ValueError("Сменился профиль 1С")
        active = defaultdict(set)
        for a, b in slices(start, cutoff - DAY):
            if progress:
                progress(f"История каналов 1С · {a:%m.%Y}")
            if not settings.permits_report(a, b):
                raise ValueError("Период вне профиля 1С")
            period = DateSpan(start=a, end=b)

            async def collect(span=period):
                return await read_weekly_products(settings, span, profile)

            block = await cached(
                store.path,
                store.scope
                + source
                + profile.model_dump_json()
                + archive_cache_key(settings, period),
                period,
                WeeklyProducts,
                collect,
                refresh=refresh,
            )
            for s in block.sales:
                if s.channel not in direct or s.kind != "Запас" or s.units is None:
                    continue
                pair = (s.channel, str(s.item))
                for d, v in s.daily_units.items():
                    if not a <= d <= b:
                        raise ValueError("День вне интервала истории")
                    monday = d - d.weekday() * DAY
                    active[s.channel].add(monday)
                    if pair in selected:
                        data[pair][monday] += v
        for (c, _), points in data.items():
            if c in direct and points:
                first = min(points)
                for d in active[c]:
                    if d >= first:
                        points.setdefault(d, Decimal(0))
    markets = channels & MARKET_IDS.keys()
    if markets:
        mp = MarketplaceSettings()
        if mp.rask_mode != "live":
            raise ValueError("Для истории площадок нужен рабочий режим РАСК")
        async with LiveRask(mp.rask_api_key) as api:
            sellers = await api.sellers()
            for channel in sorted(markets):
                seller = seller_scope(report).get(channel)
                if not seller or sellers.get(channel) != seller:
                    raise ValueError("Изменился кабинет РАСК")
                totals = await api.weekly(channel, seller, start, cutoff - DAY)
                for n in range((cutoff - start) // WEEK):
                    d = start + n * WEEK
                    if progress:
                        progress(f"История {channel} · {d:%d.%m.%Y}")
                    stop = d + WEEK - DAY
                    total = combine(totals, d, stop)
                    if total is None:
                        issues.append((channel, d))
                        continue

                    async def load(c=channel, s=seller, a=d, b=stop, reference=total):
                        products = market_products(
                            c, await api.products(c, s, a, b), a, b
                        )
                        return reconciled_week(products, reference)

                    key = f"{store.scope}/{channel}/{seller}/{total.revenue}/{total.realized_units}"
                    try:
                        week = await cached(
                            store.path,
                            key,
                            DateSpan(start=d, end=stop),
                            WeekUnits,
                            load,
                            refresh=refresh,
                        )
                    except ValueError:
                        issues.append((channel, d))
                        continue
                    for k, v in week.by_key.items():
                        if (channel, k) in selected:
                            data[channel, k][d] = v
    return {k: dict(sorted(v.items())) for k, v in data.items()}, issues


def combine_resources(parts):
    """Объединить складские снимки, отказавшись от противоречивых версий общего сырья."""
    if not parts:
        raise ValueError("Нет частей плана")
    first = parts[0]
    if len(parts) == 1:
        return first
    groups = {k: {} for k in ("items", "stock", "recipes", "lots")}
    for part in parts:
        if (part.scope_id, part.stock_at, part.target) != (
            first.scope_id,
            first.stock_at,
            first.target,
        ):
            raise ValueError("Разные области или даты остатков")
        for group, values in groups.items():
            for key, v in getattr(part, group).items():
                if values.setdefault(key, v) != v:
                    raise ValueError(
                        "Изменился общий ресурс между чтениями. Обновите план."
                    )
    return PlanningInputs(
        **groups,
        observed_at=max(p.observed_at for p in parts),
        stock_at=first.stock_at,
        scope_id=first.scope_id,
        target=first.target,
        revision=hashlib.sha256(
            "/".join(p.revision for p in parts).encode()
        ).hexdigest(),
        manufactured_skus=tuple(
            sorted({k for p in parts for k in p.manufactured_skus})
        ),
        issues=tuple(
            dict.fromkeys(
                [issue for p in parts for issue in p.issues]
                + ["Общий контроль документов требуется по объединённому составу."]
            )
        ),
        source_audits=tuple(a for p in parts for a in p.source_audits),
    )


class ResourcePart(Contract):
    id: str
    inputs: PlanningInputs


async def capture_portfolio(
    settings,
    forecast,
    profile,
    *,
    rejected=None,
    notify=None,
    store=None,
    report_id=None,
    refresh=False,
):
    """Читать пакетами по 30 корневых изделий, считать единый план после объединения."""
    keys = [s.sku for s in forecast.series]
    if not keys or len(set(keys)) != len(keys):
        raise ValueError("Для каждого SKU нужен один сводный прогноз")
    parts = []
    isolatable = {
        "planning_forecast_units_not_pieces",
        "planning_base_unit_or_variant_unknown",
        "planning_nested_recipe_conflict",
        "planning_nested_recipe_unconfirmed",
        "planning_unit_conversion",
        "planning_recipe_depth",
        "planning_catalog_incomplete",
    }

    async def accept(group):
        piece = forecast.model_copy(update={"series": group})
        cache = store is not None and report_id and rejected is not None
        if cache:
            key = hashlib.sha256(
                (
                    f"v1/{odata_report_scope_key(settings)}/{forecast.target_start}/"
                    + profile.model_dump_json()
                    + "/"
                    + "/".join(r.sku for r in group)
                ).encode()
            ).hexdigest()
            if not refresh:
                item = await latest(
                    store, report_id, "resource-part", key, ResourcePart
                )
                if (
                    item
                    and item.inputs.stock_at == forecast.target_start
                    and timedelta(0)
                    <= datetime.now(UTC) - item.inputs.observed_at
                    <= timedelta(minutes=30)
                    and all(s.sku in item.inputs.stock for s in group)
                ):
                    parts.append(item.inputs)
                    return
        try:
            options = {"portfolio_mode": True} if rejected is not None else {}
            part = await capture_planning_inputs(
                settings, piece, "selected", profile, **options
            )
        except ODataIssue as exc:
            if rejected is None or exc.code not in isolatable:
                raise
            if len(group) == 1:
                rejected[group[0].sku] = exc.code
                return
            middle = len(group) // 2
            await accept(group[:middle])
            await accept(group[middle:])
        else:
            if cache:
                await save_version(
                    store,
                    report_id,
                    "resource-part",
                    key,
                    ResourcePart(id=str(uuid4()), inputs=part),
                )
            parts.append(part)

    for i, group in enumerate(batched(forecast.series, 30)):
        if notify:
            notify(
                f"Сверяю запасы и спецификации · {30 * i + 1}–{30 * i + len(group)} из {len(keys)}"
            )
        await accept(group)
    return combine_resources(parts)
