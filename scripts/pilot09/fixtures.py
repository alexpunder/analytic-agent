"""Синтетические источники и фиксированная дата. Разметка задач сюда не передаётся."""

from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import httpx

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.analytics.production_plan import Receipt, Stock
from src.chat.actions import archive
from src.integrations.marketplaces.rask_live import LiveRask
from src.reports.assortment import Catalog, Product, save_version
from src.reports.business_snapshot import BusinessData
from src.reports.owners.constants import ChannelId
from src.reports.owners.hybrid import HybridWeekService, working_report_service
from src.reports.owners.hybrid_sections import WeeklyObservation
from src.reports.owners.periods import report_request
from src.reports.product_forecast import next_week, save_projection
from tests.test_portfolio_stress import portfolio

MON = date(2026, 12, 14)
WEEK = timedelta(days=7)
CHANNELS = {
    "WB": "wb",
    "Ozon": "ozon",
    "розница": "retail",
    "интернет-магазин": "online",
    "Яндекс Маркет": "yandex",
}


def quantities(start):
    if start == MON - WEEK:
        return (8, 2, 1)
    if start.year == 2025:
        return (9, 3, 1)
    return (6, 3, 1)


def observed(service, ctx, key, ch):
    sources = []
    rows = []
    for p in ctx.periods.distinct_periods:
        if p is None:
            continue
        origin = service._source(ctx, key, p, snapshot_id="pilot-fixture")
        sources.append(origin)
        q = sum(quantities(p.start))
        for metric, amount in (
            ("revenue", q * 100),
            ("cost", q * 60),
            ("gross_margin", q * 40),
            ("margin_percent", 40),
            ("units", q),
            ("realized_units", q),
        ):
            rows.append(
                WeeklyObservation(
                    ChannelId(ch),
                    metric,
                    amount,
                    origin,
                    primary_revenue=metric == "revenue",
                )
            )
    return sources, rows


async def sales_history(report, row, level, start, cutoff):
    units = 6 if level == "product" else 10
    return {
        start + i * WEEK: Decimal(units) for i in range((cutoff - start) // WEEK)
    }, []


async def direct_history(store, report, row, level, start, cutoff, *args):
    return await sales_history(report, row, level, start, cutoff)


@contextmanager
def profile(card):
    channel = CHANNELS[card.channel]

    async def markets(service, ctx, *args):
        return (
            [observed(service, ctx, "rask-" + channel, channel)]
            if channel in ("wb", "ozon", "yandex")
            else []
        )

    async def retail(service, ctx, *args):
        return (
            observed(service, ctx, "retail-odata", channel)
            if channel == "retail"
            else ([], [])
        )

    async def shipped(service, ctx, *args):
        return (
            observed(service, ctx, "onec-online", channel)
            if channel == "online"
            else ([], [])
        )

    async def catalog(store, ident, *, progress=None):
        report = await store.get(ident)
        start = report.context.periods.current.start
        rows = tuple(
            Product(
                label=label,
                article=label,
                key=f"item-{i}",
                group="Ароматы",
                channel=channel,
                units=q,
                revenue=q * 100,
                cost=q * 60,
                returned=0,
                stock=0 if start == MON else 4,
                daily_units={start: q},
                daily={start: q * 100},
            )
            for i, (label, q) in enumerate(
                zip((card.sku, "ALT42", "ALT83"), quantities(start), strict=True)
            )
        )
        cat = Catalog(id="v1", report_id=ident, captured=datetime.now(UTC), rows=rows)
        await save_version(store, ident, "catalog", "", cat)
        return cat

    with synthetic(fixed=True), ExitStack() as stack:
        stack.enter_context(
            patch.object(
                LiveRask,
                "sellers",
                AsyncMock(return_value={"wb": "43", "ozon": "42", "yandex": "44"}),
            )
        )
        for method, fn in [
            ("_marketplaces", markets),
            ("_retail", retail),
            ("_shipments", shipped),
        ]:
            stack.enter_context(patch.object(HybridWeekService, method, fn))
        for target, fn in [
            ("src.tools.products.collect_catalog", catalog),
            ("src.reports.product_forecast.market_history", sales_history),
            ("src.reports.product_forecast.onec_history", direct_history),
        ]:
            stack.enter_context(patch(target, fn))
        stack.enter_context(
            patch.object(
                httpx.AsyncClient,
                "send",
                side_effect=AssertionError("Внешний источник"),
            )
        )
        yield create_runtime(), catalog


async def seed(runtime, catalog):
    """Два полных сопоставимых каталога, срез июня и недельный прогноз с наступившим фактом."""
    store = archive(runtime.settings)
    service = working_report_service(runtime.settings, store)
    for start in (MON - WEEK, date(2026, 5, 25), date(2026, 11, 16), MON):
        req = report_request("week", start=start, today=MON + 10 * timedelta(days=1))
        run = await service.resolve_owner_report(req)
        report = await store.get(run.id)
        if not report:
            raise ValueError(f"Нет версии {start} {run.status}")
        cat = await catalog(store, run.id)
        r = cat.rows[0]
        origin = next_week(report)
        hist, _ = await sales_history(report, r, "product", origin - 104 * WEEK, origin)
        projections = [
            await save_projection(store, report, cat, r, "product", 4, hist, [])
        ]
        if start not in (MON, date(2026, 5, 25)):
            continue
        s = portfolio(3, season=start != MON)
        forecasts = []
        lines = []
        for i, row in enumerate(s.lines):
            j = i // 2
            obj = cat.rows[j]
            qty = obj.units if i % 2 == 0 else Decimal(4)
            ch = obj.channel if i % 2 == 0 else ChannelId.WHOLESALE
            lines.append(
                row.model_copy(
                    update={
                        "channel": ch,
                        "units": (qty,) * s.horizon,
                        "price": Decimal(100),
                        "cost": Decimal(60),
                    }
                )
            )
            forecasts.append(
                projections[0].model_copy(
                    update={
                        "id": str(i),
                        "channel": ch,
                        "history": dict.fromkeys(hist, qty),
                        "predictions": {
                            origin + n * WEEK: qty for n in range(s.horizon)
                        },
                        "horizon": s.horizon,
                    }
                )
            )
        stocks = s.inputs.stock.copy()
        raw = next(iter(stocks))
        stocks[raw] = Stock(
            physical=45,
            receipts=(
                Receipt(
                    id="supplier", kind="purchase", due=origin + 2 * WEEK, quantity=60
                ),
            ),
        )
        inputs = s.inputs.model_copy(
            update={
                "stock_at": origin,
                "observed_at": datetime.combine(origin, datetime.min.time(), UTC),
                "stock": stocks,
            }
        )
        snap = s.model_copy(
            update={
                "id": "portfolio",
                "catalog_id": cat.id,
                "inputs": inputs,
                "lines": tuple(lines),
                "report_id": report.id,
            }
        )
        bundle = BusinessData(
            id=snap.id,
            snapshot=snap,
            projections=tuple(forecasts),
            articles=tuple(cat.rows[i // 2].article for i in range(len(lines))),
            excluded={},
        )
        await save_version(
            store,
            report.id,
            "business",
            cat.id + ("/four" if start == MON else "/season"),
            bundle,
        )
