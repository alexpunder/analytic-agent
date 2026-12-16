"""Нормализованный синтетический контракт розницы, не формат REST или схема УНФ."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from src.analytics.contracts import AnalysisPeriod

VERSION = "onec-retail-demo-v1"
ID = Annotated[str, Field(min_length=1, max_length=100)]
Exact = Annotated[Decimal, Field(ge=0, max_digits=20, decimal_places=4)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RetailLine(Contract):
    line_id: ID
    document_id: ID
    original_document_id: ID | None = None
    store_id: ID
    organization_id: ID
    product_id: ID
    occurred_at: AwareDatetime
    operation: Literal["sale", "return", "unknown"]
    category: Literal[
        "goods",
        "coffee",
        "candle_bar",
        "workshop",
        "service",
        "gift_certificate",
        "unknown",
    ]
    amount_after_discount: Exact
    quantity: Exact
    posted: bool = True
    deletion_mark: bool = False
    currency: Literal["RUB"] = "RUB"

    @field_validator("amount_after_discount", "quantity", mode="before")
    @classmethod
    def exact_input(cls, value):
        if isinstance(value, float | bool):
            raise ValueError("Нужен Decimal, целое или десятичная строка, без float")
        return value


class RetailDataset(Contract):
    dataset_id: ID
    owner_id: ID
    database_id: ID
    mode: Literal["mock"] = "mock"
    schema_version: Literal["onec-retail-demo-v1"] = VERSION
    source: Literal["synthetic_normalized_fixture"] = "synthetic_normalized_fixture"
    retrieved_at: AwareDatetime
    period: AnalysisPeriod
    status: Literal["complete", "partial", "unavailable"]
    lines: tuple[RetailLine, ...] = Field(default=(), max_length=10000)
    # Полный состав работающих магазинов предоставляет источник; None не равно [].
    active_store_ids: tuple[ID, ...] | None = Field(default=None, max_length=100)
    warnings: tuple[str, ...] = ()


class RetailPolicy(Contract):
    """Явные демонстрационные решения, требующие приёмки на данных компании."""

    version: Literal["onec-retail-demo-v1"] = VERSION
    units_basis: Literal["net_goods", "sales_goods"] = "net_goods"
    include_deleted: bool | None = None
    business_verified: Literal[False] = False


class RetailQueryIntent(Contract):
    """Спецификация будущего параметризованного чтения; SQL/BSL ещё не утверждён."""

    template_id: Literal["retail_lines_pending_profile_v1"] = (
        "retail_lines_pending_profile_v1"
    )
    week_start: date
    profile_id: ID | None = None
    executable: Literal[False] = False


METRICS = {
    "revenue": {
        "title": "Выручка после скидок за вычетом возвратов",
        "unit": "RUB",
        "formula": "сумма продаж − возвраты; сертификаты исключены; кофейня и Candle Bar включены",
    },
    "sale_checks": {
        "title": "Чеки продажи",
        "unit": "checks",
        "formula": "уникальные проведённые документы продажи с включёнными строками; возвраты отдельно",
    },
    "units": {
        "title": "Товарные единицы",
        "unit": "units",
        "formula": "по явному units_basis: продажи товаров минус возвраты либо только продажи",
    },
    "average_check": {
        "title": "Средний чек",
        "unit": "RUB/check",
        "formula": "нетто-выручка / число чеков продажи; при нуле неизвестно",
    },
    "items_per_check": {
        "title": "Товаров в чеке",
        "unit": "units/check",
        "formula": "товарные единицы / чеки продажи; зависит от units_basis",
    },
    "cost": {
        "title": "Себестоимость",
        "unit": "RUB",
        "formula": "недоступна без отдельного источника и таблицы соответствий",
    },
    "profit": {
        "title": "Прибыль",
        "unit": "RUB",
        "formula": "недоступна без себестоимости и полного набора согласованных расходов",
    },
}
