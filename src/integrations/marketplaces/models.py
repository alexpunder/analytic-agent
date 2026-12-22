"""Контракты технической подготовки; native-показатели не объявляются реализацией компании."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    model_validator,
)

from src.integrations.marketplaces.constants import NATIVE_SOURCE_VERSION, PLAN_VERSION


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _exact(value):
    if type(value) not in (str, int, Decimal):
        raise ValueError("Нужно точное значение без float/bool")
    return value


Exact = Annotated[
    Decimal,
    BeforeValidator(_exact, json_schema_input_type=int | str),
    Field(allow_inf_nan=False, max_digits=30, decimal_places=8),
]
PositiveId = Annotated[StrictInt, Field(ge=1)]
Role = Literal["current", "previous", "year_ago"]


class Window(Contract):
    start: date
    end: date

    @model_validator(mode="after")
    def ordered(self):
        if self.end < self.start:
            raise ValueError("Неверные границы периода")
        return self


class MarketplaceScope(Contract):
    """Разрешённые ID передаёт runtime; не являются доказательством прав API-ключа."""

    owner_id: str = Field(min_length=1, max_length=100)
    ozon_client_id: str = Field(min_length=1, max_length=100)
    yandex_business_id: PositiveId
    yandex_campaign_ids: tuple[PositiveId, ...] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.yandex_campaign_ids)) != len(self.yandex_campaign_ids):
            raise ValueError("Повтор campaignId")
        return self


class OzonAnalyticsRequest(Contract):
    date_from: date
    date_to: date
    metrics: tuple[Literal["ordered_units", "revenue"], ...] = (
        "ordered_units",
        "revenue",
    )
    dimension: tuple[Literal["sku", "day"], ...] = ("sku", "day")
    limit: StrictInt = Field(default=1000, ge=1, le=1000)
    offset: StrictInt = Field(default=0, ge=0)


class OzonAccrualDayRequest(Contract):
    day: date = Field(alias="date", serialization_alias="date")
    last_id: str = ""
    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)


class OzonRealizationListRequest(Contract):
    from_: date = Field(alias="from", serialization_alias="from")
    to: date
    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)

    @model_validator(mode="after")
    def bounded(self):
        if not 0 <= (self.to - self.from_).days < 31:
            raise ValueError("Список реализации ограничен 31 днём")
        return self


class OzonReportNumberRequest(Contract):
    number: str = Field(min_length=1, max_length=255)


class OzonReportInfoRequest(Contract):
    code: str = Field(min_length=1, max_length=255)


class OzonPostingAccrualRequest(Contract):
    posting_numbers: tuple[Annotated[str, Field(min_length=1, max_length=255)], ...] = (
        Field(min_length=1, max_length=200)
    )


class YandexShowsRequest(Contract):
    campaignId: PositiveId
    businessId: PositiveId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    dateFrom: date
    dateTo: date
    grouping: Literal["OFFERS"] = "OFFERS"


class YandexPeriodRequest(Contract):
    businessId: PositiveId
    campaignIds: tuple[PositiveId, ...] = Field(min_length=1, max_length=20)
    dateFrom: date
    dateTo: date


class YandexMonthlyRequest(Contract):
    campaignId: PositiveId
    year: StrictInt
    month: StrictInt = Field(ge=1, le=12)


class PlannedRequest(Contract):
    kind: str
    marketplace: Literal["ozon", "yandex"]
    method: Literal["POST"] = "POST"
    path: str
    window: Window
    used_by: tuple[Role, ...]
    schema_status: Literal[
        "official_snapshot",
        "provided_snapshot",
        "documentation_projection",
        "blocked_schema",
    ]
    body: (
        OzonAnalyticsRequest
        | OzonAccrualDayRequest
        | OzonRealizationListRequest
        | OzonReportNumberRequest
        | OzonReportInfoRequest
        | OzonPostingAccrualRequest
        | YandexShowsRequest
        | YandexPeriodRequest
        | YandexMonthlyRequest
        | None
    )
    format: Literal["CSV"] | None = None
    note: str


class MarketplacePlan(Contract):
    scope: MarketplaceScope
    reporting_timezone: Literal["Europe/Moscow"] = "Europe/Moscow"
    version: Literal["marketplace-preparation-v1", PLAN_VERSION] = PLAN_VERSION
    ozon_contract_sha256: str | None = None
    requests: tuple[PlannedRequest, ...] = Field(max_length=100)
    limitations: tuple[str, ...]


class NativeRow(Contract):
    """Проекция документированных полей, не полная схема исходного CSV/JSON."""

    sku: str = Field(min_length=1, max_length=100)
    day: date
    ordered_units: StrictInt = Field(ge=0, le=2**63 - 1)
    ordered_amount_rub: Exact = Field(ge=0)
    delivered_units: StrictInt | None = Field(default=None, ge=0)
    returned_units: StrictInt | None = Field(default=None, ge=0)
    delivered_amount_rub: Exact | None = Field(default=None, ge=0)


class NativeAnalytics(Contract):
    version: Literal[NATIVE_SOURCE_VERSION] = NATIVE_SOURCE_VERSION
    marketplace: Literal["ozon", "yandex"]
    window: Window
    rows: tuple[NativeRow, ...] = Field(max_length=10000)
    response_count: StrictInt = Field(ge=1)
    scope_id: str
    snapshot_id: str
    mode: Literal["mock", "live"] = "mock"
    status: Literal["partial"] = "partial"
    net_revenue_before_platform_discount: None = None
    realized_units: None = None
    limitations: tuple[str, ...]
