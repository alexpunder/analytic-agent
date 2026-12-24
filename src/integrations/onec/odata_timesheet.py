"""Временная привязка строк табеля без участка. Персональные поля не сохраняются."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from src.integrations.onec.odata import (
    STAFF_RESOURCE,
    STORE_RESOURCE,
    TIME_PROJECTIONS,
    TIME_RESOURCE,
    ODataIssue,
    ODataSettings,
    open_odata_client,
)
from src.integrations.onec.odata_week import _counted_rows

DEPARTMENTS = {
    "Производство свечей": "candles",
    "Производство ГШБ": "body",
    "Производство диффузоров": "diffusers",
    "Производство диффузеров": "diffusers",
}


@dataclass(frozen=True)
class WorkshopHints:
    # Только в памяти до завершения разбора книги, без передачи LLM или SQLite.
    assignments: dict = field(repr=False)


async def read_workshop_hints(settings: ODataSettings, start, end, *, transport=None):
    """Определить участок по активным строкам регистра за разрешённый отрезок месяца."""
    if start.replace(day=1) != end.replace(day=1) or not settings.permits_report(
        start, end
    ):
        raise ODataIssue("week_not_enabled")
    base = settings.endpoint()
    async with open_odata_client(settings, base, transport, timesheet=True) as client:

        async def read(resource, condition, limit):
            return await _counted_rows(
                client, base, resource, TIME_PROJECTIONS[resource], condition, limit
            )

        try:
            condition = " or ".join(f"Description eq '{name}'" for name in DEPARTMENTS)
            units = await read(
                STORE_RESOURCE, f"DeletionMark eq false and ({condition})", 20
            )
            departments = {
                UUID(u["Ref_Key"]): DEPARTMENTS[u["Description"]] for u in units
            }
            if not departments:
                return WorkshopHints({})
            scope = " or ".join(
                f"СтруктурнаяЕдиница_Key eq guid'{x}'" for x in departments
            )
            records = await read(
                TIME_RESOURCE,
                f"Active eq true and Period ge datetime'{start}T00:00:00' and Period lt datetime'{end + timedelta(days=1)}T00:00:00' and ({scope})",
                1500,
            )
            by_id = defaultdict(set)
            for row in records:
                if (
                    row["Active"] is not True
                    or not start <= datetime.fromisoformat(row["Period"]).date() <= end
                ):
                    raise ODataIssue("invalid_timesheet")
                amount = Decimal(str(row["Часов"]))
                if not amount.is_finite() or amount < 0:
                    raise ODataIssue("invalid_timesheet")
                if amount:
                    by_id[UUID(row["Сотрудник_Key"])].add(
                        departments[UUID(row["СтруктурнаяЕдиница_Key"])]
                    )
            ids = sorted(by_id)
            names = defaultdict(set)
            for i in range(0, len(ids), 15):
                batch = ids[i : i + 15]
                condition = " or ".join(f"Ref_Key eq guid'{x}'" for x in batch)
                people = await read(STAFF_RESOURCE, condition, len(batch))
                if {UUID(p["Ref_Key"]) for p in people} != set(batch):
                    raise ODataIssue("invalid_timesheet")
                for person in people:
                    words = person["Description"].casefold().replace("ё", "е").split()
                    if len(words) >= 2:
                        names[tuple(words[:2])].add(UUID(person["Ref_Key"]))
            return WorkshopHints(
                {
                    key: next(iter(by_id[person]))
                    for key, matches in names.items()
                    if len(matches) == 1
                    for person in matches
                    if len(by_id[person]) == 1
                }
            )
        except ODataIssue:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            raise ODataIssue("invalid_timesheet") from None
