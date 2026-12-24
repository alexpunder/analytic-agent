"""Синтетический контракт для проверки валидации отчёта."""

from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.reports.owners.blueprint import build_periods
from src.reports.owners.constants import (
    METHODOLOGY_VERSION,
    SECTION_ORDER,
    SECTION_TITLES,
    TIMEZONE,
)
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    CommercialChannelsPayload,
    MarketplacesPayload,
    MethodologyPayload,
    OwnerReport,
    OwnerReportRequest,
    ProductionProductsPayload,
    ReportContext,
    RetailPayload,
    SectionResult,
    SummaryPayload,
)
from src.reports.owners.policies import ReportPolicy


def load_demo_policy():
    return ReportPolicy.model_validate(
        {
            "id": "owners-demo",
            "version": "owners-demo-policy-v1",
            "demo_only": True,
            "effective_from": "2020-01-01",
            "effective_to": None,
            "rationale": "Техническая политика для синтетики. Бизнес-правила компании не утверждены; ставки и коэффициенты не заданы.",
            "rounding": "ROUND_HALF_UP",
            "money_places": 2,
            "retail_units_basis": "net_goods",
            "include_deleted_documents": None,
            "exclude_gift_certificates": True,
            "rules": [],
        }
    )


def create_empty_report(
    request: OwnerReportRequest,
    *,
    owner_id: str,
    created_at: datetime,
    report_id: str | None = None,
    policy: ReportPolicy | None = None,
) -> OwnerReport:
    """Создать mock-blueprint всех разделов с null/пустыми наборами, без выдуманных чисел.

    Args:
        request: Явная завершённая неделя, сравнения и demo-сценарий.
        owner_id: Владелец из runtime, не из аргументов LLM.
        created_at: Время с часовым поясом; по нему определяется завершённость недели.
        report_id: Необязательный заранее выделенный ID; иначе новый UUID.
        policy: Версионируемая demo-политика; по умолчанию встроенная без ставок.

    Returns:
        Не сохранённый pending/unavailable OwnerReport. Все семь payload существуют,
        данные не получены, каждый раздел имеет причину. Никаких API/LLM-вызовов.

    Raises:
        ValueError: Некорректные даты, naive-время или попытка применить live-политику.
    """
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("created_at требует часовой пояс")
    policy = policy or load_demo_policy()
    if not policy.demo_only:
        raise ValueError("Пустой mock-шаблон требует demo-политику")
    periods = build_periods(
        request, as_of=created_at.astimezone(ZoneInfo(TIMEZONE)).date()
    )
    payloads = (
        SummaryPayload(),
        ChannelEconomicsPayload(),
        RetailPayload(),
        MarketplacesPayload(),
        CommercialChannelsPayload(),
        ProductionProductsPayload(),
        MethodologyPayload(),
    )
    sections = tuple(
        SectionResult(
            id=id,
            title=SECTION_TITLES[id],
            payload=payload,
            limitations=(
                "Данные ещё не загружены; это пустой демонстрационный шаблон",
            ),
        )
        for id, payload in zip(SECTION_ORDER, payloads, strict=True)
    )
    return OwnerReport(
        id=report_id if report_id is not None else str(uuid4()),
        created_at=created_at,
        context=ReportContext(
            owner_id=owner_id,
            request=request,
            periods=periods,
            mode="mock",
            policy=policy,
            methodology_version=METHODOLOGY_VERSION,
        ),
        sections=sections,
    )
