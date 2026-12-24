"""Явное подтверждение соответствия артикулов склада и площадок."""

from collections import defaultdict
from uuid import UUID, uuid4

from src.integrations.marketplaces.rask_api import MARKET_IDS
from src.reports.assortment import latest, save_version, seller_scope
from src.reports.owners.base import ID, Contract


class ProductLink(Contract):
    id: ID
    item: UUID
    characteristic: UUID = UUID(int=0)
    label: str
    evidence: str


def scope(report):
    return next(b.scope_id for b in report.context.bindings if b.key == "retail-odata")


def address(report, row):
    seller = seller_scope(report).get(row.channel)
    if row.channel in MARKET_IDS and (not seller or not row.article):
        raise ValueError("Нет устойчивого артикула или кабинета")
    return f"{scope(report)}/{seller or 'onec'}/{row.uid}"


def suggestions(catalog, row, barcodes=()):
    """Точное совпадение даёт кандидатуру, а не разрешение на производство."""
    matches = defaultdict(set)
    for item in catalog.rows:
        if item.channel not in MARKET_IDS:
            if (
                row.article
                and row.article.strip().casefold() == item.article.strip().casefold()
            ):
                matches[item.key].add("артикул")
            if item.key in barcodes:
                matches[item.key].add("штрихкод")
    return {k: ", ".join(sorted(v)) for k, v in matches.items()}


async def link_for(store, report, row):
    return await latest(store, "bindings", "link", address(report, row), ProductLink)


async def confirm(store, report, row, product, variant, evidence):
    if product.channel in MARKET_IDS or (
        row.channel not in MARKET_IDS and row.key != product.key
    ):
        raise ValueError("Для связи требуется номенклатура 1С")
    link = ProductLink(
        id=str(uuid4()),
        item=UUID(product.key),
        characteristic=variant,
        label=product.label,
        evidence=evidence,
    )
    await save_version(store, "bindings", "link", address(report, row), link)
    return link
