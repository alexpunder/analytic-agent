"""Набор разрешённых управленческих действий. Не обладает правом их исполнения."""

from itertools import product
from typing import Literal

from pydantic import Field

from src.analytics.business_state import Amount
from src.analytics.linked import DecisionPolicy, ScenarioDefinition
from src.reports.owners.base import Contract, Exact


class OptimizationRequest(Contract):
    scenario: ScenarioDefinition
    goal: Literal["tradeoffs", "margin", "shortage", "stock"] = "tradeoffs"
    min_margin: Exact | None = None
    max_shortage: Amount | None = None
    max_inventory: Amount | None = None
    purchase_budget: Amount | None = None
    # Условные тарифы на всё предприятие. Рубли за штуку при отправке,
    # за штуку остатка на конец недели и за разовое ускорение всех закупок.
    transfer_rate: Amount | None = None
    holding_rate: Amount | None = None
    expedite_cost: Amount | None = None
    allow_expedite: bool = False
    seed: int = Field(default=17, ge=0, lt=2**63)
    limit: int = Field(default=48, ge=2, le=500)
    seconds: int = Field(default=600, ge=1, le=600)


def candidates(request):
    """Перечислить прозрачные варианты выпуска и распределения при общих условиях."""
    advance = (
        (0, min(request.scenario.delivery_delay, 7))
        if request.allow_expedite
        and request.expedite_cost is not None
        and request.scenario.delivery_delay
        else (0,)
    )
    for allocation, output, reserve, days in product(
        ("baseline", "adapt", "margin", "proportional"),
        (0, -20, 20, -50, 50),
        (0, 1, 2),
        advance,
    ):
        yield DecisionPolicy(
            allocation=allocation,
            output_pct=output,
            reserve_weeks=reserve,
            advance_days=days,
        )


def reject_action(policy, request):
    """Проверить бюджет новых покупок и допустимость предложения срочной поставки."""
    if policy.advance_days and (
        not request.allow_expedite
        or policy.advance_days > request.scenario.delivery_delay
    ):
        return "Не предусмотрено ускорение на такой срок"
    if policy.advance_days and request.expedite_cost is None:
        return "Не указана стоимость ускорения"
    if (
        request.purchase_budget is not None
        and (policy.purchase_spend or 0) > request.purchase_budget
    ):
        return "Превышен бюджет дополнительных закупок"
    return None


def reject_outcome(result, request):
    """Обязательные требования действуют и при неопределённой марже."""
    margin = result.total("margin")
    if request.min_margin is not None and (
        margin is None or margin < request.min_margin
    ):
        return "Порог маржи не подтверждён"
    if (
        request.max_shortage is not None
        and result.total("shortage") > request.max_shortage
    ):
        return "Превышен допустимый дефицит"
    if (
        request.max_inventory is not None
        and result.average_inventory > request.max_inventory
    ):
        return "Превышен средний запас"
    return None
