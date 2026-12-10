"""Проверяемые входные параметры и результат загрузки WB."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.analytics.contracts import AnalysisPeriod

DatasetKind = Literal["finance", "reports", "report_details", "orders", "sales"]


class WBRequest(AnalysisPeriod):
    kind: DatasetKind
    report_id: int | None = Field(default=None, gt=0)
    period: Literal["daily", "weekly"] = "weekly"


class WBRow(BaseModel):
    """Минимальные поля нормализации; полный ответ остаётся в сохранённых страницах."""

    model_config = ConfigDict(extra="allow")
    nmId: int = Field(ge=0)


class FinanceRow(WBRow):
    reportId: int
    rrdId: int
    rrDate: date
    currency: str
    docTypeName: str
    sellerOperName: str
    quantity: int
    retailAmount: Decimal = Field(allow_inf_nan=False)
    forPay: Decimal = Field(allow_inf_nan=False)


class OrderRow(WBRow):
    date: str
    lastChangeDate: str
    srid: str = Field(min_length=1)
    isCancel: bool
    priceWithDisc: Decimal = Field(allow_inf_nan=False)


class SaleRow(WBRow):
    date: str
    lastChangeDate: str
    srid: str = Field(min_length=1)
    saleID: str = Field(min_length=1)
    priceWithDisc: Decimal = Field(allow_inf_nan=False)
    forPay: Decimal = Field(allow_inf_nan=False)


class WBDataset(BaseModel):
    run_id: str
    dataset_id: str
    kind: DatasetKind
    mode: Literal["mock", "live"]
    account_id: str
    source: str = "WB API"
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    methodology_version: str = "wb-source-summary-v1"
    period: AnalysisPeriod
    timezone: str = "Europe/Moscow"
    status: Literal["complete", "partial", "unavailable"]
    rows: int = 0
    pages: int = 0
    aggregates: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    mock_coverage: AnalysisPeriod | None = Field(
        default=None,
        description="Область синтетического набора; None у старого mock не подтверждает полноту периода.",
    )
