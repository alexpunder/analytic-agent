"""Версионируемые политики с периодом действия; значения не исполняются как код."""

from datetime import date
from importlib.resources import files
from typing import Literal

from pydantic import Field, StrictBool, StrictInt, model_validator

from src.reports.owners.base import (
    ID,
    Contract,
    Currency,
    Date,
    Exact,
    Text,
    require_unique,
)
from src.reports.owners.constants import MONETARY_UNITS, Unit


class EffectiveRule(Contract):
    """Явное значение для конкретной базы, цели и диапазона дат (включительно)."""

    id: ID
    target: ID
    source_basis: ID
    value: Exact = Field(ge=0)
    unit: Unit
    currency: Currency | None = None
    effective_from: Date
    effective_to: Date | None = None
    rationale: Text

    @model_validator(mode="after")
    def consistent(self):
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("Неверный период правила")
        if (self.unit in MONETARY_UNITS) != (self.currency is not None):
            raise ValueError("Валюта нужна только денежному правилу")
        return self


class ReportPolicy(Contract):
    id: ID
    version: ID
    demo_only: StrictBool = True
    effective_from: Date
    effective_to: Date | None = None
    rationale: Text
    rounding: Literal["ROUND_HALF_UP"] = "ROUND_HALF_UP"
    money_places: StrictInt = Field(default=2, ge=0, le=4)
    retail_units_basis: Literal["net_goods", "sales_goods"] = "net_goods"
    include_deleted_documents: StrictBool | None = None
    exclude_gift_certificates: StrictBool = True
    rules: tuple[EffectiveRule, ...] = Field(default=(), max_length=100)

    @model_validator(mode="after")
    def consistent(self):
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValueError("Неверный период политики")
        require_unique([r.id for r in self.rules], "rules")
        for i, left in enumerate(self.rules):
            if left.effective_from < self.effective_from or (
                self.effective_to
                and (left.effective_to is None or left.effective_to > self.effective_to)
            ):
                raise ValueError("Правило выходит за период политики")
            for right in self.rules[i + 1 :]:
                if (left.target, left.source_basis, left.unit, left.currency) == (
                    right.target,
                    right.source_basis,
                    right.unit,
                    right.currency,
                ):
                    if max(left.effective_from, right.effective_from) <= min(
                        left.effective_to or date.max, right.effective_to or date.max
                    ):
                        raise ValueError("Пересекающиеся правила неоднозначны")
        return self


def load_demo_policy() -> ReportPolicy:
    """Прочитать встроенную demo-политику без сети; ставок/коэффициентов по умолчанию нет.

    Returns:
        Проверенная ReportPolicy с demo_only=True. Это техническая политика,
        не утверждённые правила компании и не разрешение live-доступа.
    """
    policy = ReportPolicy.model_validate_json(
        files("src.reports.owners")
        .joinpath("assets/demo_policy.json")
        .read_text(encoding="utf-8")
    )
    if not policy.demo_only:
        raise ValueError("Встроенная политика обязана быть демонстрационной")
    return policy
