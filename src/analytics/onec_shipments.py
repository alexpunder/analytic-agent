"""Нормализованные отгрузки ИМ; самостоятельный demo-контракт, не raw УНФ."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal

from pydantic import AwareDatetime, Field, field_validator

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_contracts import ID, Contract, Exact
from src.analytics.wb_weekly import MOSCOW, iso_week_period


class ShipmentLine(Contract):
    line_id: ID
    document_id: ID
    organization_id: ID
    buyer_id: ID
    product_id: ID
    occurred_at: AwareDatetime
    operation: Literal["shipment", "return", "unknown"]
    category: Literal[
        "goods", "coffee", "workshop", "service", "gift_certificate", "unknown"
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
            raise ValueError("Нужны точные значения без float")
        return value


class ShipmentSource(Contract):
    source_id: ID
    owner_id: ID
    database_id: ID
    mode: Literal["mock"] = "mock"
    schema_version: Literal["onec-shipments-demo-v1"] = "onec-shipments-demo-v1"
    retrieved_at: AwareDatetime
    period: AnalysisPeriod
    status: Literal["complete", "partial", "unavailable"]
    lines: tuple[ShipmentLine, ...] = Field(max_length=10000)


class ShipmentPolicy(Contract):
    organization_ids: tuple[ID, ...] = Field(max_length=100)
    buyer_ids: tuple[ID, ...] = Field(max_length=100)
    excluded_buyer_ids: tuple[ID, ...] = Field(default=(), max_length=100)
    include_deleted: bool | None = None
    business_verified: Literal[False] = False


class ChannelResult(Contract):
    kind: Literal["onec_channel"] = "onec_channel"
    snapshot_id: ID
    source_id: ID
    owner_id: ID
    database_id: ID
    channel: Literal["online", "wholesale", "golden_apple", "production"] = "online"
    mode: Literal["mock"] = "mock"
    methodology_version: str = "onec-shipments-demo-v1"
    business_verified: Literal[False] = False
    period: AnalysisPeriod
    retrieved_at: AwareDatetime
    status: Literal["complete", "partial", "unavailable"]
    metrics: dict[str, Decimal | None] = Field(max_length=12)
    units: dict[str, str] = Field(max_length=12)
    products: dict[str, Decimal] = Field(max_length=5)
    customers: dict[str, Decimal] = Field(default_factory=dict, max_length=5)
    areas: dict[str, dict[str, Decimal | None]] = Field(
        default_factory=dict, max_length=10
    )
    truncated: bool = False
    warnings: tuple[str, ...]


def calculate_shipments(
    source: ShipmentSource, policy: ShipmentPolicy, week: date, *, as_of: date
) -> dict:
    """Посчитать отгрузки выделенных покупателей/организаций, не строки как заказы.

    Args:
        source: Нормализованные точные строки; положительные суммы/количества.
        policy: Явные разрешённые ID и исключения, без поиска по названиям.
        week: Понедельник закрытой недели Europe/Moscow.
        as_of: Дата проверки закрытия недели.
    Returns:
        Нетто-выручка, число документов отгрузки, средний документ и топ goods.
        Полная пустота — нули сумм/документов, отношение null; неизвестный
        профиль, операция, категория, правило удаления или конфликт — null.
        Дата возврата своя, не дата исходной продажи. Прибыль/себестоимость нет.
    """
    period = iso_week_period(week, as_of=as_of)
    issues = []
    if source.status != "complete" or source.period != period:
        issues.append("source_incomplete_or_wrong_period")
    if not policy.organization_ids or not policy.buyer_ids:
        issues.append("selection_profile_unknown")
    rows, headers = {}, {}
    for row in source.lines:
        if (
            row.organization_id not in policy.organization_ids
            or row.buyer_id not in policy.buyer_ids
            or row.buyer_id in policy.excluded_buyer_ids
        ):
            continue
        if not period.start <= row.occurred_at.astimezone(MOSCOW).date() <= period.end:
            continue
        if row.line_id in rows and rows[row.line_id] != row:
            issues.append("conflicting_line_id")
        rows[row.line_id] = row
        header = (
            row.organization_id,
            row.buyer_id,
            row.operation,
            row.occurred_at.astimezone(MOSCOW).date(),
            row.posted,
            row.deletion_mark,
        )
        if row.document_id in headers and headers[row.document_id] != header:
            issues.append("conflicting_document")
        headers[row.document_id] = header
    docs, products, customers, shipped_clients = set(), {}, {}, set()
    revenue, units = Decimal(0), Decimal(0)
    with localcontext() as context:
        context.prec = 64
        for row in rows.values():
            if not row.posted:
                continue
            if row.deletion_mark and policy.include_deleted is None:
                issues.append("deletion_rule_unknown")
                continue
            if row.deletion_mark and not policy.include_deleted:
                continue
            if row.operation == "unknown" or row.category == "unknown":
                issues.append("unknown_operation_or_category")
                continue
            if row.category == "gift_certificate":
                continue
            sign = 1 if row.operation == "shipment" else -1
            amount = sign * row.amount_after_discount
            revenue += amount
            if sign > 0:
                docs.add(row.document_id)
                shipped_clients.add(row.buyer_id)
            customers[row.buyer_id] = customers.get(row.buyer_id, Decimal(0)) + amount
            if row.category == "goods":
                units += sign * row.quantity
                products[row.product_id] = (
                    products.get(row.product_id, Decimal(0)) + amount
                )

        def money(x):
            return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        metrics = {
            "revenue": money(revenue),
            "shipment_documents": Decimal(len(docs)),
            "average_shipment": money(revenue / len(docs)) if docs else None,
            "units": units,
            "cost": None,
            "profit": None,
        }
        positive = sorted(
            (value for value in customers.values() if value > 0), reverse=True
        )
        positive_total = sum(positive, Decimal(0))
        metrics.update(
            unique_clients=Decimal(len(shipped_clients)),
            revenue_per_client=money(revenue / len(shipped_clients))
            if shipped_clients
            else None,
            top5_share=money(sum(positive[:5], Decimal(0)) / positive_total * 100)
            if positive_total
            else None,
        )
    if issues:
        metrics = dict.fromkeys(metrics)
        products, customers = {}, {}
    return {
        "status": "unavailable"
        if source.status == "unavailable"
        else "partial"
        if issues
        else "complete",
        "metrics": metrics,
        "products": products,
        "customers": customers,
        "warnings": tuple(dict.fromkeys(issues)),
    }
