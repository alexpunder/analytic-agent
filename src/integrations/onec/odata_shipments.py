"""Ограниченная недельная сводка проведённых расходных накладных УНФ."""

import hashlib
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictBool, ValidationError, model_validator

from src.core.config import PROJECT_ROOT
from src.integrations.onec.odata import (
    SHIPMENT_FIELDS,
    SHIPMENT_RESOURCE,
    ODataIssue,
    ODataSettings,
    _read_json,
    document_state,
    open_odata_client,
    report_intervals,
)
from src.integrations.onec.odata_week import _counted_rows
from src.reports.owners.base import Contract, Exact
from src.reports.owners.calculations import rounded
from src.reports.owners.models import DateSpan

SHIPMENTS_VERSION = "onec-odata-invoice-headers-v1"
MAX_INVOICES_PER_DAY = 800


class ShipmentRule(Contract):
    domain: Literal["online", "golden_apple", "wholesale"]
    organization: UUID
    buyers: tuple[UUID, ...] = Field(default=(), min_length=0, max_length=40)
    excluded_buyers: tuple[UUID, ...] = Field(default=(), max_length=80)
    operation: str = Field(pattern=r"^[А-Яа-яЁёA-Za-z0-9_]{1,60}$")

    @model_validator(mode="after")
    def selection(self):
        if self.domain == "wholesale":
            if self.buyers or not self.excluded_buyers:
                raise ValueError("Для опта нужен утверждённый список исключений")
        elif not self.buyers or self.excluded_buyers:
            raise ValueError("Для ИМ и ЗЯ нужен утверждённый список покупателей")
        return self


class ShipmentProfile(Contract):
    """Локальное соответствие каналов и устойчивых ID из согласованной публикации."""

    scope_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    rules: tuple[ShipmentRule, ...] = Field(min_length=1, max_length=3)
    product_exclusion_folders: tuple[UUID, ...] = Field(default=(), max_length=30)

    @model_validator(mode="after")
    def disjoint(self):
        if len({rule.domain for rule in self.rules}) != len(self.rules):
            raise ValueError("Повтор правила отбора")
        for i, left in enumerate(self.rules):
            for right in self.rules[i + 1 :]:
                if left.organization != right.organization:
                    continue
                if left.domain == "wholesale":
                    overlap = set(right.buyers) - set(left.excluded_buyers)
                elif right.domain == "wholesale":
                    overlap = set(left.buyers) - set(right.excluded_buyers)
                else:
                    overlap = set(left.buyers) & set(right.buyers)
                if overlap:
                    raise ValueError("Профиль допускает пересечение каналов")
        return self


class _Invoice(Contract):
    id: UUID = Field(alias="Ref_Key")
    date: datetime = Field(alias="Date")
    posted: StrictBool = Field(alias="Posted")
    deleted: StrictBool = Field(alias="DeletionMark")
    amount: Exact = Field(alias="СуммаДокумента", ge=0)
    currency: UUID = Field(alias="ВалютаДокумента_Key")
    organization: UUID = Field(alias="Организация_Key")
    buyer: UUID = Field(alias="Контрагент_Key")
    operation: str = Field(alias="ВидОперации")


class ShipmentTotals(Contract):
    content_id: str
    documents: int = Field(ge=0)
    buyers: int = Field(ge=0)
    amount: Exact = Field(ge=0)
    average_document: Exact | None
    amount_per_buyer: Exact | None
    top5_share: Exact | None = None
    invoice_ids: frozenset[UUID] | None = Field(default=None, exclude=True, repr=False)


def load_shipment_profile(path: Path | None, scope_key: str) -> ShipmentProfile | None:
    """Открыть профиль только в той же публикации и области чтения."""
    if path is None:
        return None
    try:
        profile = ShipmentProfile.model_validate_json(
            (PROJECT_ROOT / path).read_bytes()
        )
    except (OSError, ValidationError):
        raise ODataIssue("invalid_shipments_profile") from None
    if profile.scope_key != scope_key:
        raise ODataIssue("shipments_profile_scope")
    return profile


async def read_shipment_totals(
    settings: ODataSettings, period: DateSpan, rule: ShipmentRule, *, transport=None
) -> ShipmentTotals:
    """Прочитать заголовки продаж по правилам периода, проверить группы и валюту."""
    if not settings.permits_report(period.start, period.end):
        raise ODataIssue("week_not_enabled")
    base = settings.endpoint()
    async with open_odata_client(settings, base, transport, shipments=True) as client:
        invoices = await read_shipment_headers(
            client,
            base,
            period,
            rule,
            archive_2025=settings.uses_archive(period.start, period.end),
        )
    with localcontext() as decimal_context:
        decimal_context.prec = 64
        by_buyer = defaultdict(Decimal)
        for row in invoices.values():
            by_buyer[row.buyer] += row.amount
        buyers = len(by_buyer)
        amount = sum(by_buyer.values(), Decimal(0))
        top5_share = None
        if amount and rule.domain == "wholesale":
            top5 = sum(sorted(by_buyer.values(), reverse=True)[:5])
            top5_share = rounded(top5 / amount * 100)
        return ShipmentTotals(
            content_id=hashlib.sha256(
                "\n".join(
                    invoices[id_].model_dump_json() for id_ in sorted(invoices)
                ).encode()
            ).hexdigest(),
            documents=len(invoices),
            buyers=buyers,
            amount=amount,
            average_document=rounded(amount / len(invoices)) if invoices else None,
            amount_per_buyer=rounded(amount / buyers) if buyers else None,
            top5_share=top5_share,
            invoice_ids=frozenset(invoices),
        )


async def read_shipment_headers(
    client, base, period: DateSpan, rule: ShipmentRule, *, archive_2025=False
):
    """Одна проекция документов для денежных итогов и связанных товарных строк."""
    inclusion = " or ".join(f"Контрагент_Key eq guid'{buyer}'" for buyer in rule.buyers)
    exclusion = " and ".join(
        f"Контрагент_Key ne guid'{buyer}'" for buyer in rule.excluded_buyers
    )
    buyer_filter = f"({inclusion})" if inclusion else f"({exclusion})"
    invoices = {}
    step = 7 if (period.end - period.start).days > 7 else 1
    for day, stop, archive in report_intervals(
        period.start, period.end, step, archive_2025
    ):
        end = stop + timedelta(days=1)
        filter_text = (
            f"{document_state(archive)} and Date ge datetime'{day}T00:00:00'"
            f" and Date lt datetime'{end}T00:00:00' and Организация_Key eq guid'{rule.organization}'"
            f" and ВидОперации eq '{rule.operation}' and {buyer_filter}"
        )
        raw = await _counted_rows(
            client,
            base,
            SHIPMENT_RESOURCE,
            SHIPMENT_FIELDS,
            filter_text,
            MAX_INVOICES_PER_DAY,
        )
        try:
            for item in raw:
                row = _Invoice.model_validate(item)
                if (
                    row.id in invoices
                    or row.posted == archive
                    or row.deleted != archive
                    or not day <= row.date.date() < end
                    or row.organization != rule.organization
                    or row.operation != rule.operation
                    or (rule.buyers and row.buyer not in rule.buyers)
                    or row.buyer in rule.excluded_buyers
                ):
                    raise ODataIssue("invalid_shipments_rows")
                if row.buyer.int == 0:
                    # Нулевая архивная заготовка не является отгрузкой.
                    if archive and row.amount == 0:
                        continue
                    raise ODataIssue("invalid_shipments_rows")
                invoices[row.id] = row
        except ValidationError:
            raise ODataIssue("invalid_shipments_rows") from None
    currency_keys = {row.currency for row in invoices.values()}
    if len(currency_keys) > 1:
        raise ODataIssue("currency_not_confirmed")
    for currency in currency_keys:
        data = await _read_json(
            client,
            base,
            f"Catalog_Валюты(guid'{currency}')",
            {"$format": "json", "$select": "Code"},
        )
        if str(data.get("Code")) != "643":
            raise ODataIssue("currency_not_confirmed")
    return invoices
