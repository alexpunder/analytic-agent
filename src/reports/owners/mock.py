"""Согласованный demo-набор OR-002. Это получение входов, не сборка разделов отчёта."""

import asyncio
import hashlib
from datetime import datetime
from importlib.resources import files
from typing import Literal

from pydantic import Field

from src.integrations.marketplaces.native import NativeSourceError
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.client import OneCError
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.client import WBError
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners.adapters import (
    OneCChannelProvider,
    RetailProvider,
    WBProvider,
    input_metric,
    product_rows,
)
from src.reports.owners.base import ID, Contract, Date, Exact
from src.reports.owners.constants import (
    PROVIDER_ADAPTER_VERSION,
    ChannelId,
    DemoScenario,
)
from src.reports.owners.inputs import (
    ChannelCost,
    ChannelInput,
    ComparisonChannels,
    CostInput,
    DemoInputs,
    Domain,
    EconomicCoverage,
    EntityInput,
    EventLink,
    ExpenseInput,
    LaborInput,
    LaborRow,
    PeriodRole,
    SkuMapInput,
)
from src.reports.owners.marketplaces import MarketplaceAnalyticsProvider
from src.reports.owners.models import (
    DimensionRef,
    ProviderResult,
    ReportContext,
    SourceBinding,
)
from src.reports.owners.policies import load_demo_policy
from src.reports.owners.providers import mock_binding, selected_period, source_ref


class StubSpec(Contract):
    metrics: dict[ID, Exact | None] = Field(max_length=32)
    products: dict[ID, Exact] = Field(default_factory=dict, max_length=10000)
    buyers: dict[ID, Exact] = Field(default_factory=dict, max_length=10000)
    areas: dict[ID, Exact] = Field(default_factory=dict, max_length=100)
    expenses: tuple[ExpenseInput, ...] = Field(default=(), max_length=1000)


class DemoFixture(Contract):
    version: ID
    anchor: Date
    coverage_version: ID
    expected_channels: tuple[ChannelId, ...]
    comparable_channels: ComparisonChannels
    event_map: dict[Domain, dict[ID, ID]] = Field(max_length=8)
    stubs: dict[Domain, dict[PeriodRole, StubSpec]] = Field(max_length=8)
    costs: dict[PeriodRole, dict[ChannelId, Exact]] = Field(max_length=3)
    labor: dict[PeriodRole, tuple[LaborRow, ...]] = Field(max_length=3)
    sku_map: SkuMapInput


def load_fixture() -> DemoFixture:
    """Прочитать только встроенный JSON и проверить точные числа; сети/сохранения нет."""
    return DemoFixture.model_validate_json(
        files("src.reports.owners")
        .joinpath("assets/demo_inputs.json")
        .read_text(encoding="utf-8")
    )


class StubProvider[T: Contract]:
    """Явный нормализованный stub. Он не имитирует неизвестные объекты/REST-ответы УНФ."""

    def __init__(
        self,
        key: str,
        role: PeriodRole | None,
        data: T | None,
        *,
        now: datetime,
        version: str,
        status: Literal["complete", "partial", "unavailable"] = "complete",
    ):
        self.key, self.role, self.data = key, role, data
        self.now, self.version, self.status = now, version, status

    async def load(self, context: ReportContext) -> ProviderResult[T]:
        """Вернуть подготовленные данные с отдельной версией и происхождением synthetic_stub.

        Args:
            context: Явный mock-контекст с binding этого stub; никакой live-подмены.
        Returns:
            Типизированный результат с воспроизводимым content ID и временем получения.
            При unavailable data=None и причина обязательна. Нет SQLite/сети/LLM.
        """
        mock_binding(context, self.key, provider="owners_stub")
        period = selected_period(context, self.role) if self.role else None
        if (
            self.data is not None
            and hasattr(self.data, "period")
            and self.data.period != period
        ):
            raise ValueError("Stub содержит данные другого периода")
        body = self.data.model_dump_json() if self.data else "unavailable"
        digest = hashlib.sha256(
            f"{self.version}/{body}/{context.request.demo_scenario}/{period}".encode()
        ).hexdigest()
        source = source_ref(
            context,
            self.key,
            period,
            now=self.now,
            version=self.version,
            adapter_version=self.version,
            status=self.status,
            origin="unavailable" if self.status == "unavailable" else "synthetic_stub",
            snapshot_id=digest if self.data else None,
            limitations=(
                "Нормализованный синтетический stub; не результат подключения/расчёта источника",
            ),
        )
        return ProviderResult[T](source=source, data=self.data)


def bind_demo_sources(
    context: ReportContext,
    *,
    wb: WBWeeklySummaryService,
    retail: RetailService,
    channels: ChannelService,
    marketplace_profile: Literal[
        "normalized_stub", "native_analytics_mock"
    ] = "normalized_stub",
) -> ReportContext:
    """Зафиксировать явные runtime-привязки; не переопределять уже заданный scope.

    Источники должны быть включены в mock заранее. Настройки из окружения здесь
    не создаются и не меняются. Токен/адрес не попадают в контекст или provenance.
    """
    if (
        context.mode != "mock"
        or wb.source.settings.mode != "mock"
        or retail.settings.mode != "mock"
        or channels.settings.mode != "mock"
    ):
        raise ValueError("Demo не переключает live-источники в mock")
    if not all(
        (wb.source.settings.enabled, retail.settings.enabled, channels.settings.enabled)
    ):
        raise ValueError("Для demo источники должны быть явно включены")
    if (
        retail.store.scope != channels.store.scope
        or retail.store.scope[0] != context.owner_id
        or wb.source.store.owner_id != context.owner_id
    ):
        raise ValueError("Владельцы/базы сервисов не совпадают")
    bindings = [
        SourceBinding(
            key="wb",
            provider="wb_weekly",
            scope_id=wb.source.settings.account_id,
            mode="mock",
            domain="wb",
        ),
        SourceBinding(
            key="retail",
            provider="onec_retail",
            scope_id=retail.settings.database_id,
            mode="mock",
            domain="retail",
        ),
    ]
    for domain in ("online", "wholesale", "golden_apple", "production"):
        bindings.append(
            SourceBinding(
                key=domain,
                provider="onec_channels",
                scope_id=channels.settings.database_id,
                mode="mock",
                domain=domain,
            )
        )
    for domain in (
        "online",
        "wholesale",
        "golden_apple",
        "production",
        "wb",
        "ozon",
        "yandex",
        "lamoda",
    ):
        bindings.append(DemoChannelStub.binding_for(domain))
    for key in ("costs", "labor", "sku_map"):
        bindings.append(
            SourceBinding(
                key=key,
                provider="owners_stub",
                scope_id="owners-demo-fixture",
                mode="mock",
            )
        )
    if marketplace_profile == "native_analytics_mock":
        for domain, scope in (("ozon", "mock-ozon-client"), ("yandex", "4242")):
            bindings.append(
                SourceBinding(
                    key=f"{domain}_analytics",
                    provider="ozon_native_mock"
                    if domain == "ozon"
                    else "yandex_analytics_mock",
                    scope_id=scope,
                    mode="mock",
                    domain=domain,
                )
            )
    elif marketplace_profile != "normalized_stub":
        raise ValueError("Неизвестный профиль marketplaces")
    if context.bindings and context.bindings != tuple(bindings):
        raise ValueError("Контекст уже содержит другие привязки")
    return ReportContext.model_validate(
        context.model_dump() | {"bindings": tuple(bindings)}
    )


def _stub_channel(
    fixture: DemoFixture, context: ReportContext, domain: Domain, role: PeriodRole
) -> ChannelInput:
    spec = fixture.stubs[domain][role]
    entities = [
        EntityInput(
            entity=DimensionRef(kind="buyer", id=key, label=key),
            metrics=(input_metric("revenue", value),),
        )
        for key, value in spec.buyers.items()
    ]
    entities.extend(
        EntityInput(
            entity=DimensionRef(kind="area", id=key, label=key),
            metrics=(input_metric("output_units", value),),
        )
        for key, value in spec.areas.items()
    )
    return ChannelInput(
        domain=domain,
        period=selected_period(context, role),
        metrics=tuple(input_metric(key, value) for key, value in spec.metrics.items()),
        products=product_rows(spec.products),
        entities=tuple(entities),
        native_event_ids=tuple(fixture.event_map.get(domain, {})),
        expenses=spec.expenses,
    )


class DemoChannelStub:
    """Привязка и получение одного нормализованного demo-входа канала."""

    def __init__(
        self, fixture: DemoFixture, domain: Domain, role: PeriodRole, *, now: datetime
    ):
        self.fixture, self.domain, self.role, self.now = fixture, domain, role, now

    @staticmethod
    def binding_for(domain: Domain) -> SourceBinding:
        """Объявить scope и стабильный ключ до загрузки канала."""
        return SourceBinding(
            key=f"{domain}_stub",
            provider="owners_stub",
            scope_id="owners-demo-fixture",
            mode="mock",
            domain=domain,
        )

    async def load(self, context: ReportContext) -> ProviderResult[ChannelInput]:
        """Вернуть синтетический вход для своей недели или явную недоступность."""
        spec = self.fixture.stubs.get(self.domain, {}).get(self.role)
        data = (
            _stub_channel(self.fixture, context, self.domain, self.role)
            if spec
            else None
        )
        return await StubProvider[ChannelInput](
            self.binding_for(self.domain).key,
            self.role,
            data,
            now=self.now,
            version=self.fixture.version,
            status="complete" if data else "unavailable",
        ).load(context)


def _coverage(fixture: DemoFixture, data: ChannelInput) -> ChannelInput:
    if data.domain == "production":
        return data
    declared = fixture.event_map[data.domain]
    if not set(data.native_event_ids) <= declared.keys():
        raise ValueError("Native-событие отсутствует в явной demo-карте")
    # Имена канонических событий заданы в JSON независимо от namespace API/UUID.
    coverage = EconomicCoverage(
        version=fixture.coverage_version,
        events=tuple(
            EventLink(
                native_id=native, canonical_id=f"{data.period.start}:{declared[native]}"
            )
            for native in data.native_event_ids
        ),
    )
    return ChannelInput.model_validate(data.model_dump() | {"coverage": coverage})


async def load_demo_inputs(
    context: ReportContext,
    *,
    wb: WBWeeklySummaryService,
    retail: RetailService,
    channels: ChannelService,
    now: datetime,
    marketplace_profile: Literal[
        "normalized_stub", "native_analytics_mock"
    ] = "normalized_stub",
) -> DemoInputs:
    """Получить выбранные входы трёх недель для семи разделов, без агента и отчётного store.

    Args:
        context: Запрос недели 2026-11-30; иной anchor пока не поддержан fixture.
        wb: Включённый mock WB-сервис с локальным store.
        retail: Включённая mock-розница того же владельца.
        channels: Mock-каналы той же базы, что retail; используются полные входы.
        now: Время с поясом для provenance stub; не время обновления реальных данных.
        marketplace_profile: normalized_stub — полный синтетический экран; native_analytics_mock
            — отдельная проекция оперативных Ozon/ЯМ с неизвестными финансовыми KPI.

    Returns:
        DemoInputs с явными связями и полным/неполным/unavailable результатом каждого
        входа. Существующие сервисы сохраняют свои страницы/снимки. Stub-результаты
        сохраняет сервис OR-004. Lamoda всегда unavailable недельно.
        Нет сборки разделов, расчёта общей прибыли, UI или вызова модели.

    Raises:
        ValueError: Неподдержанная неделя, чужой scope, выключенный/live источник,
            недействительная fixture или превышение строк. Таймаут ограничивает весь сбор.
    """
    fixture = load_fixture()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now требует часовой пояс")
    if context.periods.current.start != fixture.anchor:
        raise ValueError("Полный demo-набор поддерживает только неделю 2026-11-30")
    if context.policy != load_demo_policy():
        raise ValueError("Для набора OR-002 поддержана только встроенная demo-политика")
    if (
        marketplace_profile == "native_analytics_mock"
        and context.request.demo_scenario != DemoScenario.FULL
    ):
        raise ValueError(
            "Native-профиль пока поддержан только для full_demo; ошибки его транспортов тестируются отдельно"
        )
    context = bind_demo_sources(
        context,
        wb=wb,
        retail=retail,
        channels=channels,
        marketplace_profile=marketplace_profile,
    )
    roles: tuple[PeriodRole, ...] = (
        ("current", "previous", "year_ago")
        if context.periods.year_ago
        else ("current", "previous")
    )
    selected = []
    costs = []
    labor = []
    async with asyncio.timeout(context.timeout_seconds):
        for role in roles:
            period = selected_period(context, role)
            for domain in (*fixture.expected_channels, "production", "lamoda"):
                key = domain
                if (
                    domain in {"ozon", "yandex"}
                    and marketplace_profile == "native_analytics_mock"
                ):
                    key = f"{domain}_analytics"
                    provider = MarketplaceAnalyticsProvider(domain, role, now=now)
                elif domain == "retail":
                    provider = RetailProvider(retail, role)
                elif domain == "wb":
                    provider = WBProvider(wb, role)
                elif domain in {"online", "wholesale", "golden_apple", "production"}:
                    provider = OneCChannelProvider(channels, domain, role)
                else:
                    provider = None
                try:
                    result = await provider.load(context) if provider else None
                    # История из fixture допустима только для явно объявленных периодов.
                    if result is None or (
                        result.data is None
                        and role != "current"
                        and role in fixture.stubs.get(domain, {})
                    ):
                        key = DemoChannelStub.binding_for(domain).key
                        result = await DemoChannelStub(
                            fixture, domain, role, now=now
                        ).load(context)
                except (NativeSourceError, OneCError, WBError):
                    selected.append(
                        ProviderResult[ChannelInput](
                            source=source_ref(
                                context,
                                key,
                                period,
                                now=now,
                                version=PROVIDER_ADAPTER_VERSION,
                                status="unavailable",
                                origin="unavailable",
                                snapshot_id=None,
                                limitations=("Источник не завершил загрузку",),
                            )
                        )
                    )
                    continue
                if result.data:
                    data = (
                        _coverage(fixture, result.data)
                        if result.data.operational_input is None
                        else result.data
                    )
                    result = ProviderResult[ChannelInput](
                        source=result.source, data=data
                    )
                    scenario = context.request.demo_scenario
                    if (
                        scenario == DemoScenario.PARTIAL
                        and domain == "online"
                        and role == "current"
                    ):
                        doc = data.model_dump()
                        doc.update(
                            metrics=tuple(
                                input_metric(
                                    m.key, None, reason="synthetic_partial_source"
                                )
                                for m in data.metrics
                            ),
                            products=(),
                            entities=(),
                        )
                        data = ChannelInput.model_validate(doc)
                        result = await StubProvider[ChannelInput](
                            "online_stub",
                            role,
                            data,
                            now=now,
                            version=fixture.version,
                            status="partial",
                        ).load(context)
                    elif (
                        scenario == DemoScenario.ZERO_BASE
                        and domain == "ozon"
                        and role == "previous"
                    ):
                        data = ChannelInput(
                            domain=domain,
                            period=period,
                            coverage=EconomicCoverage(
                                version=fixture.coverage_version, events=()
                            ),
                            metrics=tuple(
                                input_metric(
                                    m.key,
                                    None if m.key == "average_price" else 0,
                                    reason="zero_denominator"
                                    if m.key == "average_price"
                                    else None,
                                    status="undefined"
                                    if m.key == "average_price"
                                    else "available",
                                )
                                for m in data.metrics
                            ),
                        )
                        result = await StubProvider[ChannelInput](
                            "ozon_stub", role, data, now=now, version=fixture.version
                        ).load(context)
                    elif (
                        scenario == DemoScenario.INCOMPATIBLE
                        and domain == "yandex"
                        and role == "current"
                    ):
                        doc = data.model_dump()
                        doc["metrics"] = tuple(
                            type(m).model_validate(
                                m.model_dump()
                                | {
                                    "semantic_id": "demo-gross-before-discount-incompatible-v1"
                                }
                            )
                            if m.key == "revenue"
                            else m
                            for m in data.metrics
                        )
                        result = await StubProvider[ChannelInput](
                            "yandex_stub",
                            role,
                            ChannelInput.model_validate(doc),
                            now=now,
                            version=fixture.version,
                        ).load(context)
                selected.append(result)
            cost_rows = []
            for result in selected:
                data = result.data
                if (
                    data
                    and data.period == period
                    and data.domain in fixture.costs[role]
                    and data.coverage
                ):
                    cost = fixture.costs[role][data.domain]
                    if (
                        context.request.demo_scenario == DemoScenario.ZERO_BASE
                        and data.domain == "ozon"
                        and role == "previous"
                    ):
                        cost = 0
                    cost_rows.append(
                        ChannelCost(
                            domain=data.domain,
                            cost=cost,
                            currency="RUB",
                            basis_id="synthetic-channel-cost-v1",
                            economic_event_ids=tuple(
                                e.canonical_id for e in data.coverage.events
                            ),
                        )
                    )
            cost_data = CostInput(period=period, rows=tuple(cost_rows))
            missing = (
                context.request.demo_scenario == DemoScenario.MISSING_SOURCE
                and role == "current"
            )
            costs.append(
                await StubProvider[CostInput](
                    "costs",
                    role,
                    None if missing else cost_data,
                    now=now,
                    version=fixture.version,
                    status="unavailable"
                    if missing
                    else "complete"
                    if {r.domain for r in cost_rows} == set(fixture.expected_channels)
                    else "partial",
                ).load(context)
            )
            labor.append(
                await StubProvider[LaborInput](
                    "labor",
                    role,
                    LaborInput(period=period, rows=fixture.labor[role]),
                    now=now,
                    version=fixture.version,
                ).load(context)
            )
        sku = await StubProvider[SkuMapInput](
            "sku_map", None, fixture.sku_map, now=now, version=fixture.version
        ).load(context)
    count = sum(
        len(r.data.products)
        + len(r.data.entities)
        + len(r.data.native_event_ids)
        + (len(r.data.operational_input.rows) if r.data.operational_input else 0)
        + (len(r.data.financial_input.accruals) if r.data.financial_input else 0)
        for r in selected
        if r.data
    )
    if count > context.max_source_rows:
        raise ValueError("Суммарный нормализованный набор превышает бюджет строк")
    return DemoInputs(
        context=context,
        channels=tuple(selected),
        costs=tuple(costs),
        labor=tuple(labor),
        sku_map=sku,
        expected_channels=fixture.expected_channels,
        comparable_channels=ComparisonChannels(
            previous=fixture.comparable_channels.previous,
            year_ago=fixture.comparable_channels.year_ago
            if context.periods.year_ago
            else None,
        ),
    )
