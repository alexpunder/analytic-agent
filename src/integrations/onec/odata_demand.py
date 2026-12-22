"""Подготовить локальные недельные входы прогноза по розничным чекам 1С."""

import asyncio
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Literal
from uuid import UUID

import httpx
from pydantic import Field, StrictBool, ValidationError

from src.analytics.demand_history import (
    ONEC_HISTORY_REVISION_PREFIX,
    DemandCoverage,
    DemandHistoryInput,
    DemandMovement,
    DemandWeekIssue,
    build_demand_history,
)
from src.analytics.wb_weekly import MOSCOW
from src.integrations.onec.odata import (
    DEMAND_ITEM_FIELDS,
    DEMAND_LINE_FIELDS,
    DEMAND_REGISTER_FIELDS,
    DEMAND_UNIT_FIELDS,
    DEMAND_UNIT_RESOURCE,
    ITEM_RESOURCE,
    RECEIPTS,
    SALES_REGISTER,
    STORE_RESOURCE,
    ODataIssue,
    ODataSettings,
    open_odata_client,
)
from src.integrations.onec.odata_week import (
    RETAIL,
    STOCK,
    WEEK_TIMEOUT,
    _catalog_attributes,
    _counted_rows,
    _read_kind,
    _SalesRegisterRow,
    _StockLine,
)
from src.reports.owners.base import Contract

MAX_PILOT_WEEKS = 16
MAX_REPORT_HISTORY_WEEKS = 104
MAX_PILOT_ITEMS = 6
UNIT_TYPE = f"StandardODATA.{DEMAND_UNIT_RESOURCE}"


class _DemandLine(_StockLine):
    variant_key: UUID = Field(validation_alias="Характеристика_Key")
    unit_key: UUID = Field(validation_alias="ЕдиницаИзмерения")
    unit_type: str = Field(validation_alias="ЕдиницаИзмерения_Type")
    bundle_key: UUID = Field(validation_alias="НоменклатураНабора_Key")


class _DemandItem(Contract):
    reference: UUID = Field(validation_alias="Ref_Key")
    description: str = Field(default="", validation_alias="Description")
    kind: str = Field(validation_alias="ТипНоменклатуры")
    category: UUID = Field(validation_alias="КатегорияНоменклатуры_Key")
    unit: UUID = Field(validation_alias="ЕдиницаИзмерения_Key")
    uses_unit_sets: StrictBool = Field(
        validation_alias="ИспользоватьНаборыЕдиницИзмерения"
    )


class _DemandUnit(Contract):
    reference: UUID = Field(validation_alias="Ref_Key")
    code: str = Field(validation_alias="Code")
    description: str = Field(validation_alias="Description")


class _DemandRegisterRow(_SalesRegisterRow):
    item_key: UUID = Field(validation_alias="Номенклатура_Key")
    variant_key: UUID = Field(validation_alias="Характеристика_Key")


def _key_filter(keys: frozenset[UUID]) -> str:
    return " or ".join(f"Ref_Key eq guid'{key}'" for key in sorted(keys))


async def _read_items(
    client: httpx.AsyncClient, base: str, keys: frozenset[UUID]
) -> dict[UUID, _DemandItem]:
    records = await _counted_rows(
        client, base, ITEM_RESOURCE, DEMAND_ITEM_FIELDS, _key_filter(keys), len(keys)
    )
    items = [_DemandItem.model_validate(record) for record in records]
    if (
        len(items) != len(keys)
        or {item.reference for item in items} != keys
        or len({item.category for item in items}) != 1
        or any(
            item.kind != STOCK
            or not item.category.int
            or not item.unit.int
            or item.uses_unit_sets
            for item in items
        )
    ):
        raise ODataIssue("demand_items_not_comparable")
    unit_keys = frozenset(item.unit for item in items)
    records = await _counted_rows(
        client,
        base,
        DEMAND_UNIT_RESOURCE,
        DEMAND_UNIT_FIELDS,
        _key_filter(unit_keys),
        len(unit_keys),
    )
    units = [_DemandUnit.model_validate(record) for record in records]
    if (
        len(units) != len(unit_keys)
        or {unit.reference for unit in units} != unit_keys
        or any(
            unit.description.strip().casefold() not in {"шт", "шт.", "штука"}
            for unit in units
        )
    ):
        raise ODataIssue("demand_piece_unit_not_confirmed")
    return {item.reference: item for item in items}


def _normalize_movement(
    kind: Literal["sale", "return"], day: date, line: _DemandLine, unit: UUID
) -> DemandMovement:
    if (
        line.unit_type != UNIT_TYPE
        or line.unit_key != unit
        or line.bundle_key.int
        or line.quantity < 0
        or line.quantity != line.quantity.to_integral_value()
    ):
        raise ODataIssue("demand_line_quantity_not_comparable")
    row_id = sha256(f"{kind}:{line.reference}:{line.number}".encode()).hexdigest()
    return DemandMovement(
        row_id=row_id,
        sku=f"{line.item_key}:{line.variant_key}",
        day=day,
        kind=kind,
        units=line.quantity,
    )


async def _read_week(
    client: httpx.AsyncClient,
    base: str,
    week: date,
    items: dict[UUID, _DemandItem],
    store_types: dict[UUID, str],
) -> tuple[bool, list[DemandMovement]]:
    movements = []
    retail_seen = False
    for kind, resource in zip(("sale", "return"), RECEIPTS, strict=True):
        headers, documents = await _read_kind(
            client,
            base,
            resource,
            week,
            line_type=_DemandLine,
            line_fields=DEMAND_LINE_FIELDS,
            items=frozenset(items),
        )
        unknown = {header.store_key for header in headers.values()} - store_types.keys()
        fetched = await _catalog_attributes(client, base, STORE_RESOURCE, unknown)
        if fetched.keys() != unknown:
            raise ODataIssue("demand_store_types_not_confirmed")
        store_types.update({key: value[0] for key, value in fetched.items()})
        retail_seen |= kind == "sale" and any(
            store_types[header.store_key] == RETAIL for header in headers.values()
        )
        for reference, lines in documents.items():
            header = headers[reference]
            if store_types[header.store_key] != RETAIL:
                continue
            for line in lines:
                if not isinstance(line, _DemandLine) or (
                    line.store_key.int and line.store_key != header.store_key
                ):
                    raise ODataIssue("demand_line_store_not_confirmed")
                movements.append(
                    _normalize_movement(
                        kind, header.timestamp.date(), line, items[line.item_key].unit
                    )
                )
    return retail_seen, movements


async def read_odata_demand_history(
    settings: ODataSettings,
    keys: frozenset[UUID],
    start: date,
    end_exclusive: date,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    extended: bool = False,
) -> DemandHistoryInput:
    """Читать только указанные товары, отделяя отсутствие покрытия от нуля продаж."""
    closed_boundary = datetime.now(MOSCOW).date()
    closed_boundary -= timedelta(days=closed_boundary.weekday())
    weeks = (end_exclusive - start).days // 7
    if (
        not settings.enabled
        or not 1 <= len(keys) <= MAX_PILOT_ITEMS
        or any(not key.int for key in keys)
        or start.weekday()
        or end_exclusive.weekday()
        or end_exclusive > closed_boundary
        or not 1 <= weeks <= (MAX_REPORT_HISTORY_WEEKS if extended else MAX_PILOT_WEEKS)
    ):
        raise ODataIssue("demand_history_scope_not_enabled")
    base = settings.endpoint()
    movements = []
    seen_skus: set[str] = set()
    coverage = []
    issues = []
    store_types: dict[UUID, str] = {}
    try:
        async with open_odata_client(
            settings, base, transport, weekly=True, demand_history=True
        ) as client:
            items = await _read_items(client, base, keys)
            for offset in range(weeks):
                week = start + timedelta(weeks=offset)
                try:
                    async with asyncio.timeout(WEEK_TIMEOUT):
                        retail_seen, week_movements = await _read_week(
                            client, base, week, items, store_types
                        )
                except TimeoutError:
                    issues.append(DemandWeekIssue(week_start=week, code="week_timeout"))
                    continue
                except ODataIssue as exc:
                    if exc.code not in {
                        "transport",
                        "byte_limit",
                        "incomplete_collection",
                        "week_line_limit",
                    } and (
                        exc.http_status is None
                        or exc.http_status not in {429, 502, 503, 504}
                    ):
                        raise
                    issues.append(DemandWeekIssue(week_start=week, code=exc.code))
                    continue
                movements.extend(week_movements)
                seen_skus.update(movement.sku for movement in week_movements)
                if retail_seen:
                    coverage.extend(
                        DemandCoverage(sku=sku, week_start=week)
                        for sku in sorted(seen_skus)
                    )
    except ValidationError:
        raise ODataIssue("invalid_demand_rows") from None
    if not seen_skus:
        raise ODataIssue("demand_no_retail_movements")
    captured_at = datetime.now(UTC)
    return DemandHistoryInput(
        source_revision=f"{ONEC_HISTORY_REVISION_PREFIX}{captured_at.isoformat()}",
        captured_at=captured_at,
        mode="observed",
        channel="retail",
        skus=tuple(sorted(seen_skus)),
        labels={
            sku: label
            for sku in seen_skus
            if (label := items[UUID(sku.split(":")[0])].description.strip()[:500])
        },
        start=start,
        end_exclusive=end_exclusive,
        movements=tuple(movements),
        complete_weeks=tuple(coverage),
        week_issues=tuple(issues),
    )


async def compare_demand_week_with_register(
    settings: ODataSettings,
    data: DemandHistoryInput,
    week: date,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Сверить продажи и возвраты в штуках отдельно для каждого покрытого SKU."""
    expected = {
        row.sku: (row.sold_units, row.returned_units)
        for row in build_demand_history(data).weeks
        if row.week_start == week and row.net_units is not None
    }
    if (
        not settings.enabled
        or data.mode != "observed"
        or data.channel != "retail"
        or not expected
    ):
        raise ODataIssue("demand_register_scope_not_enabled")
    try:
        items = {UUID(sku.split(":")[0]) for sku in expected}
    except ValueError:
        raise ODataIssue("invalid_demand_rows") from None
    if len(items) > MAX_PILOT_ITEMS or week > datetime.now(MOSCOW).date() - timedelta(
        days=7
    ):
        raise ODataIssue("demand_register_scope_not_enabled")
    item_filter = " or ".join(
        f"Номенклатура_Key eq guid'{item}'" for item in sorted(items)
    )
    end = week + timedelta(days=7)
    base = settings.endpoint()
    totals: defaultdict[tuple[str, int], Decimal] = defaultdict(Decimal)
    try:
        async with (
            asyncio.timeout(WEEK_TIMEOUT),
            open_odata_client(
                settings,
                base,
                transport,
                weekly=True,
                register=True,
                demand_history=True,
            ) as client,
        ):
            for index, resource in enumerate(RECEIPTS):
                recorder_type = f"StandardODATA.{resource}"
                raw = await _counted_rows(
                    client,
                    base,
                    SALES_REGISTER,
                    DEMAND_REGISTER_FIELDS,
                    f"Period ge datetime'{week}T00:00:00' and Period lt datetime'{end}T00:00:00'"
                    f" and Active eq true and Recorder_Type eq '{recorder_type}' and ({item_filter})",
                    2000,
                )
                seen = set()
                with localcontext() as context:
                    context.prec = 48
                    for record in raw:
                        row = _DemandRegisterRow.model_validate(record)
                        key = (row.recorder, row.number)
                        quantity = row.quantity if index == 0 else -row.quantity
                        if (
                            key in seen
                            or not row.active
                            or row.recorder_type != recorder_type
                            or row.period.tzinfo is not None
                            or not week <= row.period.date() < end
                            or row.item_key not in items
                            or quantity < 0
                        ):
                            raise ODataIssue("invalid_demand_register_rows")
                        seen.add(key)
                        sku = f"{row.item_key}:{row.variant_key}"
                        if sku in expected:
                            totals[sku, index] += quantity
    except ValidationError:
        raise ODataIssue("invalid_demand_register_rows") from None
    except TimeoutError:
        raise ODataIssue("demand_register_timeout") from None
    return all(
        (totals[sku, 0], totals[sku, 1]) == counts for sku, counts in expected.items()
    )
