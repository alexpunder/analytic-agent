"""Недельные данные Раска, общие для книги и HTTP-ответов."""

from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import Field, StrictInt, model_validator

from src.integrations.marketplaces.models import Contract, Exact

RASK_VERSION = "rask-weekly-v1"
Marketplace = Literal["wb", "ozon", "yandex"]
SellerId = Annotated[str, Field(strict=True, pattern=r"^[1-9][0-9]{0,18}$")]
Units = Annotated[StrictInt, Field(ge=-(2**31), le=2**31 - 1)]


class RaskError(ValueError):
    """Вход Раска недоступен или не соответствует поддерживаемой схеме."""


class RaskValues(Contract):
    """Показатели Раска в исходных знаках. Пустое значение означает пробел."""

    revenue: Exact | None = None
    realized_units: Units | None = None
    orders_units: Units | None = None
    orders_value: Exact | None = None
    delivered_units: Exact | None = None
    sold_units: Units | None = None
    returned_units: Units | None = None
    stock: Units | None = None
    after_spp: Exact | None = None
    sales_after_spp: Exact | None = None
    returns_after_spp: Exact | None = None
    eaes_after_spp: Exact | None = None
    commission: Exact | None = None
    logistics: Exact | None = None
    storage: Exact | None = None
    advertising: Exact | None = None
    tax: Exact | None = None
    vat: Exact | None = None
    cost: Exact | None = None
    profit: Exact | None = None
    ebitda: Exact | None = None


class RaskWeek(Contract):
    """Снимок одной полной ISO-недели, включая необязательные показатели."""

    start: date
    values: RaskValues

    @model_validator(mode="after")
    def monday(self):
        if self.start.weekday() != 0:
            raise ValueError("Начало недели должно быть понедельником")
        return self

    @property
    def end(self) -> date:
        return self.start + timedelta(days=6)


def sum_values(rows: list[RaskValues], *, same_date: bool = False) -> RaskValues:
    """Сложить интервалы или кабинеты. Остатки суммируются только на одну дату."""
    result = {}
    with localcontext() as precision:
        precision.prec = 64
        for field in RaskValues.model_fields:
            values = [getattr(row, field) for row in rows]
            if field == "stock" and not same_date:
                result[field] = values[-1]
            elif all(value is not None for value in values):
                result[field] = sum(values)
    return RaskValues(**result)
