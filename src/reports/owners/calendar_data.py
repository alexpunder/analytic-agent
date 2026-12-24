"""Сбор больших отчётов порциями с сохранением только сверенных агрегатов."""

import hashlib
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import aiosqlite

from src.integrations.marketplaces.rask_live import slices
from src.integrations.onec.odata import MOSCOW, ODataIssue
from src.integrations.onec.odata_products import WeeklyProducts
from src.integrations.onec.odata_week import ODataWeekSnapshot, _aggregate_stores
from src.reports.owners.constants import TOP_PRODUCTS
from src.reports.owners.models import DateSpan


def archive_cache_key(settings, period):
    """Отделить ранее закешированные пустые выборки от архивных данных."""
    return "/archive-2025-v1" if settings.uses_archive(period.start, period.end) else ""


def chunks(period):
    if (period.end - period.start).days < 31:
        return (period,)
    return tuple(DateSpan(start=a, end=b) for a, b in slices(period.start, period.end))


async def cached(path: Path, scope, period, model, loader, *, refresh=False):
    """Ключ включает владельца, публикацию, профиль, версию схемы и обе даты."""

    # В открытом месяце УНФ меняет документы задним числом. При каждом
    # новом сборе строки и итоги должны относиться к одной актуальной базе.
    async def read_fresh():
        data = await loader()
        if isinstance(data, ODataWeekSnapshot) and data.audit.candidate is None:
            raise ODataIssue("retail_incomplete")
        return data

    if period.end >= datetime.now(MOSCOW).date().replace(day=1):
        return await read_fresh()
    key = hashlib.sha256(
        f"v2/{scope}/{model.__name__}/{period.start}/{period.end}".encode()
    ).hexdigest()
    async with aiosqlite.connect(path, timeout=10) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS owner_month_cache(
           key TEXT PRIMARY KEY, captured TEXT NOT NULL, payload TEXT NOT NULL)""")
        if not refresh:
            async with db.execute(
                "SELECT payload,captured FROM owner_month_cache WHERE key=?", (key,)
            ) as cur:
                row = await cur.fetchone()
            if row:
                captured = datetime.fromisoformat(row[1]).astimezone(MOSCOW).date()
                if captured.replace(day=1) > period.end:
                    return model.model_validate_json(row[0])
        data = await read_fresh()
        await db.execute(
            "INSERT OR REPLACE INTO owner_month_cache VALUES(?,?,?)",
            (key, datetime.now(UTC).isoformat(), data.model_dump_json()),
        )
        await db.commit()
        return data


def aggregate_retail(snapshots):
    groups = defaultdict(list)
    for snapshot in snapshots:
        if snapshot.audit.candidate is None or not snapshot.stores:
            raise ODataIssue("retail_incomplete")
        for store in snapshot.stores:
            groups[store.store_id].append(store)
    stores = [
        items[-1].model_copy(update={"candidate": _aggregate_stores(tuple(items))})
        for items in groups.values()
    ]
    return _aggregate_stores(tuple(stores)), stores


def _days(rows, attr) -> dict[date, Decimal]:
    result = defaultdict(Decimal)
    for row in rows:
        for day, value in getattr(row, attr).items():
            result[day] += value
    return dict(result)


def aggregate_products(parts: list[WeeklyProducts]) -> WeeklyProducts:
    if len(parts) == 1:
        return parts[0]
    by_item = defaultdict(list)
    ranks = defaultdict(list)
    quantities = defaultdict(Decimal)
    for part in parts:
        for k, v in part.quantities.items():
            quantities[k] += v
        for row in part.sales:
            by_item[row.channel, row.item].append(row)
        for row in part.ranked:
            ranks[row.id].append(row)
    sales = []
    for group in by_item.values():
        values = {
            k: sum(getattr(row, k) for row in group)
            if all(getattr(row, k) is not None for row in group)
            else None
            for k in ("revenue", "units", "returned")
        }
        sales.append(
            group[-1].model_copy(
                update={
                    **values,
                    "daily": _days(group, "daily"),
                    "daily_units": _days(group, "daily_units"),
                }
            )
        )
    ranked = [
        group[-1].model_copy(
            update={
                "revenue": sum(x.revenue for x in group),
                "units": sum(x.units for x in group),
            }
        )
        for group in ranks.values()
    ]
    ranked.sort(key=lambda row: (-row.revenue, row.id))
    complete = all(part.ranking_complete for part in parts)
    return WeeklyProducts(
        content_id=hashlib.sha256(
            "".join(p.content_id for p in parts).encode()
        ).hexdigest(),
        quantities=dict(quantities),
        sales=tuple(sales),
        ranking_complete=complete,
        ranked=tuple(ranked) if complete else (),
        top=tuple(r for r in ranked if r.revenue > 0)[:TOP_PRODUCTS]
        if complete
        else (),
    )
