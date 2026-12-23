"""Подключение книг Раска к штатной недельной сводке."""

import hashlib
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from src.integrations.marketplaces.rask_api import (
    MARKET_IDS,
    MOCK_KEY,
    RaskClient,
    RaskMock,
)
from src.integrations.marketplaces.rask_data import RASK_VERSION, RaskError, RaskValues
from src.integrations.marketplaces.rask_live import LiveRask
from src.integrations.marketplaces.rask_xlsm import RaskInput, rask_month
from src.reports.owners.calculations import Point, difference, ratio, rounded
from src.reports.owners.constants import ChannelId
from src.reports.owners.hybrid_sections import WeeklyObservation
from src.reports.owners.models import (
    MonthPeriod,
    ReportContext,
    SourceBinding,
    SourceRef,
)

METRICS = {
    "revenue": "revenue",
    "realized_units": "realized_units",
    "orders_units": "orders_units",
    "orders_value": "orders_value",
    "delivered_units": "delivered_units",
    "returned_units": "returned_units",
    "after_spp": "realization_after_all_discounts",
    "stock": "rask_marketplace_stock",
    "profit": "rask_operating_profit",
    "ebitda": "rask_ebitda",
}
EXPENSES = {
    "commission": "expense_sales_commission",
    "logistics": "expense_logistics",
    "storage": "expense_storage",
    "advertising": "expense_rask_advertising",
    "tax": "expense_rask_tax",
    "cost": "rask_cost",
}


def rask_source_label(source: SourceRef) -> str | None:
    """Показать путь получения и статус контрольной книги в отчёте и чате."""
    if not source.binding_key.startswith("rask-") or source.snapshot_id is None:
        return None
    route = (
        "API"
        if source.adapter_version.endswith("-live")
        else "локальный mock REST"
        if source.adapter_version.endswith("-api_mock")
        else "книга"
    )
    scope = " · для сверки" if source.scope_id.endswith("/control") else ""
    return f"Раск · {route}{scope}"


def rask_bindings(
    inputs: tuple[RaskInput, ...], route: str
) -> tuple[SourceBinding, ...]:
    """Зафиксировать выбор источника, кабинета, версии книги и роль выручки."""
    bindings = []
    for item in inputs:
        version = item.book.digest if item.book else "unavailable"
        role = "primary" if item.spec.primary_revenue else "control"
        bindings.append(
            SourceBinding(
                key=f"rask-{item.marketplace}",
                provider=f"{RASK_VERSION}-{route}",
                scope_id=f"{item.spec.seller_id}/{version}/{role}",
                mode="live",
                domain=ChannelId(item.marketplace),
            )
        )
    return tuple(bindings)


async def read_rask_sources(
    context: ReportContext, inputs: tuple[RaskInput, ...], route: str
):
    """Собрать одинаковые метрики из книги или локального HTTP-ответа Раска."""
    if not inputs:
        return [], []
    periods = tuple(
        p
        for p in (
            context.periods.current,
            context.periods.previous,
            context.periods.year_ago,
        )
        if p
    )
    requested = tuple(p.end for p in periods)
    api_results = {}
    if route == "api_mock":
        async with httpx.AsyncClient(
            transport=RaskMock(inputs).transport(), trust_env=False
        ) as http:
            client = RaskClient(http, MOCK_KEY)
            sellers = {
                (s.marketplaceId, s.foreignSellerId) for s in await client.sellers()
            }
            for item in inputs:
                if item.book is None:
                    continue
                try:
                    if (
                        MARKET_IDS[item.marketplace],
                        item.spec.seller_id,
                    ) not in sellers:
                        raise RaskError("Кабинет отсутствует в списке API Раска")
                    api_results[item.marketplace] = await client.weekly(
                        item.marketplace, item.spec.seller_id, requested
                    )
                except RaskError as exc:
                    api_results[item.marketplace] = str(exc)
    sources, rows = [], []
    bindings = {binding.key: binding for binding in context.bindings}
    checked_at = datetime.now(UTC)
    for item in inputs:
        binding = bindings[f"rask-{item.marketplace}"]
        response = (
            api_results.get(item.marketplace)
            if route == "api_mock"
            else item.book.weeks
            if item.book
            else None
        )
        error = item.issue or (response if isinstance(response, str) else None)
        weeks = (
            {row.start: row.values for row in response}
            if isinstance(response, tuple)
            else {}
        )
        for period in periods:
            book = item.book
            month = (
                rask_month(book, period.start, period.end)
                if book and isinstance(period, MonthPeriod)
                else None
            )
            values = (
                month.values
                if isinstance(period, MonthPeriod) and month
                else (
                    None if isinstance(period, MonthPeriod) else weeks.get(period.start)
                )
            )
            ready = values is not None and book is not None
            transport = (
                "локальный mock REST" if route == "api_mock" else "прямое чтение файла"
            )
            if ready:
                if month is None:
                    line_ids = ", ".join(map(str, book.ranges[period.start]))
                    evidence = f"лист «{book.sheet}», строки {line_ids}"
                else:
                    evidence = month.evidence
                notes = (
                    f"Фактические данные из сохранённой книги Раска, {evidence}. Получено через {transport}.",
                    "Себестоимость, расходы и операционная прибыль приведены по базе Раска.",
                )
                if not item.spec.primary_revenue:
                    notes += (
                        "Выручка показана для сверки отдельно от итога компании.",
                    )
            else:
                absent = (
                    "Книга Раска не покрывает точно выбранные дни месяца"
                    if isinstance(period, MonthPeriod)
                    else (
                        "Неделя закрыта не полностью в книге"
                        if book and period.start in book.incomplete
                        else "В книге нет данных за неделю"
                    )
                )
                notes = (error or absent,)
            source = SourceRef(
                id=f"{binding.key}/{period.start}",
                binding_key=binding.key,
                owner_id=context.owner_id,
                scope_id=binding.scope_id,
                mode="live",
                origin="computed_from_live" if ready else "unavailable",
                snapshot_id=book.digest if ready else None,
                period=period,
                retrieved_at=checked_at,
                adapter_version=binding.provider,
                methodology_version=f"rask-month-{month.basis}-v1"
                if month
                else RASK_VERSION,
                data_status="complete" if ready else "unavailable",
                limitations=notes,
            )
            sources.append(source)
            if ready:
                rows.extend(
                    WeeklyObservation(
                        ChannelId(item.marketplace),
                        metric,
                        value,
                        source,
                        primary_revenue=item.spec.primary_revenue
                        and metric == "revenue",
                    )
                    for metric, value in _metrics(values, item.marketplace).items()
                )
    return sources, rows


def _metrics(
    values: RaskValues, market: str, *, live=False
) -> dict[str, Decimal | int]:
    result = {key: getattr(values, field) for field, key in METRICS.items()}
    for field, key in EXPENSES.items():
        value = getattr(values, field)
        result[key] = (
            value.copy_negate()
            if value is not None and not live and market != "wb"
            else value
        )
    revenue = Point(values.revenue)
    gross = difference(revenue, Point(result["rask_cost"]))
    result["rask_gross_margin"] = gross.value
    realized = Point(
        Decimal(values.realized_units) if values.realized_units is not None else None
    )
    orders = Point(
        Decimal(values.orders_units) if values.orders_units is not None else None
    )
    ratios = {
        "rask_margin_percent": ratio(gross, revenue, percent=True),
        "average_price": ratio(revenue, realized),
        "realization_to_orders": ratio(realized, orders, percent=True),
    }
    for key, point in ratios.items():
        if point.value is not None:
            result[key] = rounded(point.value)
    return {key: value for key, value in result.items() if value is not None}


def live_bindings(sellers):
    return tuple(
        SourceBinding(
            key=f"rask-{market}",
            provider="rask-rest-v1-live",
            scope_id=f"{sellers.get(market, 'missing')}/primary",
            mode="live",
            domain=ChannelId(market),
        )
        for market in MARKET_IDS
    )


async def read_live_sources(context, settings, trend):
    sources, rows = [], []
    async with LiveRask(settings.rask_api_key) as api:
        for binding in context.bindings:
            if not binding.key.startswith("rask-"):
                continue
            seller = binding.scope_id.split("/")[0]
            market = binding.domain
            periods = context.periods
            for period in (periods.current, periods.previous, periods.year_ago):
                if not period:
                    continue
                values = None
                digest = None
                try:
                    if seller == "missing":
                        raise RaskError("Нет доступа к кабинету")
                    values, basis, points = await api.period(
                        market,
                        seller,
                        period.start,
                        period.end,
                        calendar=isinstance(period, MonthPeriod),
                    )
                    digest = hashlib.sha256(
                        "".join(
                            f"{d}/{v.model_dump_json()}" for d, v in points
                        ).encode()
                    ).hexdigest()
                    note = f"РАСК API · {basis}. Реализация до СПП. Затраты и прибыль в базе РАСК."
                    if period == periods.current:
                        trend[market] = {d: v.revenue for d, v in points}
                        if len(points) == 1 and (
                            not isinstance(period, MonthPeriod)
                            or period.kind == "month"
                        ):
                            try:
                                day_total, days = await api.general(
                                    market, seller, period.start, period.end
                                )
                                daily = {
                                    d: Decimal(
                                        str(
                                            v["details"][
                                                "vsyaStoimostRealizovannogoTovaraDoSppSum"
                                            ]
                                        )
                                    )
                                    for d, v in days.items()
                                }
                                if all(v.is_finite() for v in daily.values()):
                                    trend[market] = daily
                                    if day_total.revenue != values.revenue:
                                        note += f" Дневная детализация «Общий» отличается на {day_total.revenue - values.revenue:+.2f} ₽."
                            except (ValueError, TypeError, KeyError, ArithmeticError):
                                note += " Нет полного дневного ряда."
                except (ValueError, TypeError, KeyError) as exc:
                    note = (
                        str(exc)
                        if isinstance(exc, RaskError)
                        else "Неподдерживаемая схема ответа РАСК"
                    )
                source = SourceRef(
                    id=f"{binding.key}/{period.start}",
                    binding_key=binding.key,
                    owner_id=context.owner_id,
                    scope_id=binding.scope_id,
                    mode="live",
                    origin="computed_from_live" if values else "unavailable",
                    snapshot_id=digest,
                    period=period,
                    retrieved_at=datetime.now(UTC),
                    adapter_version=binding.provider,
                    methodology_version="rask-calendar-v1"
                    if isinstance(period, MonthPeriod)
                    else "rask-week-v2",
                    data_status="complete" if values else "unavailable",
                    limitations=(note,),
                )
                sources.append(source)
                if values:
                    rows.extend(
                        WeeklyObservation(
                            market, key, value, source, primary_revenue=key == "revenue"
                        )
                        for key, value in _metrics(values, market, live=True).items()
                    )
    return sources, rows
