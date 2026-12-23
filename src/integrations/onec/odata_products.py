"""Товарные штуки по каналам и топ розницы с интернет-магазином."""

import hashlib
from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from itertools import batched
from uuid import UUID

from pydantic import Field, ValidationError

from src.integrations.onec.odata import (
    BARCODE_FIELDS,
    BARCODE_RESOURCE,
    DEMAND_UNIT_FIELDS,
    DEMAND_UNIT_RESOURCE,
    ITEM_RESOURCE,
    PRODUCT_CATALOG_FIELDS,
    PRODUCT_LINE_FIELDS,
    RECEIPTS,
    SHIPMENT_RESOURCE,
    ODataIssue,
    ODataSettings,
    is_rub,
    open_odata_client,
)
from src.integrations.onec.odata_shipments import ShipmentProfile, read_shipment_headers
from src.integrations.onec.odata_week import (
    DOCUMENT_BATCH,
    GIFT_CERTIFICATE,
    MAX_BATCH_LINES,
    MAX_WEEK_LINES_PER_KIND,
    SERVICE,
    STOCK,
    _counted_rows,
    _read_kind,
    _StockLine,
)
from src.reports.owners.base import Contract, Exact
from src.reports.owners.constants import TOP_PRODUCTS, ChannelId
from src.reports.owners.models import DateSpan

PRODUCTS_VERSION = "onec-odata-weekly-products-v2"
CLASSIFIER_TYPE = "StandardODATA.Catalog_КлассификаторЕдиницИзмерения"
AGGREGATE_PRODUCT_LABELS = frozenset({"диффузор", "свеча ароматическая"})
NON_RETAIL_PRODUCT_FOLDERS = frozenset({"сырье для производства", "комплектующие"})


class _Line(_StockLine):
    unit: UUID = Field(validation_alias="ЕдиницаИзмерения")
    unit_type: str = Field(validation_alias="ЕдиницаИзмерения_Type")


class _Item(Contract):
    article: str | None = Field(default=None, validation_alias="Артикул")
    id: UUID = Field(validation_alias="Ref_Key")
    label: str = Field(validation_alias="Description")
    parent: UUID = Field(validation_alias="Parent_Key")
    kind: str | None = Field(validation_alias="ТипНоменклатуры")
    unit: UUID | None = Field(validation_alias="ЕдиницаИзмерения_Key")


class ProductRank(Contract):
    id: UUID
    label: str
    revenue: Exact
    units: Exact


class CostSale(Contract):
    channel: ChannelId
    item: UUID
    label: str
    kind: str
    group: str = ""
    article: str = ""
    cost: Exact | None = None
    returned: Exact | None = None
    daily: dict[date, Exact] = Field(default_factory=dict)
    daily_units: dict[date, Exact] = Field(default_factory=dict)
    coffee: bool
    revenue: Exact
    units: Exact | None


class WeeklyProducts(Contract):
    content_id: str
    quantities: dict[ChannelId, Exact]
    top: tuple[ProductRank, ...]
    sales: tuple[CostSale, ...] = ()
    ranked: tuple[ProductRank, ...] = ()
    ranking_complete: bool = False


async def _by_key(client, base, resource, projection, keys, limit):
    for batch in batched(sorted(keys), DOCUMENT_BATCH):
        condition = " or ".join(f"Ref_Key eq guid'{key}'" for key in batch)
        try:
            rows = await _counted_rows(
                client, base, resource, projection, condition, limit
            )
        except ODataIssue as exc:
            if len(batch) < 2 or exc.code not in {
                "byte_limit",
                "incomplete_collection",
            }:
                raise
            mid = len(batch) // 2
            for half in (batch[:mid], batch[mid:]):
                async for row in _by_key(
                    client, base, resource, projection, half, limit
                ):
                    yield row
            continue
        for row in rows:
            if UUID(row["Ref_Key"]) not in batch:
                raise ODataIssue("product_rows_outside_scope")
            yield row


async def _catalog(client, base, keys):
    items = {}
    frontier = keys
    for _ in range(12):
        if not frontier:
            return items
        async for row in _by_key(
            client,
            base,
            ITEM_RESOURCE,
            PRODUCT_CATALOG_FIELDS,
            frontier,
            DOCUMENT_BATCH,
        ):
            item = _Item.model_validate(row)
            if item.id in items:
                raise ODataIssue("duplicate_product_catalog_key")
            items[item.id] = item
        if not frontier <= items.keys():
            raise ODataIssue("product_catalog_incomplete")
        frontier = {
            item.parent
            for item in items.values()
            if item.parent.int and item.parent not in items
        }
    raise ODataIssue("product_catalog_depth")


def _ancestors(item, catalog):
    seen = set()
    while item.parent.int:
        if item.parent in seen:
            raise ODataIssue("product_catalog_cycle")
        seen.add(item.parent)
        item = catalog[item.parent]
        yield item


def _rankable(item, catalog, excluded_folders):
    label = " ".join(item.label.casefold().replace("ё", "е").split())
    return label not in AGGREGATE_PRODUCT_LABELS and all(
        folder.id not in excluded_folders
        and " ".join(folder.label.casefold().replace("ё", "е").split())
        not in NON_RETAIL_PRODUCT_FOLDERS
        for folder in _ancestors(item, catalog)
    )


async def _invoice_lines(client, base, period, rule, archive_2025):
    invoices = await read_shipment_headers(
        client, base, period, rule, archive_2025=archive_2025
    )
    lines = []
    async for row in _by_key(
        client,
        base,
        SHIPMENT_RESOURCE + "_Запасы",
        PRODUCT_LINE_FIELDS,
        invoices,
        MAX_BATCH_LINES,
    ):
        if len(lines) >= MAX_WEEK_LINES_PER_KIND * (
            ((period.end - period.start).days + 7) // 7
        ):
            raise ODataIssue("week_line_limit")
        lines.append(_Line.model_validate(row))
    covered = {r.reference for r in lines}
    if any(
        invoice.amount and id_ not in covered for id_, invoice in invoices.items()
    ) or len({(r.reference, r.number) for r in lines}) != len(lines):
        raise ODataIssue("shipment_product_coverage")
    return lines, {k: v.date.date() for k, v in invoices.items()}


async def read_weekly_products(
    settings: ODataSettings,
    period: DateSpan,
    profile: ShipmentProfile,
    *,
    transport=None,
) -> WeeklyProducts:
    """Считать только закрытую разрешённую неделю; исходные строки не сохраняются."""
    if not settings.permits_report(period.start, period.end):
        raise ODataIssue("week_not_enabled")
    base = settings.endpoint()
    archive = settings.uses_archive(period.start, period.end)
    quantities = defaultdict(Decimal)
    revenue = defaultdict(Decimal)
    ranked_units = defaultdict(Decimal)
    sales_money = defaultdict(Decimal)
    sales_units = defaultdict(Decimal)
    non_piece = set()
    groups = []
    dates = {}
    daily = defaultdict(lambda: defaultdict(Decimal))
    daily_units = defaultdict(lambda: defaultdict(Decimal))
    returned = defaultdict(Decimal)
    try:
        async with open_odata_client(
            settings, base, transport, weekly=True, shipments=True, products=True
        ) as client:
            for kind, sign in zip(RECEIPTS, (1, -1), strict=True):
                headers, lines = await _read_kind(
                    client,
                    base,
                    kind,
                    period.start,
                    days=(period.end - period.start).days + 1,
                    archive_2025=archive,
                    line_type=_Line,
                    line_fields=PRODUCT_LINE_FIELDS,
                )
                if headers.keys() != lines.keys() or (
                    headers
                    and not await is_rub(
                        client, base, {r.currency_key for r in headers.values()}
                    )
                ):
                    raise ODataIssue("receipt_product_coverage")
                dates.update({k: v.timestamp.date() for k, v in headers.items()})
                groups.append(
                    (
                        ChannelId.RETAIL,
                        sign,
                        [row for rows in lines.values() for row in rows],
                    )
                )
            for rule in profile.rules:
                lines, invoice_dates = await _invoice_lines(
                    client, base, period, rule, archive
                )
                dates.update(invoice_dates)
                groups.append(
                    (
                        ChannelId(rule.domain),
                        1,
                        lines,
                    )
                )
            items = await _catalog(
                client, base, {row.item_key for _, _, rows in groups for row in rows}
            )
            keys = {item.unit for item in items.values() if item.unit and item.unit.int}
            units = {
                UUID(row["Ref_Key"]): str(row["Code"])
                async for row in _by_key(
                    client,
                    base,
                    DEMAND_UNIT_RESOURCE,
                    DEMAND_UNIT_FIELDS,
                    keys,
                    DOCUMENT_BATCH,
                )
            }
    except ODataIssue:
        raise
    except (ValueError, TypeError, KeyError):
        raise ODataIssue("invalid_product_rows") from None

    with localcontext() as precision:
        precision.prec = 64
        eligibility = {}
        for channel, sign, rows in groups:
            quantities[channel] += 0
            for row in rows:
                item = items[row.item_key]
                if item.kind is None:
                    raise ODataIssue("product_type_unconfirmed")
                key = (channel, item.id)
                if channel != ChannelId.RETAIL or item.kind in {STOCK, SERVICE}:
                    sales_money[key] += sign * row.total
                    daily[key][dates[row.reference]] += sign * row.total
                if item.kind != STOCK:
                    non_piece.add(key)
                    continue
                if item.unit is None or item.unit not in units or row.quantity < 0:
                    raise ODataIssue("product_unit_unconfirmed")
                if units[item.unit] != "796":
                    non_piece.add(key)
                    continue
                if row.unit != item.unit or row.unit_type != CLASSIFIER_TYPE:
                    raise ODataIssue("product_unit_conversion_required")
                quantities[channel] += sign * row.quantity
                sales_units[key] += sign * row.quantity
                daily_units[key][dates[row.reference]] += sign * row.quantity
                if sign < 0:
                    returned[key] += row.quantity
                if channel in (ChannelId.RETAIL, ChannelId.ONLINE):
                    if item.id not in eligibility:
                        eligibility[item.id] = _rankable(
                            item, items, profile.product_exclusion_folders
                        )
                    if eligibility[item.id]:
                        revenue[item.id] += sign * row.total
                        ranked_units[item.id] += sign * row.quantity
        candidates = sorted(revenue, key=lambda id_: (-revenue[id_], id_))
        ranking_complete = ChannelId.ONLINE in quantities and bool(
            profile.product_exclusion_folders
        )
        ranked = (
            tuple(
                ProductRank(
                    id=id_,
                    label=items[id_].label,
                    revenue=revenue[id_],
                    units=ranked_units[id_],
                )
                for id_ in candidates
            )
            if ranking_complete
            else ()
        )
        sales = tuple(
            CostSale(
                channel=channel,
                item=id_,
                label=items[id_].label,
                article=items[id_].article or "",
                group=next((x.label for x in _ancestors(items[id_], items)), ""),
                daily=dict(daily[channel, id_]),
                daily_units=dict(daily_units[channel, id_]),
                returned=returned[channel, id_]
                if channel == ChannelId.RETAIL and (channel, id_) not in non_piece
                else None,
                kind=items[id_].kind or "",
                coffee=any(
                    folder.label.strip().casefold()
                    in {
                        "кофейни",
                        "horeca",
                        "продукция кофейни",
                        "сырье, товары для кофейни",
                        "товары для перепродажи для кофейни",
                    }
                    for folder in _ancestors(items[id_], items)
                ),
                revenue=amount,
                units=None
                if (channel, id_) in non_piece
                else sales_units[channel, id_],
            )
            for (channel, id_), amount in sorted(sales_money.items())
        )
        content = repr(
            (
                sorted(quantities.items()),
                tuple(r.model_dump_json() for r in ranked),
                tuple(r.model_dump_json() for r in sales),
            )
        )
        return WeeklyProducts(
            content_id=hashlib.sha256(content.encode()).hexdigest(),
            quantities=quantities,
            top=tuple(row for row in ranked if row.revenue > 0)[:TOP_PRODUCTS],
            sales=sales,
            ranked=ranked,
            ranking_complete=ranking_complete,
        )


async def barcode_matches(settings, barcode):
    """Только точный штрихкод. Список упаковок не подтверждает единицу товара."""
    if (
        not settings.enabled
        or not barcode.isascii()
        or not barcode.isdigit()
        or not 8 <= len(barcode) <= 14
    ):
        raise ODataIssue("invalid_barcode")
    base = settings.endpoint()
    async with open_odata_client(settings, base, weekly=True, products=True) as client:
        rows = await _counted_rows(
            client,
            base,
            BARCODE_RESOURCE,
            BARCODE_FIELDS,
            f"DeletionMark eq false and ЗначениеШтрихкода eq '{barcode}'",
            30,
        )
    return [
        (str(UUID(r["Номенклатура_Key"])), UUID(r["Характеристика_Key"]))
        for r in rows
        if r.get("ЗначениеШтрихкода") == barcode and r.get("DeletionMark") is False
    ]
