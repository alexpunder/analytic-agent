"""Минимальный протокол и общие проверки входов. Нет динамической регистрации providers."""

import json
from datetime import datetime
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from src.reports.owners.base import Contract
from src.reports.owners.constants import PROVIDER_ADAPTER_VERSION
from src.reports.owners.inputs import PeriodRole
from src.reports.owners.models import (
    DataStatus,
    DateSpan,
    Origin,
    ProviderResult,
    ReportContext,
    SourceBinding,
    SourceRef,
    WeekPeriod,
)


class Provider[T: Contract](Protocol):
    async def load(self, context: ReportContext) -> ProviderResult[T]:
        """Получить нормализованный вход в scope контекста; эффект сохранения описывает адаптер."""
        ...


def selected_period(context: ReportContext, role: PeriodRole) -> WeekPeriod:
    """Разрешить одну из трёх недель; отсутствующая годовая пара не заменяется неделей 52."""
    period = getattr(context.periods, role)
    if period is None:
        raise ValueError("Период не запрошен или ISO-пара отсутствует")
    return period


def mock_binding(
    context: ReportContext, key: str, *, provider: str | None = None
) -> SourceBinding:
    """Проверить явный mock-контекст/привязку до любого чтения или загрузки."""
    if context.mode != "mock":
        raise ValueError("Providers OR-002 работают только в mock")
    binding = next((b for b in context.bindings if b.key == key), None)
    if (
        binding is None
        or binding.mode != "mock"
        or (provider and binding.provider != provider)
    ):
        raise ValueError("Нет совместимой привязки provider")
    return binding


def source_ref(
    context: ReportContext,
    key: str,
    period: WeekPeriod | None,
    *,
    now: datetime,
    version: str,
    status: DataStatus,
    origin: Origin,
    snapshot_id: str | None,
    limitations: tuple[str, ...] = (),
    adapter_version: str = PROVIDER_ADAPTER_VERSION,
) -> SourceRef:
    """Создать scoped provenance; ID выводится из конкретного снимка и периода, не из секрета."""
    binding = mock_binding(context, key)
    identity = json.dumps(
        [
            context.owner_id,
            binding.scope_id,
            key,
            period.model_dump(mode="json") if period else None,
            snapshot_id,
            origin,
            status,
        ],
        ensure_ascii=True,
    )
    return SourceRef(
        id=str(uuid5(NAMESPACE_URL, identity)),
        binding_key=key,
        owner_id=context.owner_id,
        scope_id=binding.scope_id,
        mode="mock",
        origin=origin,
        snapshot_id=snapshot_id,
        kind="transactional" if period else "reference",
        period=DateSpan(start=period.start, end=period.end) if period else None,
        retrieved_at=now,
        adapter_version=adapter_version,
        methodology_version=version,
        data_status=status,
        limitations=limitations,
    )
