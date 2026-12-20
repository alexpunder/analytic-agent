"""Прямые обёртки внутренних mock-сервисов; никаких HTTP/MCP-вызовов к самому приложению."""

import json
from contextlib import aclosing
from datetime import datetime, timedelta
from decimal import Decimal

from src.analytics.onec_production import ProductionSource, calculate_production
from src.analytics.onec_shipments import ShipmentSource, calculate_shipments
from src.analytics.wb_weekly import MOSCOW
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners.constants import (
    DEMO_REVENUE_SEMANTICS,
    METRIC_SPECS,
    MONETARY_UNITS,
)
from src.reports.owners.inputs import (
    ChannelInput,
    EntityInput,
    ExpenseInput,
    InputMetric,
    PeriodRole,
    ProductRevenue,
)
from src.reports.owners.models import DimensionRef, ProviderResult, ReportContext
from src.reports.owners.providers import mock_binding, selected_period, source_ref


def input_metric(
    key: str,
    value: Decimal | int | None,
    *,
    native_key: str | None = None,
    reason: str | None = None,
    semantic_id: str | None = None,
    status: str | None = None,
) -> InputMetric:
    """Перенести готовое число без пересчёта; отсутствие остаётся null с причиной."""
    unit = METRIC_SPECS[key][1]
    return InputMetric(
        key=key,
        native_key=native_key or key,
        semantic_id=semantic_id
        or (DEMO_REVENUE_SEMANTICS if key == "revenue" else f"demo-{key}-v1"),
        unit=unit,
        currency="RUB" if unit in MONETARY_UNITS else None,
        value=value,
        status=status or ("available" if value is not None else "unavailable"),
        reason=reason
        or ("missing_external_input_or_undefined_ratio" if value is None else None),
    )


def product_rows(products: dict[str, Decimal]) -> tuple[ProductRevenue, ...]:
    """Сохранить полные goods-вклады в устойчивом порядке по ID, без усечения до топа."""
    return tuple(
        ProductRevenue(product_id=key, revenue=value, currency="RUB")
        for key, value in sorted(products.items())
    )


class RetailProvider:
    def __init__(self, service: RetailService, role: PeriodRole):
        self.service, self.role = service, role

    async def load(self, context: ReportContext) -> ProviderResult[ChannelInput]:
        """Собрать и сохранить mock-розницу существующим сервисом, вернуть полный вход недели.

        Args:
            context: Явный mock scope и периоды; binding retail должен совпадать с базой сервиса.
        Returns:
            ProviderResult с собственным dataset ID, полными goods/магазинами и null
            для внешних затрат. История вне покрытия — unavailable, не нулевые продажи.
            Новые источники/расчёт сохраняются прежним RetailService; LLM/REST нет.
        """
        binding = mock_binding(context, "retail", provider="onec_retail")
        if (
            self.service.store.scope != (context.owner_id, binding.scope_id, "mock")
            or not self.service.settings.enabled
        ):
            raise ValueError("Сервис розницы вне scope либо выключен")
        period = selected_period(context, self.role)
        summary = await self.service.collect(period.start)
        week = summary.current
        dataset = await self.service.get_source(week.source_id)
        if len(dataset.lines) > context.max_source_rows:
            raise ValueError("Превышен бюджет строк розницы")
        source = source_ref(
            context,
            "retail",
            period,
            now=dataset.retrieved_at,
            version=week.methodology_version,
            status=week.status,
            origin="unavailable"
            if week.status == "unavailable"
            else "computed_from_mock",
            snapshot_id=week.source_id,
            limitations=tuple(week.warnings)
            or ("Синтетическая розница; бизнес-правила не приняты",),
        )
        if source.data_status == "unavailable":
            return ProviderResult[ChannelInput](source=source)

        def metrics(points):
            return tuple(
                input_metric(key, point.value, reason=point.reason)
                for key, point in points.items()
                if key in METRIC_SPECS
            )

        data = ChannelInput(
            domain="retail",
            period=period,
            metrics=metrics(week.metrics),
            entities=tuple(
                EntityInput(
                    entity=DimensionRef(kind="store", id=key, label=key),
                    metrics=metrics(points),
                )
                for key, points in sorted(week.stores.items())
            ),
            products=product_rows(week.products),
            active_store_ids=week.active_store_ids,
            upstream_ids=(summary.calculation_id, dataset.dataset_id),
            native_event_ids=tuple(
                row.line_id
                for row in dataset.lines
                if row.posted
                and row.category != "gift_certificate"
                and (not row.deletion_mark or week.policy.include_deleted)
            ),
        )
        return ProviderResult[ChannelInput](source=source, data=data)


class OneCChannelProvider:
    def __init__(self, service: ChannelService, domain: str, role: PeriodRole):
        if domain not in {"online", "wholesale", "golden_apple", "production"}:
            raise ValueError("Неподдержанный канал 1С")
        self.service, self.domain, self.role = service, domain, role

    async def load(self, context: ReportContext) -> ProviderResult[ChannelInput]:
        """Получить полный нормализованный mock-вход канала и переиспользовать прежний расчёт.

        Args:
            context: Scope и неделя; service должен быть явно включён в mock.
        Returns:
            Сохранённый снимок и полный goods/клиентский разрез до top-N; у выпуска
            только подтверждённый выпуск по участкам. Табель/ставки не выдумываются.
            Сервис сохраняет исходный mock-снимок; повторный расчёт чистый, сети/LLM нет.
        """
        binding = mock_binding(context, self.domain, provider="onec_channels")
        if (
            self.service.store.scope != (context.owner_id, binding.scope_id, "mock")
            or not self.service.settings.enabled
        ):
            raise ValueError("Сервис канала вне scope либо выключен")
        period = selected_period(context, self.role)
        result = await self.service.collect(self.domain, period.start)
        inputs = await self.service.get_inputs(result.snapshot_id)
        if inputs is None:
            raise ValueError("Снимок входов исчез")
        raw, policy = inputs
        if len(raw.lines) > context.max_source_rows:
            raise ValueError("Превышен бюджет строк канала")
        calc = (
            calculate_production
            if isinstance(raw, ProductionSource)
            else calculate_shipments
        )
        full = calc(raw, policy, period.start, as_of=period.end + timedelta(days=1))
        source = source_ref(
            context,
            self.domain,
            period,
            now=result.retrieved_at,
            version=result.methodology_version,
            status=full["status"],
            origin="unavailable"
            if full["status"] == "unavailable"
            else "computed_from_mock",
            snapshot_id=result.snapshot_id,
            limitations=tuple(result.warnings),
        )
        if source.data_status == "unavailable":
            return ProviderResult[ChannelInput](source=source)
        aliases = {"unique_clients": "clients"}
        metrics = tuple(
            input_metric(aliases.get(key, key), value, native_key=key)
            for key, value in full["metrics"].items()
            if aliases.get(key, key) in METRIC_SPECS
        )
        entities = []
        for area, values in full.get("areas", {}).items():
            entities.append(
                EntityInput(
                    entity=DimensionRef(kind="area", id=area, label=area),
                    metrics=tuple(
                        input_metric(key, value)
                        for key, value in values.items()
                        if key in METRIC_SPECS
                    ),
                )
            )
        for buyer, value in full.get("customers", {}).items():
            entities.append(
                EntityInput(
                    entity=DimensionRef(kind="buyer", id=buyer, label=buyer),
                    metrics=(input_metric("revenue", value),),
                )
            )
        return ProviderResult[ChannelInput](
            source=source,
            data=ChannelInput(
                domain=self.domain,
                period=period,
                metrics=metrics,
                entities=tuple(entities),
                products=product_rows(full.get("products", {})),
                upstream_ids=(result.snapshot_id, result.source_id),
                native_event_ids=tuple(
                    row.line_id
                    for row in raw.lines
                    if isinstance(raw, ShipmentSource)
                    and row.posted
                    and row.category != "gift_certificate"
                    and row.organization_id in policy.organization_ids
                    and row.buyer_id in policy.buyer_ids
                    and row.buyer_id not in policy.excluded_buyer_ids
                    and (not row.deletion_mark or policy.include_deleted)
                ),
            ),
        )


class WBProvider:
    def __init__(self, service: WBWeeklySummaryService, role: PeriodRole):
        self.service, self.role = service, role

    async def load(self, context: ReportContext) -> ProviderResult[ChannelInput]:
        """Использовать существующий WB mock-транспорт/методику и сохранить страницы через WBService.

        Args:
            context: Явный mock scope; настройка WB обязана совпадать с owner/account.
        Returns:
            RUB-метрики одной недели с исходными run ID. Другую валюту не конвертирует.
            Доступная история ограничена исходной fixture; нет обхода ограничений API,
            вызова агента или интерпретации Markdown. Загрузка/SQLite — прежний сервис.
        """
        binding = mock_binding(context, "wb", provider="wb_weekly")
        service = self.service.source
        if (
            (
                service.store.owner_id,
                service.store.account_id,
                service.settings.mode,
            )
            != (
                context.owner_id,
                binding.scope_id,
                "mock",
            )
            or not service.settings.enabled
            or service.settings.account_id != service.store.account_id
        ):
            raise ValueError("Сервис WB вне scope либо выключен")
        period = selected_period(context, self.role)
        summary = await self.service.collect(period.start)
        week = summary.current
        source = source_ref(
            context,
            "wb",
            period,
            now=next(
                (
                    s.retrieved_at
                    for s in week.sources
                    if s.kind == "finance" and s.retrieved_at
                ),
                summary.calculated_at,
            ),
            version=week.methodology_version,
            status=week.status,
            origin="unavailable"
            if week.status == "unavailable"
            else "computed_from_mock",
            snapshot_id=next(
                (s.run_id for s in week.sources if s.kind == "finance" and s.run_id),
                None,
            ),
            limitations=tuple(
                dict.fromkeys(
                    [*(s.reason for s in week.sources if s.reason), *week.warnings]
                )
            )[:30]
            or ("Прямой WB mock API; не RASK и не полный P&L",),
        )
        if source.data_status == "unavailable":
            return ProviderResult[ChannelInput](source=source)
        finance = week.finance.get("RUB", {})
        mapping = {
            "revenue_before_spp": "revenue",
            "net_realized_units": "realized_units",
            "average_realized_price": "average_price",
        }
        metrics = []
        for native, key in mapping.items():
            point = finance.get(native)
            value = point.value if point and point.status == "available" else None
            metrics.append(
                input_metric(
                    key,
                    value,
                    native_key=native,
                    reason=point.reason if point else "no_RUB_finance",
                )
            )
        point = week.operational.get("orders_units")
        metrics.append(
            input_metric(
                "orders_units",
                point.value if point and point.status == "available" else None,
                reason=point.reason if point else "no_orders",
            )
        )
        expenses = tuple(
            ExpenseInput(
                group=group,
                kind=key,
                currency=currency,
                value=point.value if point.status == "available" else None,
                status=point.status,
                reason=point.reason,
            )
            for currency, groups in week.expense_groups.items()
            for group, values in groups.items()
            for key, point in values.items()
        )
        events = []
        finance_run = next(
            (s.run_id for s in week.sources if s.kind == "finance"), None
        )
        if finance_run:
            async with aclosing(service.store.iter_pages(finance_run)) as pages:
                count = 0
                async for _, body in pages:
                    rows = json.loads(body, parse_float=Decimal)
                    count += len(rows)
                    if count > context.max_source_rows:
                        raise ValueError("Превышен бюджет строк WB finance")
                    for row in rows:
                        day = (
                            datetime.fromisoformat(row["rrDate"])
                            .astimezone(MOSCOW)
                            .date()
                        )
                        if period.start <= day <= period.end:
                            events.append(str(row["rrdId"]))
        return ProviderResult[ChannelInput](
            source=source,
            data=ChannelInput(
                domain="wb",
                period=period,
                metrics=tuple(metrics),
                upstream_ids=tuple(s.run_id for s in week.sources if s.run_id),
                native_event_ids=tuple(sorted(set(events))),
                expenses=expenses,
            ),
        )
