"""Сохранение единого отчёта из архивной розницы и прямых API площадок."""

import asyncio
import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from src.core.config import PROJECT_ROOT, AppSettings
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.marketplaces.rask_data import RaskError
from src.integrations.marketplaces.rask_live import LiveRask, slices
from src.integrations.marketplaces.rask_xlsm import RaskInput, load_rask_inputs
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_planning import PlanningProfile, read_physical_stock
from src.integrations.onec.odata_production import (
    AREAS,
    ASSEMBLIES_VERSION,
    PIECES_VERSION,
    load_production_profile,
    read_assembly_count,
)
from src.integrations.onec.odata_products import (
    PRODUCTS_VERSION,
    WeeklyProducts,
    read_weekly_products,
)
from src.integrations.onec.odata_shipments import (
    SHIPMENTS_VERSION,
    load_shipment_profile,
    read_shipment_totals,
)
from src.integrations.onec.odata_timesheet import read_workshop_hints
from src.integrations.onec.odata_week import (
    ODataWeekSnapshot,
    read_odata_report_snapshot,
)
from src.reports.onec_odata import (
    ODataWeekReports,
    odata_report_scope_key,
    retail_drivers,
)
from src.reports.owners.blueprint import build_monthly_periods, build_periods
from src.reports.owners.calculations import rounded
from src.reports.owners.calendar_data import (
    aggregate_products,
    aggregate_retail,
    archive_cache_key,
    cached,
    chunks,
)
from src.reports.owners.constants import (
    COST_LIMITATIONS,
    COST_REVENUE_MISMATCH,
    MAX_ROWS,
    METRIC_SPECS,
    TIMEZONE,
    ChannelId,
)
from src.reports.owners.hybrid_sections import (
    HYBRID_VERSION,
    WeeklyObservation,
    build_hybrid_report,
)
from src.reports.owners.live_costing import calculate_costs
from src.reports.owners.models import (
    DimensionRef,
    MonthlyOwnerReportRequest,
    MonthPeriod,
    OwnerReportRequest,
    ReportContext,
    SourceBinding,
    SourceRef,
)
from src.reports.owners.policies import ReportPolicy
from src.reports.owners.rask_source import (
    live_bindings,
    rask_bindings,
    read_live_sources,
    read_rask_sources,
)
from src.reports.owners.store import OwnerReportRun, OwnerReportStore
from src.reports.owners.workbooks import (
    COST_PILOT_VERSION,
    COST_VERSION,
    LABOR_RATE_VERSION,
    MONTH_REFERENCE_RATES,
    TAB_VERSION,
    CostProfile,
    LaborReference,
    WeeklyWorkbookFiles,
    read_cost_book,
    read_labor_hours,
)
from src.storage.sqlite import SQLiteDatabase


def hybrid_archive(path: Path, owner_id: str) -> OwnerReportStore:
    """Открыть архив владельца, сохраняя видимость его старых версий при смене режима."""
    return OwnerReportStore(
        path,
        owner_id=owner_id,
        wb_account="weekly",
        onec_database="weekly",
        mode="hybrid",
    )


def working_report_service(
    settings: AppSettings,
    archive: OwnerReportStore,
    *,
    database: SQLiteDatabase | None = None,
) -> "HybridWeekService":
    """Один рабочий выпуск для интерфейса, агента и командной строки."""
    return HybridWeekService(
        archive,
        ODataWeekReports(
            database or SQLiteDatabase(settings.resolve_path(settings.memory_db_path)),
            settings.owner_id,
        ),
        onec=ODataSettings(),
        marketplace=MarketplaceSettings(),
        workbooks=WeeklyWorkbookFiles.from_settings(settings),
        inventory_profile_path=(
            settings.resolve_path(settings.production_profile_path)
            if settings.production_profile_path
            else None
        ),
    )


class HybridWeekService:
    """Сборка одной закрытой недели с независимым режимом каждого источника."""

    def __init__(
        self,
        store: OwnerReportStore,
        retail: ODataWeekReports,
        *,
        onec: ODataSettings,
        marketplace: MarketplaceSettings,
        workbooks: WeeklyWorkbookFiles | None = None,
        inventory_profile_path: Path | None = None,
    ):
        self.retail, self.store = retail, store
        self.onec, self.marketplace = onec, marketplace
        self.workbooks = workbooks
        self.inventory_profile_path = inventory_profile_path
        from src.chat.events import progress

        self.progress = progress.get()
        self.refresh = False

    def _context(
        self,
        request: OwnerReportRequest | MonthlyOwnerReportRequest,
        profile_id: str | None,
        production_id: str | None = None,
        inventory_id: str | None = None,
        rask_inputs: tuple[RaskInput, ...] = (),
    ) -> ReportContext:
        try:
            retail_scope = odata_report_scope_key(self.onec)
        except ODataIssue:
            retail_scope = "unconfigured"
        market = self.marketplace
        as_of = datetime.now(ZoneInfo(TIMEZONE)).date()
        monthly = isinstance(request, MonthlyOwnerReportRequest)
        periods = (
            build_monthly_periods(request, as_of=as_of)
            if monthly
            else build_periods(request, as_of=as_of)
        )
        on_demand = self.onec.permits_report(
            periods.current.start, periods.current.end
        ) and bool(self.onec.password.get_secret_value())
        onec_route = "read" if on_demand else "archive"
        archive = self.onec.archive_2025
        bindings = (
            SourceBinding(
                key="retail-odata",
                provider=f"onec-odata-week-{onec_route}"
                + ("-archive-2025" if archive else ""),
                scope_id=retail_scope,
                mode="live",
                domain=ChannelId.RETAIL,
            ),
            SourceBinding(
                key="onec-assemblies",
                provider=f"{ASSEMBLIES_VERSION}-{onec_route}",
                scope_id=production_id or retail_scope,
                mode="live",
                domain="production",
            ),
            SourceBinding(
                key="onec-product-lines",
                provider=f"{PRODUCTS_VERSION}-{onec_route}",
                scope_id=profile_id or "unconfigured",
                mode="live",
            ),
        )
        commercial = tuple(
            SourceBinding(
                key=f"onec-{channel}",
                provider=f"{SHIPMENTS_VERSION}-{onec_route}",
                scope_id=profile_id or "unconfigured",
                mode="live",
                domain=channel,
            )
            for channel in (
                ChannelId.ONLINE,
                ChannelId.WHOLESALE,
                ChannelId.GOLDEN_APPLE,
            )
        )
        workbooks = ()
        if self.workbooks:
            inputs = self.workbooks
            calculator_scope = hashlib.sha256(
                f"{inputs.calculator.digest}/{inputs.sku_profile.digest}".encode()
            ).hexdigest()
            workbooks = (
                SourceBinding(
                    key="production-timesheet",
                    provider=TAB_VERSION,
                    scope_id=inputs.timesheet.digest or "unavailable",
                    mode="live",
                    domain="production",
                ),
                SourceBinding(
                    key="production-labor-rate",
                    provider=LABOR_RATE_VERSION,
                    scope_id=LABOR_RATE_VERSION,
                    mode="live",
                    domain="production",
                ),
                SourceBinding(
                    key="production-labor-reference",
                    provider="owners-labor-reference-v1",
                    scope_id=inputs.labor_reference.digest or "unavailable"
                    if inputs.labor_reference
                    else "unavailable",
                    mode="live",
                    domain="production",
                ),
                SourceBinding(
                    key="owner-calculator",
                    provider=COST_VERSION,
                    scope_id=calculator_scope,
                    mode="live",
                ),
            )
        bindings = (
            bindings
            + commercial
            + (
                SourceBinding(
                    key="onec-inventory",
                    provider="onec-physical-stock-v1",
                    scope_id=inventory_id or "unconfigured",
                    mode="live",
                ),
            )
            + workbooks
        )
        live = market.rask_mode == "live"
        return ReportContext(
            owner_id=self.retail.owner_id,
            request=request,
            periods=periods,
            mode="hybrid",
            methodology_version=HYBRID_VERSION,
            bindings=bindings
            + (
                live_bindings(rask_inputs)
                if live
                else rask_bindings(rask_inputs, "workbook")
            ),
            timeout_seconds=3600 if monthly else 500,
            policy=ReportPolicy(
                id=HYBRID_VERSION,
                version="1",
                demo_only=False,
                effective_from=periods.current.start,
                rationale="Суммировать рабочие продажи в принятой денежной базе по одному первичному источнику на канал.",
            ),
        )

    def _local_profiles(self):
        """Считать те же версии локальных профилей для поиска и сборки."""
        profile, profile_issue = None, None
        if self.onec.shipments_profile_path is not None:
            try:
                profile = load_shipment_profile(
                    self.onec.shipments_profile_path, odata_report_scope_key(self.onec)
                )
            except ODataIssue as exc:
                profile_issue = exc.code
        profile_id = (
            hashlib.sha256(profile.model_dump_json().encode()).hexdigest()
            if profile
            else None
        )
        production_profile, production_issue = None, None
        if self.onec.production_profile_path is not None:
            try:
                production_profile = load_production_profile(
                    self.onec.production_profile_path, odata_report_scope_key(self.onec)
                )
            except ODataIssue as exc:
                production_issue = exc.code
        production_id = (
            hashlib.sha256(production_profile.model_dump_json().encode()).hexdigest()
            if production_profile
            else None
        )
        inventory_profile = None
        if self.inventory_profile_path is not None:
            try:
                inventory_profile = PlanningProfile.model_validate_json(
                    self.inventory_profile_path.read_bytes()
                )
            except (OSError, ValueError):
                pass
        inventory_id = (
            hashlib.sha256(inventory_profile.model_dump_json().encode()).hexdigest()
            if inventory_profile
            else None
        )
        return (
            profile,
            profile_issue,
            production_profile,
            production_issue,
            inventory_profile,
            (profile_id, production_id, inventory_id),
        )

    async def _inputs(self, *, offline: bool):
        """Рабочие кабинеты подтверждаются при сборке, при поиске сеть исключена."""
        if self.marketplace.rask_mode == "live":
            key = self.marketplace.rask_api_key
            fingerprint = hashlib.sha256(key.get_secret_value().encode()).hexdigest()
            if offline:
                return await self.store.known_sellers(fingerprint)
            async with LiveRask(key) as api:
                sellers = await api.sellers()
            await self.store.remember_sellers(fingerprint, sellers)
            return sellers
        if self.marketplace.rask_mode == "disabled":
            return ()
        path = self.marketplace.rask_manifest_path
        if path is None:
            raise RaskError("Для режима Раска укажите RASK_MANIFEST_PATH")
        return await asyncio.to_thread(load_rask_inputs, PROJECT_ROOT / path)

    async def find(
        self, request: OwnerReportRequest | MonthlyOwnerReportRequest
    ) -> OwnerReportRun | None:
        """Искать только рабочие версии того же владельца, периода, профилей и методики."""
        inputs = await self._inputs(offline=True)
        if inputs is None:
            return None
        *_, ids = await asyncio.to_thread(self._local_profiles)
        return await self.store.latest_ready(self._context(request, *ids, inputs))

    async def create(
        self,
        request: OwnerReportRequest | MonthlyOwnerReportRequest,
        *,
        refresh_id: str | None = None,
    ) -> OwnerReportRun:
        """Совместимый вход для CLI, расписания и обновления конкретной ревизии."""
        if refresh_id:
            return await self._collect(request, refresh_id=refresh_id)
        return await self.resolve_owner_report(request)

    async def resolve_owner_report(
        self,
        request: OwnerReportRequest | MonthlyOwnerReportRequest,
        *,
        refresh: bool = False,
    ) -> OwnerReportRun:
        """Сначала проверить архив. По явному обновлению перечитать кабинеты и источники."""
        self.progress("Ищем отчёт за выбранный период")
        if not refresh and (found := await self.find(request)):
            self.progress("Открываем сохранённую версию…")
            return found
        return await self._collect(request, refresh=refresh)

    async def _collect(
        self,
        request: OwnerReportRequest | MonthlyOwnerReportRequest,
        *,
        refresh: bool = False,
        refresh_id: str | None = None,
    ) -> OwnerReportRun:
        (
            profile,
            profile_issue,
            production_profile,
            production_issue,
            inventory_profile,
            ids,
        ) = await asyncio.to_thread(self._local_profiles)
        rask_inputs = await self._inputs(offline=False)
        context = self._context(request, *ids, rask_inputs)
        if not refresh_id and (latest := await self.store.latest_ready(context)):
            if not refresh:
                return latest
            refresh_id = latest.id
        parent = await self.store.get(refresh_id) if refresh_id else None
        if refresh_id and (parent is None or parent.context != context):
            raise ValueError(
                "Исходный снимок или его профиль изменился. Создайте новый отчёт."
            )
        claim = await self.store.claim(context, parent=parent)
        if not claim.acquired:
            return claim.run
        try:
            period = context.periods.current
            trend = {}
            self.refresh = refresh or bool(refresh_id)
            self.progress("Загружаем данные 1С и площадок")
            # У каждого коннектора собственный дедлайн. Сбой одного источника
            # не отменяет готовые данные остальных.
            (
                retail,
                marketplaces,
                shipments,
                production,
                products,
                inventory,
            ) = await asyncio.gather(
                self._retail(context, self.refresh),
                self._marketplaces(context, rask_inputs, trend),
                self._shipments(context, profile, profile_issue, period),
                self._production(context, production_profile, production_issue, period),
                self._products(context, profile, period),
                self._inventory(context, inventory_profile),
            )
            parts = (
                retail,
                *marketplaces,
                shipments,
                production,
                products[:2],
                inventory,
            )
            cost_audit = ()
            costs = {}
            production_rows = list(production[1])
            comparison_parts = []
            top_dimensions = {
                row.dimension.id: row.dimension for row in products[1] if row.dimension
            }
            for historical in context.periods.distinct_periods[1:]:
                if historical is None or not self.onec.permits_report(
                    historical.start, historical.end
                ):
                    continue
                (
                    prior_shipments,
                    prior_production,
                    prior_products,
                ) = await asyncio.gather(
                    self._shipments(context, profile, profile_issue, historical),
                    self._production(
                        context, production_profile, production_issue, historical
                    ),
                    self._products(
                        context, profile, historical, top_dimensions=top_dimensions
                    ),
                )
                production_rows.extend(prior_production[1])
                comparison_parts.extend(
                    (prior_shipments, prior_production, prior_products[:2])
                )
                if self.workbooks is not None:
                    prior_cost = self._costing(
                        context,
                        prior_products,
                        retail[1] + prior_shipments[1],
                        historical,
                    )
                    comparison_parts.append(prior_cost[:2])
            if self.workbooks is not None:
                labor = await self._labor_with_departments(context, production_rows)
                costing = self._costing(
                    context, products, retail[1] + shipments[1], period, costs=costs
                )
                parts = (*parts, labor, costing[:2])
                cost_audit = costing[2]
            parts = (*parts, *comparison_parts)
            self.progress("Рассчитываем показатели и сравнения")
            report = build_hybrid_report(
                context,
                report_id=claim.run.id,
                created_at=claim.run.created_at,
                revision=claim.run.revision,
                parent_id=claim.run.parent_id,
                sources=tuple(source for sources, _ in parts for source in sources),
                observations=tuple(row for _, rows in parts for row in rows),
                cost_audit=cost_audit,
            )
            for sale in products[2]:
                series = trend.setdefault(sale.channel, {})
                for d, v in sale.daily.items():
                    label = (
                        d.replace(day=1)
                        if isinstance(period, MonthPeriod) and period.kind != "month"
                        else d
                    )
                    series[label] = series.get(label, Decimal(0)) + v
            report = report.model_copy(update={"revenue_trend": trend})
            await self.store.finish(
                claim.run,
                report,
                products=tuple(
                    s.model_copy(update={"cost": costs.get((s.channel, s.item))})
                    for s in products[2]
                ),
            )
        except asyncio.CancelledError:
            await self.store.fail(claim.run, "cancelled")
            raise
        except (ValueError, sqlite3.Error, OSError, RuntimeError):
            await self.store.fail(claim.run, "weekly_snapshot_failed")
        status = await self.store.status(claim.run.id)
        if status is None:
            raise RuntimeError("Состояние недельного отчёта недоступно")
        return status

    async def _marketplaces(self, context, rask_inputs, trend):
        if self.marketplace.rask_mode == "live":
            return (await read_live_sources(context, self.marketplace, trend),)
        if not rask_inputs:
            return ()
        return (await read_rask_sources(context, rask_inputs),)

    async def _inventory(self, context, profile):
        period, key = context.periods.current, "onec-inventory"
        issue = "Укажите проверенный профиль товаров, организаций и складов"
        if profile is not None and self.onec.permits_report(period.start, period.end):
            as_of = period.end + timedelta(days=1)
            try:
                async with asyncio.timeout(30):
                    stock = await read_physical_stock(self.onec, profile, as_of)
            except (ODataIssue, TimeoutError) as exc:
                issue = (
                    exc.code if isinstance(exc, ODataIssue) else "Истекло время чтения"
                )
            else:
                source = self._source(
                    context,
                    key,
                    period,
                    snapshot_id=stock.digest,
                    version="onec-physical-stock-v1",
                    note=(
                        f"Остаток на {as_of:%d.%m.%Y} 00:00 МСК. "
                        f"Товаров: {len(stock.items)}, организаций: {len(profile.organizations)}, "
                        f"склады: {len(profile.warehouses) or 'все в контуре'}. "
                        "Единица: шт. Резервы не вычитались.",
                    ),
                )
                rows = [
                    WeeklyObservation(
                        "inventory",
                        "physical_stock",
                        item.units,
                        source,
                        DimensionRef(
                            kind="product", id=str(item.item), label=item.label
                        ),
                    )
                    for item in stock.items
                ]
                rows.append(
                    WeeklyObservation(
                        "inventory",
                        "physical_stock",
                        sum((item.units for item in stock.items), Decimal(0)),
                        source,
                    )
                )
                return [source], rows
        elif profile is not None:
            issue = "Период для сбора остатков не разрешён"
        return [self._source(context, key, period, note=(issue,))], []

    async def _products(self, context, profile, period, *, top_dimensions=None):
        key = "onec-product-lines"
        issue = "Профиль каналов 1С не задан"
        if profile and self.onec.permits_report(period.start, period.end):
            try:
                async with asyncio.timeout(
                    3000 if isinstance(period, MonthPeriod) else 90
                ):
                    parts = []
                    for piece in chunks(period):
                        self.progress(
                            f"Товары 1С · {piece.start:%d.%m.%Y} — {piece.end:%d.%m.%Y}"
                        )

                        async def collect(chunk=piece):
                            return await read_weekly_products(self.onec, chunk, profile)

                        parts.append(
                            await cached(
                                self.store.path,
                                context.owner_id
                                + profile.model_dump_json()
                                + archive_cache_key(self.onec, piece),
                                piece,
                                WeeklyProducts,
                                collect,
                                refresh=self.refresh,
                            )
                            if isinstance(period, MonthPeriod)
                            else await collect()
                        )
                    result = aggregate_products(parts)
            except (ODataIssue, TimeoutError) as exc:
                issue = (
                    exc.code if isinstance(exc, ODataIssue) else "время чтения истекло"
                )
            else:
                source = self._source(
                    context,
                    key,
                    period,
                    snapshot_id=result.content_id,
                    version=PRODUCTS_VERSION,
                    note=(
                        "Штучные запасы по строкам чеков и накладных. Топ по артикулам розницы и ИМ исключает обобщённые позиции, сырьё, комплектующие, кофейни, услуги и сертификаты.",
                    ),
                )
                rows = [
                    WeeklyObservation(channel, "units", value, source)
                    for channel, value in result.quantities.items()
                    if channel != ChannelId.RETAIL
                ]
                if top_dimensions is None:
                    ranks = (
                        (
                            DimensionRef(
                                kind="product", id=str(row.id), label=row.label
                            ),
                            row,
                        )
                        for row in result.top
                    )
                else:
                    indexed = {str(row.id): row for row in result.ranked}
                    ranks = (
                        (dimension, indexed.get(id_))
                        for id_, dimension in top_dimensions.items()
                        if id_ in indexed or result.ranking_complete
                    )
                for dimension, row in ranks:
                    rows.extend(
                        (
                            WeeklyObservation(
                                "retail_online",
                                "revenue",
                                row.revenue if row else 0,
                                source,
                                dimension,
                            ),
                            WeeklyObservation(
                                "retail_online",
                                "units",
                                row.units if row else 0,
                                source,
                                dimension,
                            ),
                        )
                    )
                return [source], rows, result.sales
        return (
            [
                self._source(
                    context,
                    key,
                    period,
                    note=(f"Товарные строки недоступны: {issue}.",),
                )
            ],
            [],
            (),
        )

    async def _labor_with_departments(self, context, production):
        periods = (context.periods.current, context.periods.previous)
        file = self.workbooks.timesheet
        try:
            sheets = read_labor_hours(file, periods)
        except ValueError:
            return self._labor(context, production)
        for period in periods:
            tab = sheets[period.start]
            hints = {}
            if tab.unknown_months and self.onec.permits_report(
                period.start, period.end
            ):
                for first, last in slices(period.start, period.end):
                    month = (first.year, first.month)
                    if month not in tab.unknown_months:
                        continue
                    try:
                        async with asyncio.timeout(25):
                            hints[month] = await read_workshop_hints(
                                self.onec, first, last
                            )
                    except (ODataIssue, TimeoutError):
                        # Сохраняем исходную неполноту без догадок о цехе.
                        continue
            if hints:
                sheets.update(read_labor_hours(file, (period,), hints))
        return self._labor(context, production, sheets)

    def _labor(self, context, production, sheets=None):
        periods = context.periods
        file = self.workbooks.timesheet
        results, rows = [], []
        try:
            if sheets is None:
                sheets = read_labor_hours(file, (periods.current, periods.previous))
        except ValueError as exc:
            return [
                self._source(
                    context, "production-timesheet", periods.current, note=(str(exc),)
                )
            ], []
        output = {
            (row.source.period.start, row.dimension.id if row.dimension else None): row
            for row in production
            if row.metric in {"output_units", "recorded_output_units"}
        }
        reference_file = self.workbooks.labor_reference
        reference = None
        if reference_file and reference_file.body is not None:
            try:
                reference = LaborReference.model_validate_json(reference_file.body)
            except ValueError:
                results.append(
                    self._source(
                        context,
                        "production-labor-reference",
                        periods.current,
                        note=("Файл контрольных часов имеет неверный формат.",),
                    )
                )
        for period in (periods.current, periods.previous):
            tab = sheets[period.start]
            covered_days = (period.end - period.start).days + 1 - len(tab.missing_days)
            notes = []
            if not covered_days:
                notes.append(
                    f"За {period.start:%d.%m.%Y}–{period.end:%d.%m.%Y} в табеле нет смен. Часы, шт/час и ₽/шт недоступны."
                )
            elif len(tab.missing_days) >= 7:
                notes.append(
                    f"За {period.start:%d.%m.%Y}–{period.end:%d.%m.%Y} в табеле нет данных за {len(tab.missing_days)} дн. Показатели труда за весь период недоступны."
                )
            elif tab.assigned_by_register:
                notes.append(
                    f"По регистру «Табель» 1С уточнён участок для {tab.assigned_by_register:g} ч за {period.start:%d.%m}–{period.end:%d.%m}. Часы взяты из книги."
                )
            identity = (
                hashlib.sha256(
                    f"{file.digest}/{tab.hours}/{tab.assigned_by_register}".encode()
                ).hexdigest()
                if tab.assigned_by_register
                else file.digest
            )
            source = self._source(
                context,
                "production-timesheet",
                period,
                snapshot_id=identity
                if covered_days and len(tab.missing_days) < 7
                else None,
                version=TAB_VERSION,
                note=(
                    *notes,
                    f"Отмеченных дней без данных: {len(tab.missing_days)}. Неясных отметок по участкам: {sum(tab.uncertain.values())}. Часов без распределения: {tab.unallocated_hours:f} ({tab.unallocated_entries} отметок). Только итог по участкам.",
                ),
            )
            results.append(source)
            if not source.snapshot_id:
                continue
            rows.append(
                WeeklyObservation(
                    "production",
                    "timesheet_unallocated_hours",
                    tab.unallocated_hours,
                    source,
                )
            )
            reference_hours = reference.weeks.get(period.start) if reference else None
            if reference_hours:
                reference_source = self._source(
                    context,
                    "production-labor-reference",
                    period,
                    snapshot_id=reference_file.digest,
                    version="owners-labor-reference-v1",
                    note=(
                        f"{reference.source}. Только сравнение, расчёт часов и труда основан на табеле.",
                    ),
                )
                results.append(reference_source)
                for area, value in reference_hours.items():
                    dimension = DimensionRef(kind="area", id=area, label=AREAS[area])
                    rows.extend(
                        (
                            WeeklyObservation(
                                "production",
                                "timesheet_reference_hours",
                                value,
                                reference_source,
                                dimension,
                            ),
                            WeeklyObservation(
                                "production",
                                "timesheet_reference_delta",
                                tab.hours[area] - value,
                                source,
                                dimension,
                                (reference_source,),
                            ),
                        )
                    )
            rate_source = None
            if date(2026, 11, 1) <= period.start and period.end <= date(2026, 12, 31):
                rate_source = self._source(
                    context,
                    "production-labor-rate",
                    period,
                    snapshot_id=LABOR_RATE_VERSION,
                    version=LABOR_RATE_VERSION,
                    note=(
                        "Оценка прямой оплаты по ноябрьским ставкам участков из методики, стр. 6. Для декабрьских периодов используются те же ставки. Без налогов, взносов и надбавок.",
                    ),
                )
                results.append(rate_source)
            totals = [
                (area, hours, hours * MONTH_REFERENCE_RATES[area], tab.complete(area))
                for area, hours in tab.hours.items()
            ]
            totals.append(
                (
                    None,
                    sum(hours for _, hours, _, _ in totals),
                    sum(pay for _, _, pay, _ in totals),
                    all(complete for _, _, _, complete in totals),
                )
            )
            for area, hours, total_pay, complete in totals:
                dimension = (
                    DimensionRef(kind="area", id=area, label=AREAS[area])
                    if area is not None
                    else None
                )
                prefix = "" if complete else "recorded_"
                rows.append(
                    WeeklyObservation(
                        "production", prefix + "hours", hours, source, dimension
                    )
                )
                actual = output.get((period.start, area))
                per_item_prefix = (
                    ""
                    if complete and actual and actual.metric == "output_units"
                    else "recorded_"
                )
                if actual and hours > 0:
                    rows.append(
                        WeeklyObservation(
                            "production",
                            per_item_prefix + "productivity",
                            rounded(actual.value / hours),
                            source,
                            dimension,
                            (actual.source,),
                        )
                    )
                if rate_source:
                    payroll = rounded(total_pay)
                    metric = "estimated_labor" if not prefix else "recorded_labor"
                    rows.append(
                        WeeklyObservation(
                            "production",
                            metric,
                            payroll,
                            source,
                            dimension,
                            (rate_source,),
                        )
                    )
                    if actual and actual.value > 0:
                        rows.append(
                            WeeklyObservation(
                                "production",
                                per_item_prefix + "labor_per_item",
                                rounded(payroll / actual.value),
                                source,
                                dimension,
                                (rate_source, actual.source),
                            )
                        )
        return results, rows

    def _costing(self, context, products, observed, period, *, costs=None):
        key = "owner-calculator"
        file = self.workbooks.calculator
        profile_file = self.workbooks.sku_profile
        try:
            book = read_cost_book(file)
            if profile_file.body is None:
                raise ValueError("Локальная карта SKU и карточек не настроена")
            profile = CostProfile.model_validate_json(profile_file.body)
            revenues = {
                row.channel: row
                for row in observed
                if row.metric == "revenue"
                and row.dimension is None
                and row.source.period
                and row.source.period.start == period.start
            }
            values = calculate_costs(
                products[2],
                {channel: row.value for channel, row in revenues.items()},
                book,
                profile,
                period,
                comparison_for=context.periods.current,
                costs=costs,
            )
            if not values:
                raise ValueError("Нет товарных строк 1С для оценки себестоимости")
        except ValueError as exc:
            note = (
                str(exc)
                if type(exc) is ValueError
                else "Локальная карта SKU и карточек имеет неверный формат"
            )
            return [self._source(context, key, period, note=(note[:500],))], [], ()
        extended = (
            period.start < profile.valid_from or period.end > profile.valid_through
        )
        notes = [
            f"Калькулятор SHA-256 {file.digest}. Карта SKU SHA-256 {profile_file.digest} ({profile.valid_from} — {profile.valid_through}).",
            "Для того же ID и названия SKU используются согласованные базовые карточки из других каналов.",
        ]
        if extended:
            start = (
                period.start
                if period.start < profile.valid_from
                else max(period.start, profile.valid_through + timedelta(days=1))
            )
            notes.insert(
                0,
                f"Пилотная оценка за {start:%d.%m.%Y}–{period.end:%d.%m.%Y} в ценах калькулятора за {profile.valid_from:%d.%m.%Y}–{profile.valid_through:%d.%m.%Y}.",
            )
        notes.extend(
            f"{channel}: {COST_LIMITATIONS[result.reason]}; неоценённых SKU: {result.missing_count}."
            for channel, result in values.items()
            if result.reason
        )
        ref = self._source(
            context,
            key,
            period,
            snapshot_id=next(
                binding.scope_id for binding in context.bindings if binding.key == key
            ),
            version=COST_PILOT_VERSION if extended else COST_VERSION,
            note=tuple(notes),
        )
        product_ref = products[0][0]
        rows = []
        for channel, result in values.items():
            if result.reason == COST_REVENUE_MISMATCH:
                continue
            parts = (product_ref, revenues[channel].source)
            metrics = {
                "cost_covered_rows": result.direct_cost,
                "cost_revenue_coverage": result.coverage,
                "gross_margin_covered_rows": result.covered_margin,
                "margin_percent_covered_rows": result.covered_margin_percent,
                "cost": result.net_cost,
                "gross_margin": result.gross_margin,
                "margin_percent": result.margin_percent,
            }
            rows.extend(
                WeeklyObservation(channel, key, val, ref, related_sources=parts)
                for key, val in metrics.items()
                if val is not None
            )
        return [ref], rows, tuple(result.audit for result in values.values())

    async def _production(self, context, profile, profile_issue, period):
        key = "onec-assemblies"
        try:
            async with asyncio.timeout(900 if isinstance(period, MonthPeriod) else 25):
                if profile is not None:
                    try:
                        assemblies = await read_assembly_count(
                            self.onec,
                            period,
                            profile=profile,
                            allow_partial_output=True,
                        )
                    except ODataIssue as exc:
                        profile_issue = exc.code
                        assemblies = await read_assembly_count(self.onec, period)
                else:
                    assemblies = await read_assembly_count(self.onec, period)
        except (ODataIssue, TimeoutError) as exc:
            cause = exc.code if isinstance(exc, ODataIssue) else "истекло время чтения"
            source = self._source(
                context,
                key,
                period,
                note=(f"Сборки по заказам производства недоступны: {cause}.",),
            )
            return [source], []
        scope = odata_report_scope_key(self.onec)
        snapshot = hashlib.sha256(
            f"{scope}/{period.start}/{assemblies.content_id}".encode()
        ).hexdigest()
        source = self._source(
            context,
            key,
            period,
            snapshot_id=snapshot,
            version=PIECES_VERSION
            if assemblies.output is not None
            else ASSEMBLIES_VERSION,
            note=(
                "Готовые изделия из строк «Продукция» проведённых сборок, включая выпуск без заказа. Участок определён по изделию и папке. Часы берутся из табеля."
                if assemblies.output is not None
                else f"Число документов сборки по заказам. Выпуск в штуках: {profile_issue or 'профиль участков не настроен'}.",
            )
            + (
                (
                    f"Выпуск учтён частично: не подтверждены участок или штуки в {assemblies.untallied_rows} строках.",
                )
                if assemblies.untallied_rows
                else ()
            ),
        )
        rows = [
            WeeklyObservation(
                "production", "production_order_assemblies", assemblies.count, source
            )
        ]
        if assemblies.output is not None:
            metric = (
                "recorded_output_units" if assemblies.untallied_rows else "output_units"
            )
            rows.append(
                WeeklyObservation(
                    "production",
                    metric,
                    sum(assemblies.output.values()),
                    source,
                )
            )
            rows.extend(
                WeeklyObservation(
                    "production",
                    metric,
                    count,
                    source,
                    DimensionRef(kind="area", id=area, label=AREAS[area]),
                )
                for area, count in assemblies.output.items()
            )
        return [source], rows

    async def _shipments(self, context, profile, profile_issue, period):
        rules = {rule.domain: rule for rule in profile.rules} if profile else {}
        results, rows = [], []
        invoice_coverage = []
        for channel in (ChannelId.ONLINE, ChannelId.WHOLESALE, ChannelId.GOLDEN_APPLE):
            key = f"onec-{channel}"
            rule = rules.get(channel)
            issue = profile_issue or "Нет подтверждённого правила выбора контрагентов"
            if rule is not None:
                try:
                    async with asyncio.timeout(
                        1200 if isinstance(period, MonthPeriod) else 45
                    ):
                        data = await read_shipment_totals(self.onec, period, rule)
                except (ODataIssue, TimeoutError) as exc:
                    issue = (
                        exc.code
                        if isinstance(exc, ODataIssue)
                        else "Истекло время чтения накладных"
                    )
                else:
                    digest = hashlib.sha256(
                        f"{context.owner_id}/{key}/{period.start}/{rule.model_dump_json()}/{data.model_dump_json()}".encode()
                    ).hexdigest()
                    source = self._source(
                        context,
                        key,
                        period,
                        snapshot_id=digest,
                        version=SHIPMENTS_VERSION,
                        note=(
                            "Суммы проведённых расходных накладных выбранных покупателей за указанный период. Возвраты и штуки учитываются отдельными источниками.",
                        ),
                    )
                    values = {
                        "revenue": data.amount,
                        "shipment_documents": data.documents,
                        "clients": data.buyers,
                        "average_shipment": data.average_document,
                        "revenue_per_client": data.amount_per_buyer,
                        "top5_share": data.top5_share,
                    }
                    if (
                        data.invoice_ids is not None
                        and len(data.invoice_ids) == data.documents
                    ):
                        invoice_coverage.append((data.invoice_ids, data.amount, source))
                    results.append(source)
                    rows.extend(
                        WeeklyObservation(channel, metric, value, source)
                        for metric, value in values.items()
                        if value is not None
                    )
                    continue
            results.append(
                self._source(
                    context, key, period, note=(f"Накладные не включены: {issue}.",)
                )
            )
        disjoint = sum(len(ids) for ids, _, _ in invoice_coverage) == len(
            set().union(*(ids for ids, _, _ in invoice_coverage))
        )
        if disjoint:
            origins = tuple(source for _, _, source in invoice_coverage)
            origin_ids = {source.id for source in origins}
            rows = [
                replace(row, primary_revenue=True)
                if row.metric == "revenue" and row.source.id in origin_ids
                else row
                for row in rows
            ]
            if len(origins) == 3:
                rows.append(
                    WeeklyObservation(
                        "shipments",
                        "onec_shipment_revenue",
                        sum((amount for _, amount, _ in invoice_coverage), Decimal(0)),
                        origins[0],
                        related_sources=origins[1:],
                    )
                )
        return results, rows

    @staticmethod
    def _source(
        context,
        key,
        period,
        *,
        snapshot_id=None,
        version=HYBRID_VERSION,
        retrieved_at=None,
        note=(),
    ):
        binding = next(item for item in context.bindings if item.key == key)
        available = snapshot_id is not None
        if (
            available
            and period
            and key
            in {
                "retail-odata",
                "onec-online",
                "onec-wholesale",
                "onec-golden_apple",
                "onec-assemblies",
                "onec-product-lines",
            }
            and any(
                b.key == "retail-odata" and b.provider.endswith("-archive-2025")
                for b in context.bindings
            )
            and period.start.year <= 2025 <= period.end.year
        ):
            note = (
                "Архив 1С за 2025 год. Использованы непроведённые документы с пометкой удаления. Для продаж ККМ проверен статус «Пробит».",
            ) + tuple(n.replace("проведённых ", "") for n in note)
        return SourceRef(
            id=f"{key}/{period.start}",
            binding_key=key,
            owner_id=context.owner_id,
            scope_id=binding.scope_id,
            mode=binding.mode,
            origin=f"computed_from_{binding.mode}" if available else "unavailable",
            period=period,
            snapshot_id=snapshot_id,
            retrieved_at=retrieved_at or datetime.now(UTC),
            adapter_version=HYBRID_VERSION,
            methodology_version=version,
            data_status="complete" if available else "unavailable",
            limitations=note
            or (() if available else ("Источник не предоставил данные",)),
        )

    async def _retail(self, context, refresh):
        periods = context.periods
        if isinstance(periods.current, MonthPeriod):
            return await self._monthly_retail(context)
        key = "retail-odata"
        results, rows = [], []
        try:
            scope = odata_report_scope_key(self.onec)
        except ODataIssue:
            return [
                self._source(
                    context,
                    key,
                    periods.current,
                    note=("Настройки OData не заполнены.",),
                )
            ], []
        for period in (periods.current, periods.previous, periods.year_ago):
            if period is None:
                continue
            if self.onec.uses_archive(period.start, period.end):
                archive_sources, archive_rows = await self._monthly_retail(
                    context, (period,)
                )
                results.extend(archive_sources)
                rows.extend(archive_rows)
                continue
            issue = None
            week = await self.retail.ready_for_week(scope, period.start)
            if (
                week is None or (refresh and period == periods.current)
            ) and self.onec.permits_report(period.start, period.end):
                try:
                    async with asyncio.timeout(100):
                        result = await self.retail.collect(self.onec, period.start)
                    if (
                        result.report is not None
                        and result.report.audit.candidate is not None
                    ):
                        week = result.report
                    else:
                        issue = result.issue or "сверка недельного набора не прошла"
                except TimeoutError:
                    issue = "время чтения 1С истекло"
            if week is None:
                results.append(
                    self._source(
                        context,
                        key,
                        period,
                        note=(
                            f"Нет сверенного снимка OData для этой недели. {issue or 'Проверьте разрешённую неделю.'}",
                        ),
                    )
                )
                continue
            source = self._source(
                context,
                key,
                period,
                snapshot_id=week.report_id,
                retrieved_at=week.created_at,
                version=week.methodology_version,
                note=(f"Открыт архивный снимок после сбоя чтения: {issue}",)
                if issue
                else (),
            )
            results.append(source)
            rows.extend(_retail_points(source, week.audit.candidate, week.drivers))
            for store in await self.retail.get_store_evidence(week.report_id) or ():
                dimension = DimensionRef(
                    id=str(store.store_id),
                    kind="store",
                    label=store.label or "Торговая точка",
                )
                rows.extend(
                    _retail_points(source, store.candidate, store.drivers, dimension)
                )
        return results, rows

    async def _monthly_retail(self, context, periods=None):
        key = "retail-odata"
        results, rows = [], []
        for period in periods or context.periods.distinct_periods:
            if period is None:
                continue
            try:
                if not self.onec.permits_report(period.start, period.end):
                    raise ODataIssue("report_period_not_enabled")
                pieces = []
                for piece in chunks(period):
                    self.progress(
                        f"Розница 1С · {piece.start:%d.%m.%Y} — {piece.end:%d.%m.%Y}"
                    )

                    async def collect(chunk=piece):
                        return await read_odata_report_snapshot(
                            self.onec, chunk.start, chunk.end
                        )

                    pieces.append(
                        await cached(
                            self.store.path,
                            context.owner_id
                            + odata_report_scope_key(self.onec)
                            + archive_cache_key(self.onec, piece),
                            piece,
                            ODataWeekSnapshot,
                            collect,
                            refresh=self.refresh,
                        )
                    )
                candidate, stores = aggregate_retail(pieces)
            except ODataIssue as exc:
                results.append(
                    self._source(
                        context,
                        key,
                        period,
                        note=(
                            f"За {piece.start:%d.%m.%Y} — {piece.end:%d.%m.%Y} нет полной выборки чеков 1С. Сравнение за весь период исключено."
                            if exc.code == "retail_incomplete"
                            else f"Розница 1С за период недоступна: {exc.code}.",
                        ),
                    )
                )
                continue
            source = self._source(
                context,
                key,
                period,
                snapshot_id=hashlib.sha256(
                    "".join(x.model_dump_json() for x in pieces).encode()
                ).hexdigest(),
                version="onec-odata-retail-pilot-v1",
            )
            results.append(source)
            rows.extend(_retail_points(source, candidate, retail_drivers(candidate)))
            for store in stores:
                dimension = DimensionRef(
                    id=str(store.store_id),
                    kind="store",
                    label=store.label or "Торговая точка",
                )
                rows.extend(
                    _retail_points(
                        source,
                        store.candidate,
                        retail_drivers(store.candidate),
                        dimension,
                    )
                )
        return results, rows


def _retail_points(source, candidate, drivers, dimension=None):
    values = {
        "revenue": candidate.net_revenue,
        "sale_checks": candidate.sale_documents_with_included_lines,
        "units": candidate.net_quantity_including_services,
        "average_check": drivers.average_check if drivers else None,
        "items_per_check": drivers.items_per_check if drivers else None,
    }
    return [
        WeeklyObservation(
            ChannelId.RETAIL,
            key,
            value,
            source,
            dimension,
            primary_revenue=(dimension is None and key == "revenue"),
        )
        for key, value in values.items()
        if value is not None
    ]
