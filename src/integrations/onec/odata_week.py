"""Локальная сверка заголовков и строк запасов 1С за закрытую неделю."""

import asyncio
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from itertools import batched
from typing import Literal
from uuid import UUID

import httpx
from pydantic import Field, StrictBool, ValidationError

from src.core.config import MOSCOW
from src.integrations.onec.odata import (
    ARCHIVE_SALE_FIELDS,
    ITEM_RESOURCE,
    LINE_FIELDS,
    MAX_DOCUMENTS,
    RECEIPTS,
    SALES_REGISTER,
    SALES_REGISTER_FIELDS,
    STORE_RESOURCE,
    WEEK_CATALOG_FIELDS,
    WEEK_HEADER_FIELDS,
    ODataIssue,
    ODataSettings,
    _read_json,
    _Receipt,
    is_rub,
    open_odata_client,
    receipt_day_filter,
    validate_receipt_day,
)
from src.reports.owners.base import Contract, Exact

DOCUMENT_BATCH = 24
MAX_BATCH_LINES = 1000
MAX_WEEK_LINES_PER_KIND = 50_000
MAX_REGISTER_ROWS_PER_DAY = 2000
WEEK_TIMEOUT = 90
MONTH_TIMEOUT = 270
STOCK = "Запас"
SERVICE = "Услуга"
GIFT_CERTIFICATE = "ПодарочныйСертификат"
RETAIL = "Розница"
INCLUDED_TYPES = {STOCK, SERVICE}


class _Header(_Receipt):
    store_key: UUID = Field(validation_alias="СтруктурнаяЕдиница_Key")


class _ArchiveSale(_Header):
    status: str = Field(validation_alias="Статус")
    unpaid: StrictBool = Field(validation_alias="ЧекНеОплаченПослеПробития")


class _StockLine(Contract):
    reference: UUID = Field(validation_alias="Ref_Key")
    number: int = Field(validation_alias="LineNumber", gt=0)
    item_key: UUID = Field(validation_alias="Номенклатура_Key")
    quantity: Exact = Field(validation_alias="Количество")
    amount: Exact = Field(validation_alias="Сумма")
    total: Exact = Field(validation_alias="Всего")
    store_key: UUID = Field(validation_alias="СтруктурнаяЕдиница_Key")


class _SalesRegisterRow(Contract):
    recorder: str = Field(validation_alias="Recorder", max_length=250)
    recorder_type: str = Field(validation_alias="Recorder_Type")
    period: datetime = Field(validation_alias="Period")
    active: StrictBool = Field(validation_alias="Active")
    number: int = Field(validation_alias="LineNumber", gt=0)
    quantity: Exact = Field(validation_alias="Количество")
    amount: Exact = Field(validation_alias="Сумма")


class RegisterComparison(Contract):
    """Расхождения по регистратору между чеками и движениями в регистре."""

    receipt_documents: int
    register_documents: int
    register_rows: int
    missing_in_register: int
    extra_in_register: int
    amount_mismatches: int
    quantity_mismatches: int

    @property
    def matched(self) -> bool:
        return not any(
            (
                self.missing_in_register,
                self.extra_in_register,
                self.amount_mismatches,
                self.quantity_mismatches,
            )
        )


class ODataSalesRegisterCheck(Contract):
    status: Literal["matched", "mismatch"]
    week_start: date
    sales: RegisterComparison
    returns: RegisterComparison
    business_verified: Literal[False] = False


class WeekDocumentAudit(Contract):
    """Полнота видимых строк и сверка сумм до бизнес-исключений."""

    documents: int
    stock_lines: int
    documents_without_stock_lines: int
    documents_without_store: int
    distinct_header_stores: int
    lines_without_item: int
    lines_without_store: int
    lines_with_different_store: int
    lines_with_negative_quantity: int
    documents_with_different_stock_amount: int | None
    documents_with_different_stock_total: int | None
    document_amount_sum: Decimal | None
    stock_amount_sum: Decimal | None
    stock_total_sum: Decimal | None


class WeekRetailCandidate(Contract):
    """Пробный расчёт по типам УНФ до приёмки методики."""

    sales_after_exclusions: Decimal
    returns_after_exclusions: Decimal
    net_revenue: Decimal
    sale_documents_with_included_lines: int
    net_stock_quantity: Decimal
    net_quantity_including_services: Decimal


class ODataWeekAudit(Contract):
    """Диагностика источника. Строки, идентификаторы и названия не возвращаются."""

    week_start: date
    week_end_exclusive: date
    mode: Literal["live"] = "live"
    business_verified: Literal[False] = False
    currency: Literal["RUB"] | None
    sales: WeekDocumentAudit
    returns: WeekDocumentAudit
    candidate: WeekRetailCandidate | None
    candidate_issues: tuple[str, ...]


class ODataStoreEvidence(Contract):
    """Локальный агрегат УНФ по ID структурной единицы из заголовка."""

    store_id: UUID
    candidate: WeekRetailCandidate
    label: str | None = None


class ODataWeekSnapshot(Contract):
    """Публичная диагностика и локальная детализация для сверки."""

    audit: ODataWeekAudit
    stores: tuple[ODataStoreEvidence, ...] | None
    register_check: ODataSalesRegisterCheck | None = None


async def _counted_rows(client, base, resource, fields, filter_text, limit) -> list:
    data = await _read_json(
        client,
        base,
        resource,
        {
            "$format": "json",
            "$select": ",".join(fields),
            "$filter": filter_text,
            "$top": limit + 1,
            "$inlinecount": "allpages",
        },
    )
    rows = data.get("value")
    count = data.get("odata.count")
    if not isinstance(rows, list) or type(count) not in (int, str):
        raise ODataIssue("count_missing")
    if not re.fullmatch(r"[0-9]{1,10}", str(count)):
        raise ODataIssue("invalid_count")
    if resource in RECEIPTS and int(count) > limit and len(rows) <= limit + 1:
        raise _BusyDay(int(count))
    if (
        len(rows) > limit
        or int(count) != len(rows)
        or any(key.casefold().endswith("nextlink") and val for key, val in data.items())
    ):
        raise ODataIssue("incomplete_collection")
    return rows


class _BusyDay(ODataIssue):
    def __init__(self, total):
        self.total = total
        super().__init__("incomplete_collection")


async def _day_headers(client, base, resource, fields, condition, day):
    """Делить только переполненный диапазон. Не доверять усечённой странице или nextLink."""

    async def read(start, stop, query):
        try:
            rows = await _counted_rows(
                client, base, resource, fields, query, MAX_DOCUMENTS
            )
        except _BusyDay as exc:
            if stop - start <= timedelta(hours=1) or exc.total > MAX_DOCUMENTS * 24:
                raise
            mid = start + (stop - start) // 2
            rows = []
            for a, b in ((start, mid), (mid, stop)):
                sub = f"{condition} and Date ge datetime'{a.isoformat()}' and Date lt datetime'{b.isoformat()}'"
                rows.extend(await read(a, b, sub))
            if len(rows) != exc.total:
                raise ODataIssue("incomplete_collection") from None
            return rows
        if query != condition:
            try:
                if any(
                    not start <= datetime.fromisoformat(x["Date"]) < stop for x in rows
                ):
                    raise ODataIssue("invalid_rows")
            except (TypeError, KeyError, ValueError):
                raise ODataIssue("invalid_rows") from None
        return rows

    start = datetime.combine(day, datetime.min.time())
    return await read(start, start + timedelta(days=1), condition)


async def _read_kind(
    client: httpx.AsyncClient,
    base: str,
    resource: str,
    start: date,
    *,
    days: int = 7,
    line_type: type[_StockLine] = _StockLine,
    line_fields: tuple[str, ...] = LINE_FIELDS,
    items: frozenset[UUID] = frozenset(),
    archive_2025: bool = False,
) -> tuple[dict[UUID, _Header], dict[UUID, list[_StockLine]]]:
    headers = {}
    lines = defaultdict(list)
    line_count = 0
    item_filter = " or ".join(
        f"Номенклатура_Key eq guid'{key}'" for key in sorted(items)
    )
    for offset in range(days):
        day = start + timedelta(days=offset)
        archive = archive_2025 and day.year == 2025
        sale = archive and resource == RECEIPTS[0]
        condition = receipt_day_filter(day, archive=archive)
        if sale:
            condition += (
                " and Статус eq 'Пробит' and ЧекНеОплаченПослеПробития eq false"
            )
        raw = await _day_headers(
            client,
            base,
            resource,
            ARCHIVE_SALE_FIELDS if sale else WEEK_HEADER_FIELDS,
            condition,
            day,
        )
        model = _ArchiveSale if sale else _Header
        day_headers = tuple(model.model_validate(row) for row in raw)
        validate_receipt_day(day_headers, day, archive=archive)
        if sale and any(r.status != "Пробит" or r.unpaid for r in day_headers):
            raise ODataIssue("invalid_archive_sale")
        for header in day_headers:
            if header.reference in headers:
                raise ODataIssue("invalid_rows")
            headers[header.reference] = header
        for batch in batched((r.reference for r in day_headers), DOCUMENT_BATCH):
            batch_refs = set(batch)
            filter_text = " or ".join(f"Ref_Key eq guid'{ref}'" for ref in batch)
            if item_filter:
                filter_text = f"({filter_text}) and ({item_filter})"
            raw = await _counted_rows(
                client,
                base,
                resource + "_Запасы",
                line_fields,
                filter_text,
                MAX_BATCH_LINES,
            )
            line_count += len(raw)
            if line_count > MAX_WEEK_LINES_PER_KIND * ((days + 6) // 7):
                raise ODataIssue("week_line_limit")
            seen = set()
            for record in raw:
                line = line_type.model_validate(record)
                key = (line.reference, line.number)
                if (
                    line.reference not in batch_refs
                    or key in seen
                    or (items and line.item_key not in items)
                ):
                    raise ODataIssue("invalid_rows")
                seen.add(key)
                lines[line.reference].append(line)
    return headers, lines


async def _catalog_attributes(
    client, base, resource, refs: set[UUID]
) -> dict[UUID, tuple[str, ...]]:
    fields = WEEK_CATALOG_FIELDS[resource]
    types = {}
    for batch in batched(sorted(ref for ref in refs if ref.int), DOCUMENT_BATCH):
        rows = await _counted_rows(
            client,
            base,
            resource,
            fields,
            " or ".join(f"Ref_Key eq guid'{ref}'" for ref in batch),
            len(batch),
        )
        batch_refs = set(batch)
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(fields):
                raise ODataIssue("invalid_rows")
            try:
                ref = UUID(row["Ref_Key"])
            except (TypeError, ValueError, AttributeError):
                raise ODataIssue("invalid_rows") from None
            attributes = tuple(row[field] for field in fields[1:])
            if (
                ref not in batch_refs
                or ref in types
                or not all(isinstance(value, str) for value in attributes)
            ):
                raise ODataIssue("invalid_rows")
            types[ref] = attributes
    return types


async def _compare_sales_register(client, base, entity, start, lines, item_types, sign):
    uuid_pattern = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    recorder_type = f"StandardODATA.{entity}"
    register_totals = defaultdict(lambda: (Decimal(0), Decimal(0)))
    seen = set()
    with localcontext() as context:
        context.prec = 40
        expected = {}
        for ref, document in lines.items():
            included = [
                line for line in document if item_types[line.item_key] in INCLUDED_TYPES
            ]
            if included:
                expected[ref] = (
                    sum((line.total for line in included), Decimal(0)),
                    sum((line.quantity for line in included), Decimal(0)),
                )
        for offset in range(7):
            day = start + timedelta(days=offset)
            end = day + timedelta(days=1)
            raw = await _counted_rows(
                client,
                base,
                SALES_REGISTER,
                SALES_REGISTER_FIELDS,
                f"Period ge datetime'{day}T00:00:00' and Period lt datetime'{end}T00:00:00'"
                f" and Active eq true and Recorder_Type eq '{recorder_type}'",
                MAX_REGISTER_ROWS_PER_DAY,
            )
            for record in raw:
                row = _SalesRegisterRow.model_validate(record)
                refs = re.findall(uuid_pattern, row.recorder, flags=re.IGNORECASE)
                if (
                    len(refs) != 1
                    or row.recorder_type != recorder_type
                    or not row.active
                    or row.period.tzinfo is not None
                    or row.period.date() != day
                ):
                    raise ODataIssue("invalid_register_rows")
                ref = UUID(refs[0])
                key = (ref, row.number)
                if not ref.int or key in seen:
                    raise ODataIssue("invalid_register_rows")
                seen.add(key)
                amount, quantity = register_totals[ref]
                register_totals[ref] = (
                    amount + sign * row.amount,
                    quantity + sign * row.quantity,
                )
    common = expected.keys() & register_totals.keys()
    return RegisterComparison(
        receipt_documents=len(expected),
        register_documents=len(register_totals),
        register_rows=len(seen),
        missing_in_register=len(expected.keys() - common),
        extra_in_register=len(register_totals.keys() - common),
        amount_mismatches=sum(expected[k][0] != register_totals[k][0] for k in common),
        quantity_mismatches=sum(
            expected[k][1] != register_totals[k][1] for k in common
        ),
    )


def _candidate(sale_lines, return_lines, item_types) -> WeekRetailCandidate:
    with localcontext() as context:
        context.prec = 40
        totals = []
        for group in (sale_lines, return_lines):
            included = [
                line
                for lines in group.values()
                for line in lines
                if item_types[line.item_key] in INCLUDED_TYPES
            ]
            money = sum((line.total for line in included), Decimal(0))
            stock_units = sum(
                (
                    line.quantity
                    for line in included
                    if item_types[line.item_key] == STOCK
                ),
                Decimal(0),
            )
            units = sum((line.quantity for line in included), Decimal(0))
            totals.append((money, stock_units, units))
        (sales, sale_stock, sale_units), (returns, return_stock, return_units) = totals
        return WeekRetailCandidate(
            sales_after_exclusions=sales,
            returns_after_exclusions=returns,
            net_revenue=sales - returns,
            sale_documents_with_included_lines=sum(
                any(item_types[line.item_key] in INCLUDED_TYPES for line in lines)
                for lines in sale_lines.values()
            ),
            net_stock_quantity=sale_stock - return_stock,
            net_quantity_including_services=sale_units - return_units,
        )


def _store_candidates(
    sales, returns, item_types, stores
) -> tuple[ODataStoreEvidence, ...]:
    by_kind = []
    for headers, lines in (sales, returns):
        by_store = defaultdict(dict)
        for ref, header in headers.items():
            by_store[header.store_key][ref] = lines[ref]
        by_kind.append(by_store)
    sales_by_store, returns_by_store = by_kind
    return tuple(
        ODataStoreEvidence(
            store_id=store,
            label=" ".join(stores[store][1].split())[:150] or None,
            candidate=_candidate(
                sales_by_store.get(store, {}),
                returns_by_store.get(store, {}),
                item_types,
            ),
        )
        for store in sorted(sales_by_store.keys() | returns_by_store.keys())
    )


def _aggregate_stores(stores: tuple[ODataStoreEvidence, ...]) -> WeekRetailCandidate:
    with localcontext() as context:
        context.prec = 40
        rows = [store.candidate for store in stores]
        sales = sum((row.sales_after_exclusions for row in rows), Decimal(0))
        returns = sum((row.returns_after_exclusions for row in rows), Decimal(0))
        return WeekRetailCandidate(
            sales_after_exclusions=sales,
            returns_after_exclusions=returns,
            net_revenue=sales - returns,
            sale_documents_with_included_lines=sum(
                row.sale_documents_with_included_lines for row in rows
            ),
            net_stock_quantity=sum(
                (row.net_stock_quantity for row in rows), Decimal(0)
            ),
            net_quantity_including_services=sum(
                (row.net_quantity_including_services for row in rows), Decimal(0)
            ),
        )


def _summarize(
    headers: dict[UUID, _Header],
    by_document: dict[UUID, list[_StockLine]],
    rub: bool,
) -> WeekDocumentAudit:
    all_lines = [line for lines in by_document.values() for line in lines]
    with localcontext() as context:
        context.prec = 40
        amount_mismatches = total_mismatches = 0
        if rub:
            for key, header in headers.items():
                lines = by_document.get(key, ())
                amount_mismatches += (
                    sum(line.amount for line in lines) != header.document_amount
                )
                total_mismatches += (
                    sum(line.total for line in lines) != header.document_amount
                )
        return WeekDocumentAudit(
            documents=len(headers),
            stock_lines=len(all_lines),
            documents_without_stock_lines=len(headers) - len(by_document),
            documents_without_store=sum(not h.store_key.int for h in headers.values()),
            distinct_header_stores=len(
                {h.store_key for h in headers.values() if h.store_key.int}
            ),
            lines_without_item=sum(not line.item_key.int for line in all_lines),
            lines_without_store=sum(not line.store_key.int for line in all_lines),
            lines_with_different_store=sum(
                line.store_key.int != 0
                and line.store_key != headers[line.reference].store_key
                for line in all_lines
            ),
            lines_with_negative_quantity=sum(line.quantity < 0 for line in all_lines),
            documents_with_different_stock_amount=amount_mismatches if rub else None,
            documents_with_different_stock_total=total_mismatches if rub else None,
            document_amount_sum=(
                sum((h.document_amount for h in headers.values()), Decimal(0))
                if rub
                else None
            ),
            stock_amount_sum=(
                sum((line.amount for line in all_lines), Decimal(0)) if rub else None
            ),
            stock_total_sum=(
                sum((line.total for line in all_lines), Decimal(0)) if rub else None
            ),
        )


async def read_odata_week_snapshot(
    settings: ODataSettings,
    week_start: date,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    check_register: bool = False,
) -> ODataWeekSnapshot:
    """Прочитать одну закрытую ISO-неделю с детализацией для локальной сверки."""
    today = datetime.now(MOSCOW).date()
    if (
        not settings.enabled
        or week_start.weekday()
        or week_start > today - timedelta(days=7)
    ):
        raise ODataIssue("week_not_enabled")
    return await _read_retail_snapshot(
        settings,
        week_start,
        7,
        transport=transport,
        check_register=check_register,
    )


async def read_odata_report_snapshot(
    settings: ODataSettings, start: date, end: date, *, transport=None
) -> ODataWeekSnapshot:
    """Собрать сверяемую розницу по дням разрешённого отчётного интервала."""
    if not settings.permits_report(start, end) or end >= datetime.now(MOSCOW).date():
        raise ODataIssue("report_period_not_enabled")
    if (end - start).days >= 31:
        raise ODataIssue("report_chunk_too_large")
    return await _read_retail_snapshot(
        settings,
        start,
        (end - start).days + 1,
        archive_2025=settings.uses_archive(start, end),
        transport=transport,
        check_register=False,
    )


async def _read_retail_snapshot(
    settings: ODataSettings,
    start: date,
    days: int,
    *,
    transport,
    check_register: bool,
    archive_2025: bool = False,
) -> ODataWeekSnapshot:
    base = settings.endpoint()
    try:
        async with (
            asyncio.timeout(WEEK_TIMEOUT if days <= 7 else MONTH_TIMEOUT),
            open_odata_client(
                settings, base, transport, weekly=True, register=check_register
            ) as client,
        ):
            sales = await _read_kind(
                client, base, RECEIPTS[0], start, days=days, archive_2025=archive_2025
            )
            returns = await _read_kind(
                client, base, RECEIPTS[1], start, days=days, archive_2025=archive_2025
            )
            groups = (sales, returns)
            rub = await is_rub(
                client,
                base,
                {h.currency_key for group, _ in groups for h in group.values()},
            )
            item_refs = {
                line.item_key
                for _, group in groups
                for rows in group.values()
                for line in rows
            }
            store_refs = {h.store_key for group, _ in groups for h in group.values()}
            items = await _catalog_attributes(client, base, ITEM_RESOURCE, item_refs)
            item_types = {ref: kind for ref, (kind,) in items.items()}
            stores_info = await _catalog_attributes(
                client, base, STORE_RESOURCE, store_refs
            )
            register_result = None
            if (
                check_register
                and rub
                and all(
                    item_types.get(ref) in INCLUDED_TYPES | {GIFT_CERTIFICATE}
                    for ref in item_refs
                )
            ):
                sale_check = await _compare_sales_register(
                    client, base, RECEIPTS[0], start, sales[1], item_types, 1
                )
                return_check = await _compare_sales_register(
                    client, base, RECEIPTS[1], start, returns[1], item_types, -1
                )
                register_result = ODataSalesRegisterCheck(
                    status="matched"
                    if sale_check.matched and return_check.matched
                    else "mismatch",
                    week_start=start,
                    sales=sale_check,
                    returns=return_check,
                )
    except ValidationError:
        raise ODataIssue("invalid_rows") from None
    except TimeoutError:
        raise ODataIssue("week_timeout") from None
    sale_audit, return_audit = (_summarize(*group, rub) for group in groups)
    audits = (sale_audit, return_audit)
    issues = []
    if not rub:
        issues.append("currency_not_confirmed")
    if any(
        item_types.get(ref) not in INCLUDED_TYPES | {GIFT_CERTIFICATE}
        for ref in item_refs
    ):
        issues.append("item_type_not_confirmed")
    if any(stores_info.get(ref, (None,))[0] != RETAIL for ref in store_refs):
        issues.append("retail_store_not_confirmed")
    if any(
        audit.documents_without_stock_lines
        or audit.lines_with_negative_quantity
        or audit.lines_with_different_store
        or audit.documents_with_different_stock_total
        for audit in audits
    ):
        issues.append("stock_lines_not_reconciled")
    stores = (
        _store_candidates(sales, returns, item_types, stores_info)
        if not issues
        else None
    )
    return ODataWeekSnapshot(
        audit=ODataWeekAudit(
            week_start=start,
            week_end_exclusive=start + timedelta(days=days),
            currency="RUB" if rub else None,
            sales=sale_audit,
            returns=return_audit,
            candidate=_aggregate_stores(stores) if stores is not None else None,
            candidate_issues=tuple(issues),
        ),
        stores=stores,
        register_check=register_result if not issues else None,
    )


async def read_odata_week_audit(
    settings: ODataSettings,
    week_start: date,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ODataWeekAudit:
    """Вернуть только диагностические агрегаты, без ID торговых точек."""
    snapshot = await read_odata_week_snapshot(settings, week_start, transport=transport)
    return snapshot.audit
