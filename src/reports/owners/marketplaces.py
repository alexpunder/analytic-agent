"""Явный профиль native analytics mock; он не подменяет реализацию суммой заказов."""

from datetime import datetime
from typing import Literal

import httpx

from src.integrations.marketplaces.constants import NATIVE_SOURCE_VERSION
from src.integrations.marketplaces.mock import OzonAnalyticsMock, YandexReportsMock
from src.integrations.marketplaces.models import Window
from src.integrations.marketplaces.native import (
    collect_mock_ozon_analytics,
    collect_mock_yandex_analytics,
)
from src.reports.owners.adapters import input_metric
from src.reports.owners.inputs import ChannelInput, PeriodRole
from src.reports.owners.models import ProviderResult, ReportContext
from src.reports.owners.providers import mock_binding, selected_period, source_ref


class MarketplaceAnalyticsProvider:
    def __init__(
        self, domain: Literal["ozon", "yandex"], role: PeriodRole, *, now: datetime
    ):
        if domain not in {"ozon", "yandex"}:
            raise ValueError("Неизвестный marketplace")
        self.domain, self.role, self.now = domain, role, now

    async def load(self, context: ReportContext) -> ProviderResult[ChannelInput]:
        """Получить native-подобные оперативные входы на жёстко заданном MockTransport.

        Args:
            context: Явный mock scope с привязкой ozon_analytics/yandex_analytics;
                ID фиктивного магазина передаёт runtime-профиль, не LLM.
        Returns:
            Частичный ChannelInput с точными native-строками и суммой ordered_units.
            Выручка реализации/реализованные штуки/средняя цена null: нет финансовых
            источников и сверки календарной зоны. Карты экономических событий нет;
            SKU/day аналитики нельзя выдавать за события реализации. Нет сети,
            store, ключей или запуска модели; артефакт доступен в operational_input.
        """
        key = f"{self.domain}_analytics"
        binding = mock_binding(context, key, provider=f"{self.domain}_analytics_mock")
        period = selected_period(context, self.role)
        window = Window(start=period.start, end=period.end)
        if self.domain == "ozon":
            native = await collect_mock_ozon_analytics(
                window,
                client_id=binding.scope_id,
                transport=httpx.MockTransport(OzonAnalyticsMock()),
                max_rows=min(10000, context.max_source_rows),
            )
        else:
            native = await collect_mock_yandex_analytics(
                window,
                campaign_id=int(binding.scope_id),
                transport=httpx.MockTransport(YandexReportsMock()),
                max_rows=min(10000, context.max_source_rows),
            )
        metrics = [
            input_metric(
                "orders_units",
                sum(r.ordered_units for r in native.rows),
                native_key="ordered_units" if self.domain == "ozon" else "orderItems",
                semantic_id=f"{self.domain}-native-ordered-units-v1",
            )
        ]
        for metric in ("revenue", "realized_units", "average_price"):
            metrics.append(
                input_metric(
                    metric,
                    None,
                    reason="financial_basis_and_calendar_not_verified",
                    semantic_id=f"{self.domain}-financial-definition-pending",
                )
            )
        source = source_ref(
            context,
            key,
            period,
            now=self.now,
            version=NATIVE_SOURCE_VERSION,
            status="partial",
            origin="computed_from_mock",
            snapshot_id=native.snapshot_id,
            limitations=native.limitations,
        )
        return ProviderResult[ChannelInput](
            source=source,
            data=ChannelInput(
                domain=self.domain,
                period=period,
                metrics=tuple(metrics),
                upstream_ids=(native.snapshot_id,),
                operational_input=native,
            ),
        )
