"""Выпуск готовых изделий и отдельный счётчик сборок по заказам производства."""

import hashlib
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field, StrictBool, ValidationError, model_validator

from src.core.config import PROJECT_ROOT
from src.integrations.onec.odata import (
    ASSEMBLY_FIELDS,
    ASSEMBLY_ITEM_FIELDS,
    ASSEMBLY_PRODUCT_FIELDS,
    ASSEMBLY_PRODUCTS,
    ASSEMBLY_RESOURCE,
    DEMAND_UNIT_FIELDS,
    DEMAND_UNIT_RESOURCE,
    ITEM_RESOURCE,
    ODataIssue,
    ODataSettings,
    document_state,
    open_odata_client,
    report_intervals,
)
from src.integrations.onec.odata_week import _counted_rows
from src.reports.owners.base import Contract, Exact
from src.reports.owners.models import DateSpan

ASSEMBLIES_VERSION = "onec-odata-production-assemblies-v1"
MAX_ASSEMBLIES = 500
EMPTY_GUID = UUID(int=0)
PIECES_VERSION = "onec-odata-production-pieces-v3"
AREAS = {"candles": "Свечи", "diffusers": "Диффузоры", "body": "ГШБ"}
Area = Literal["candles", "diffusers", "body"]
Assignment = Area | Literal["excluded"]


class _Assembly(Contract):
    id: UUID = Field(alias="Ref_Key")
    date: datetime = Field(alias="Date")
    posted: StrictBool = Field(alias="Posted")
    deleted: StrictBool = Field(alias="DeletionMark")
    operation: str = Field(alias="ВидОперации")
    order_id: UUID = Field(alias="ЗаказНаПроизводство_Key")


class AssemblySnapshot(Contract):
    count: int
    content_id: str
    output: dict[Area, int] | None = None
    untallied_rows: int = Field(default=0, ge=0)


class ProductionProfile(Contract):
    scope_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    folders: dict[UUID, Assignment] = Field(min_length=1, max_length=100)
    items: dict[UUID, Assignment] = Field(default_factory=dict, max_length=100)

    @model_validator(mode="after")
    def covers_areas(self):
        if not AREAS.keys() <= set(self.folders.values()):
            raise ValueError("Профиль должен охватывать все три участка")
        return self


class _Product(Contract):
    document: UUID = Field(alias="Ref_Key")
    number: int = Field(alias="LineNumber", ge=1)
    item: UUID = Field(alias="Номенклатура_Key")
    quantity: Exact = Field(alias="Количество", ge=0)
    unit: UUID = Field(alias="ЕдиницаИзмерения")
    unit_type: str = Field(alias="ЕдиницаИзмерения_Type")


class _Item(Contract):
    label: str = Field(alias="Description", min_length=1)
    id: UUID = Field(alias="Ref_Key")
    folder: UUID = Field(alias="Parent_Key")
    unit: UUID = Field(alias="ЕдиницаИзмерения_Key")


def load_production_profile(
    path: Path | None, scope_key: str
) -> ProductionProfile | None:
    if path is None:
        return None
    try:
        profile = ProductionProfile.model_validate_json(
            (PROJECT_ROOT / path).read_bytes()
        )
    except (OSError, ValidationError):
        raise ODataIssue("invalid_production_profile") from None
    if profile.scope_key != scope_key:
        raise ODataIssue("production_profile_scope")
    return profile


async def _by_keys(client, base, resource, projection, keys):
    rows = []
    keys = sorted(set(keys))
    for offset in range(0, len(keys), 15):
        condition = " or ".join(
            f"Ref_Key eq guid'{key}'" for key in keys[offset : offset + 15]
        )
        rows.extend(
            await _counted_rows(client, base, resource, projection, condition, 2000)
        )
    return rows


def production_area(
    label: str, folder: Assignment | None, explicit: Assignment | None = None
) -> Assignment | None:
    """Категория изделия из начала названия, без поиска по аромату и заказчику."""
    head = " ".join(label.casefold().replace("ё", "е").split()).removeprefix("архив ")
    if re.match(
        r"^(?:п/?ф|полуфабрикат|набор|палочки|услуга|тар|индивидуальная этикетка|основа для|ваза под диффузор)\b",
        head,
    ):
        return "excluded"
    if explicit is not None:
        return explicit
    if folder == "excluded":
        return folder
    if re.match(
        r"^(?:(?:тестер |след )?(?:авто)?диффузор|жидкость для (?:аромамашины|аромастанции))\b",
        head,
    ):
        return "diffusers"
    if re.match(
        r"^(?:крем|мыло|жидкое мыло|лосьон|бальзам|шампунь|гель для душа|антисептик|мист)\b",
        head,
    ):
        return "body"
    if re.match(
        r"^(?:свеча|(?:темная|светлая) \d+[,]? свеча|(?:плитка )?саше)\b", head
    ):
        return "candles"
    return folder


async def _folder_areas(client, base, folders, profile):
    parents = {}
    labels = {}
    frontier = set(folders) - profile.folders.keys() - {EMPTY_GUID}
    for _ in range(12):
        if not frontier:
            break
        rows = await _by_keys(
            client, base, ITEM_RESOURCE, ASSEMBLY_ITEM_FIELDS, frontier
        )
        for raw in rows:
            folder_id, parent = UUID(raw["Ref_Key"]), UUID(raw["Parent_Key"])
            if folder_id not in frontier or folder_id in parents:
                raise ODataIssue("invalid_assembly_catalog_folders")
            parents[folder_id] = parent
            labels[folder_id] = raw.get("Description", "").casefold()
        frontier = (
            {parents[key] for key in frontier if key in parents}
            - profile.folders.keys()
            - parents.keys()
            - {EMPTY_GUID}
        )
    areas = {}
    for folder in folders:
        current, visited = folder, []
        while current in parents and current not in visited:
            visited.append(current)
            current = parents[current]
        area = profile.folders.get(current)
        if area is None:
            for ancestor in visited:
                title = labels[ancestor]
                if title == "гшб":
                    area = "body"
                    break
                if title.startswith("свеча в "):
                    area = "candles"
                    break
        areas[folder] = area
    return areas


async def _finished_products(client, base, assembly_ids, profile, allow_partial):
    products = [
        _Product.model_validate(row)
        for row in await _by_keys(
            client, base, ASSEMBLY_PRODUCTS, ASSEMBLY_PRODUCT_FIELDS, assembly_ids
        )
    ]
    if {r.document for r in products} != set(assembly_ids) or len(
        {(r.document, r.number) for r in products}
    ) != len(products):
        raise ODataIssue("assembly_product_coverage")
    keys = {r.item for r in products}
    catalog = [
        _Item.model_validate(row)
        for row in await _by_keys(
            client, base, ITEM_RESOURCE, ASSEMBLY_ITEM_FIELDS, keys
        )
    ]
    items = {r.id: r for r in catalog}
    if items.keys() != keys or len(items) != len(catalog):
        raise ODataIssue("assembly_item_coverage")
    units = await _by_keys(
        client,
        base,
        DEMAND_UNIT_RESOURCE,
        DEMAND_UNIT_FIELDS,
        {r.unit for r in catalog},
    )
    piece_keys = {UUID(row["Ref_Key"]) for row in units if str(row["Code"]) == "796"}
    areas = await _folder_areas(
        client, base, {item.folder for item in catalog}, profile
    )
    values = dict.fromkeys(AREAS, 0)
    untallied = 0
    for row in products:
        item = items[row.item]
        area = production_area(
            item.label, areas[item.folder], profile.items.get(row.item)
        )
        if area == "excluded":
            continue
        if (
            area is None
            or row.unit != item.unit
            or row.unit not in piece_keys
            or row.unit_type != "StandardODATA.Catalog_КлассификаторЕдиницИзмерения"
            or row.quantity != row.quantity.to_integral_value()
        ):
            if not allow_partial:
                raise ODataIssue("unmapped_assembly_product_or_unit")
            untallied += 1
            continue
        values[area] += int(row.quantity)
    identity = (
        profile.model_dump_json()
        + repr(sorted((str(x.id), x.label, areas[x.folder]) for x in catalog))
        + "\n"
        + "\n".join(
            r.model_dump_json()
            for r in sorted(products, key=lambda row: (row.document, row.number))
        )
    )
    return values, identity, untallied


async def read_assembly_count(
    settings: ODataSettings,
    period: DateSpan,
    *,
    transport=None,
    profile: ProductionProfile | None = None,
    allow_partial_output: bool = False,
) -> AssemblySnapshot:
    """Прочитать проведённые сборки и штучный выпуск по участкам разрешённой недели."""
    if not settings.permits_report(period.start, period.end):
        raise ODataIssue("week_not_enabled")
    base = settings.endpoint()
    seen = {}
    linked_count = 0
    output = None
    identity = ""
    untallied = 0
    try:
        async with open_odata_client(
            settings, base, transport, assemblies=True
        ) as client:
            for first, through, archive in report_intervals(
                period.start,
                period.end,
                7,
                settings.uses_archive(period.start, period.end),
            ):
                # Выпуск включает готовую продукцию без заказа. Счётчик
                # документов по заказам сохраняет прежнюю, более узкую базу.
                linked_filter = (
                    ""
                    if profile
                    else f" and ЗаказНаПроизводство_Key ne guid'{EMPTY_GUID}'"
                )
                condition = (
                    f"{document_state(archive)} and ВидОперации eq 'Сборка'"
                    f"{linked_filter}"
                    f" and Date ge datetime'{first}T00:00:00'"
                    f" and Date lt datetime'{through + timedelta(days=1)}T00:00:00'"
                )
                raw = await _counted_rows(
                    client,
                    base,
                    ASSEMBLY_RESOURCE,
                    ASSEMBLY_FIELDS,
                    condition,
                    MAX_ASSEMBLIES,
                )
                for data in raw:
                    row = _Assembly.model_validate(data)
                    if (
                        row.id in seen
                        or row.posted == archive
                        or row.deleted != archive
                        or row.operation != "Сборка"
                        or (profile is None and row.order_id == EMPTY_GUID)
                        or not first <= row.date.date() <= through
                    ):
                        raise ODataIssue("invalid_assembly_rows")
                    seen[row.id] = row.model_dump_json()
                    linked_count += int(row.order_id != EMPTY_GUID)
            if profile is not None:
                output, identity, untallied = await _finished_products(
                    client, base, seen, profile, allow_partial_output
                )
    except (ValidationError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ODataIssue):
            raise
        raise ODataIssue("invalid_production_rows") from None
    content = "\n".join(seen[id_] for id_ in sorted(seen)) + identity
    return AssemblySnapshot(
        count=linked_count,
        content_id=hashlib.sha256(content.encode()).hexdigest(),
        output=output,
        untallied_rows=untallied,
    )
