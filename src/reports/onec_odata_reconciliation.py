"""Офлайн-сверка сохранённой розницы с контрольной выгрузкой УНФ."""

from datetime import date
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from src.integrations.onec.odata_week import ODataStoreEvidence
from src.reports.onec_odata import ODataWeekReport
from src.reports.owners.base import Contract, Date, Exact

KopeckMoney = Annotated[Exact, Field(decimal_places=2)]
QuantityBasis = Literal["stock_only", "stock_and_services"]


class ODataControlStore(Contract):
    """Контрольные значения одной структурной единицы УНФ."""

    store_id: UUID
    net_revenue: KopeckMoney
    returns: KopeckMoney = Field(ge=0)
    sale_checks: int = Field(strict=True, ge=0)
    quantity: Exact | None = None


class ODataStoreControl(Contract):
    """Нормализованная контрольная выгрузка за ту же неделю и из той же базы."""

    schema_version: Literal[1]
    source_name: str = Field(min_length=1, max_length=200)
    week_start: Date
    currency: Literal["RUB"]
    quantity_basis: QuantityBasis | None = None
    stores: tuple[ODataControlStore, ...] = Field(min_length=1, max_length=7000)

    @model_validator(mode="after")
    def validate_coverage(self):
        """Проверить непустые уникальные ID и единое определение количества."""
        ids = {store.store_id for store in self.stores}
        if (
            self.week_start.weekday()
            or len(ids) != len(self.stores)
            or any(not ref.int for ref in ids)
        ):
            raise ValueError(
                "Нужны понедельник и уникальные ненулевые ID торговых точек"
            )
        if any(
            (row.quantity is None) != (self.quantity_basis is None)
            for row in self.stores
        ):
            raise ValueError(
                "Укажите основание и количество для всех точек либо опустите их"
            )
        return self


class StoreMetricComparison(Contract):
    actual: Decimal | int
    expected: Decimal | int
    difference: Decimal | int


class ODataStoreComparison(Contract):
    store_id: UUID
    status: Literal["matched", "mismatch", "missing_in_snapshot", "missing_in_control"]
    metrics: dict[str, StoreMetricComparison] = Field(default_factory=dict)


class ODataStoreReconciliation(Contract):
    status: Literal["matched", "mismatch", "not_comparable", "unavailable"]
    report_id: str
    source_name: str
    snapshot_week: date
    control_week: date
    quantity_basis: QuantityBasis | None
    business_verified: Literal[False] = False
    issue: str | None = None
    stores: tuple[ODataStoreComparison, ...] = ()


def _compare_store(store_id, actual, expected, quantity_basis) -> ODataStoreComparison:
    if actual is None or expected is None:
        return ODataStoreComparison(
            store_id=store_id,
            status="missing_in_snapshot" if actual is None else "missing_in_control",
        )
    pairs = {
        "net_revenue": (actual.net_revenue, expected.net_revenue),
        "returns": (actual.returns_after_exclusions, expected.returns),
        "sale_checks": (
            actual.sale_documents_with_included_lines,
            expected.sale_checks,
        ),
    }
    if expected.quantity is not None:
        units = (
            actual.net_stock_quantity
            if quantity_basis == "stock_only"
            else actual.net_quantity_including_services
        )
        pairs["quantity"] = (units, expected.quantity)
    metrics = {
        key: StoreMetricComparison(actual=left, expected=right, difference=left - right)
        for key, (left, right) in pairs.items()
    }
    status = (
        "mismatch"
        if any(metric.difference for metric in metrics.values())
        else "matched"
    )
    return ODataStoreComparison(store_id=store_id, status=status, metrics=metrics)


def reconcile_odata_stores(
    report: ODataWeekReport,
    evidence: tuple[ODataStoreEvidence, ...] | None,
    control: ODataStoreControl,
) -> ODataStoreReconciliation:
    """Сравнить по ID без округления и без повторного чтения источника."""
    context_fields = {
        "report_id": report.report_id,
        "source_name": control.source_name,
        "snapshot_week": report.audit.week_start,
        "control_week": control.week_start,
        "quantity_basis": control.quantity_basis,
    }
    if control.week_start != report.audit.week_start:
        return ODataStoreReconciliation(
            **context_fields, status="not_comparable", issue="week_mismatch"
        )
    if report.audit.candidate is None or report.audit.currency != control.currency:
        return ODataStoreReconciliation(
            **context_fields, status="unavailable", issue="snapshot_not_reconciled"
        )
    if evidence is None:
        return ODataStoreReconciliation(
            **context_fields, status="unavailable", issue="store_evidence_missing"
        )
    actual = {row.store_id: row.candidate for row in evidence}
    if len(actual) != len(evidence):
        return ODataStoreReconciliation(
            **context_fields, status="unavailable", issue="store_evidence_duplicate"
        )
    expected = {row.store_id: row for row in control.stores}
    with localcontext() as context:
        context.prec = 40
        rows = tuple(
            _compare_store(
                store_id,
                actual.get(store_id),
                expected.get(store_id),
                control.quantity_basis,
            )
            for store_id in sorted(actual.keys() | expected.keys())
        )
    return ODataStoreReconciliation(
        **context_fields,
        status="matched"
        if all(row.status == "matched" for row in rows)
        else "mismatch",
        stores=rows,
    )
