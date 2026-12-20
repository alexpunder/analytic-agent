"""Подключение локального синтетического файла к сохранённым входам отчёта."""

from datetime import datetime

from src.reports.owners.inputs import (
    MANUAL_BINDING,
    MANUAL_VERSION,
    DemoInputs,
    LaborInput,
    ManualInput,
)
from src.reports.owners.models import ProviderResult, SourceBinding, SourceRef


def attach_manual_inputs(
    base: DemoInputs, manual: ManualInput, *, now: datetime
) -> DemoInputs:
    """Добавить справочник и заменить табель только в перечисленных неделях."""
    if base.manual is not None or base.context.mode != "mock":
        raise ValueError("Импорт требует исходный демонстрационный отчёт")
    snapshot = manual.snapshot_id()
    binding = SourceBinding(
        key=MANUAL_BINDING,
        provider=MANUAL_VERSION,
        scope_id=snapshot,
        mode="mock",
    )
    context = base.context.model_copy(
        update={"bindings": (*base.context.bindings, binding)}
    )
    source = SourceRef(
        id=f"manual-{snapshot}",
        owner_id=context.owner_id,
        binding_key=binding.key,
        scope_id=snapshot,
        snapshot_id=snapshot,
        mode="mock",
        origin="synthetic_stub",
        kind="reference",
        retrieved_at=now,
        adapter_version=MANUAL_VERSION,
        methodology_version=context.methodology_version,
        data_status="complete",
    )
    starts = {row.period.start for row in manual.labor}
    labor = tuple(row for row in base.labor if row.source.period.start not in starts)
    labor += tuple(
        ProviderResult[LaborInput](
            source=SourceRef.model_validate(
                source.model_dump()
                | {
                    "id": f"{source.id}-{row.period.start}",
                    "kind": "transactional",
                    "period": row.period,
                }
            ),
            data=row,
        )
        for row in manual.labor
    )
    return DemoInputs.model_validate(
        base.model_dump(mode="python")
        | {
            "context": context.model_dump(mode="python"),
            "labor": tuple(row.model_dump(mode="python") for row in labor),
            "manual": ProviderResult[ManualInput](
                source=source, data=manual
            ).model_dump(mode="python"),
        }
    )
