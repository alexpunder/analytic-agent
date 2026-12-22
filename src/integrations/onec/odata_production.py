"""Диагностика проведённых документов сборки по производственным заказам."""

import hashlib
from datetime import datetime, timedelta
from uuid import UUID

from pydantic import Field, StrictBool, ValidationError

from src.integrations.onec.odata import (
    ASSEMBLY_FIELDS,
    ASSEMBLY_RESOURCE,
    ODataIssue,
    ODataSettings,
    open_odata_client,
)
from src.integrations.onec.odata_week import _counted_rows
from src.reports.owners.base import Contract
from src.reports.owners.models import WeekPeriod

ASSEMBLIES_VERSION = "onec-odata-production-assemblies-v1"
MAX_ASSEMBLIES = 500
EMPTY_GUID = UUID(int=0)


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


async def read_assembly_count(
    settings: ODataSettings, period: WeekPeriod, *, transport=None
) -> AssemblySnapshot:
    """Посчитать проведённые сборки с назначенным заказом в одной разрешённой неделе."""
    if not settings.enabled or settings.pilot_week_start != period.start:
        raise ODataIssue("week_not_enabled")
    base = settings.endpoint()
    condition = (
        f"Posted eq true and DeletionMark eq false and ВидОперации eq 'Сборка'"
        f" and ЗаказНаПроизводство_Key ne guid'{EMPTY_GUID}'"
        f" and Date ge datetime'{period.start}T00:00:00'"
        f" and Date lt datetime'{period.end + timedelta(days=1)}T00:00:00'"
    )
    async with open_odata_client(settings, base, transport, assemblies=True) as client:
        raw = await _counted_rows(
            client, base, ASSEMBLY_RESOURCE, ASSEMBLY_FIELDS, condition, MAX_ASSEMBLIES
        )
    seen = {}
    try:
        for data in raw:
            row = _Assembly.model_validate(data)
            if (
                row.id in seen
                or not row.posted
                or row.deleted
                or row.operation != "Сборка"
                or row.order_id == EMPTY_GUID
                or not period.start <= row.date.date() <= period.end
            ):
                raise ODataIssue("invalid_assembly_rows")
            seen[row.id] = row.model_dump_json()
    except ValidationError:
        raise ODataIssue("invalid_assembly_rows") from None
    content = "\n".join(seen[id_] for id_ in sorted(seen))
    return AssemblySnapshot(
        count=len(seen), content_id=hashlib.sha256(content.encode()).hexdigest()
    )
