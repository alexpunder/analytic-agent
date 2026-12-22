"""Точные технические результаты Ozon; денежная интерпретация ещё не бизнес-методика."""

from datetime import date
from typing import Annotated, Literal

from pydantic import Field, StrictInt

from src.integrations.marketplaces.constants import OZON_FINANCE_VERSION
from src.integrations.marketplaces.models import Contract, Exact, Window


class OzonMoney(Contract):
    amount: Exact
    currency: str = Field(min_length=1, max_length=12)


class AccrualType(Contract):
    id: StrictInt
    name: str = ""
    description: str = ""


class MoneyComponent(Contract):
    """Исходный путь внутри начисления; компоненты/подытоги не складываются автоматически."""

    path: str
    money: OzonMoney
    type_id: StrictInt | None = None
    sku: StrictInt | None = None
    quantity: StrictInt | None = None


class AccrualRecord(Contract):
    accrual_id: Annotated[StrictInt, Field(ge=1)]
    source_date: date
    category: Literal["UNSPECIFIED", "POSTING", "ITEM", "NON_ITEM", "CONTAINER_FEES"]
    unit_number: str | None = None
    total_amount: OzonMoney
    components: tuple[MoneyComponent, ...] = Field(max_length=1000)


class OzonRawPage(Contract):
    kind: str
    request_json: str
    response_json: str
    sha256: str
    wire_sha256: str
    download_url_redacted: bool = False


class RealizationDocument(Contract):
    number: str = Field(min_length=1, max_length=255)
    period: Window


class OzonReportArtifact(Contract):
    document: RealizationDocument
    variant: Literal["realization", "posting"]
    code: str
    sha256: str
    content_base64: str
    layout_status: Literal["synthetic_transport_only"] = "synthetic_transport_only"


class OzonFinanceSnapshot(Contract):
    """Все страницы и файлы конкретного mock-сбора; не готовая финансовая сводка.

    source_complete говорит об обходе протокола, status=partial — о незавершённой
    бизнес-интерпретации. Знаки/валюты/связи сохраняются, неизвестное не равно нулю.
    RawPage report_info скрывает URL, файл сохранён отдельно с хешем. Большой DTO
    нельзя отправлять в контекст модели; store/агентная проекция — отдельные этапы.
    """

    mode: Literal["mock", "live"] = "mock"
    version: Literal[OZON_FINANCE_VERSION] = OZON_FINANCE_VERSION
    client_id: str
    window: Window
    snapshot_id: str
    contract_sha256: str
    catalog_version: str
    types: tuple[AccrualType, ...] = Field(max_length=1000)
    accruals: tuple[AccrualRecord, ...] = Field(max_length=10000)
    pages: tuple[OzonRawPage, ...] = Field(max_length=200)
    documents: tuple[RealizationDocument, ...] = Field(max_length=20)
    files: tuple[OzonReportArtifact, ...] = Field(max_length=40)
    unknown_type_ids: tuple[StrictInt, ...]
    source_complete: Literal[True] = True
    status: Literal["partial"] = "partial"
    net_revenue_before_platform_discount: None = None
    realized_units: None = None
    limitations: tuple[str, ...]
