"""Повторить проверку C02 на локальном срезе W51. Без сети, записи и отправки данных."""

import argparse
import asyncio
from datetime import date
from pathlib import Path
from time import monotonic

from src.analytics.business_state import BusinessSnapshot
from src.analytics.capacity import capacity_from_reports
from src.analytics.demand_history import WEEK
from src.analytics.linked import DecisionPolicy, ScenarioDefinition
from src.analytics.risk import rolling_errors, summarize_risk
from src.analytics.simulation import Trial, fingerprint
from src.integrations.onec.odata_production import production_area
from src.reports.assortment import Catalog, latest
from src.reports.business_snapshot import BusinessData
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.models import OwnerReport
from src.validation.archive import Run


async def read_inputs(run, database, version):
    """Связать локальную версию четырёхнедельной задачи с отчётами W48–W51."""
    reports = [
        OwnerReport.model_validate(run.read(key)["report"])
        for key in ("w48", "w49", "w50", "w51")
    ]
    report = reports[-1]
    catalog = Catalog.model_validate(run.read("w51")["catalog"])
    store = hybrid_archive(database, report.context.owner_id)
    bundle = await latest(
        store,
        report.id,
        "business",
        catalog.id + "/four",
        BusinessData,
        version=version,
    )
    if not bundle or catalog.report_id != report.id:
        raise ValueError("Нет сопоставимого снимка W51")
    s = bundle.snapshot
    if (
        s.horizon != 4
        or s.target_offset
        or s.inputs.stock_at != date(2026, 12, 21)
        or s.catalog_id != catalog.id
        or s.report_id != report.id
        or s.id != bundle.id
        or len(s.lines) != len(s.forecast_ids)
        or any(r.context.owner_id != report.context.owner_id for r in reports)
    ):
        raise ValueError("Проверьте область владельца, горизонт и версию")
    areas = {r.sku: production_area(s.inputs.items[r.sku].label, None) for r in s.lines}
    capacity = capacity_from_reports(
        reports, areas, s.inputs.stock_at, s.horizon, s.capacity
    )
    return s.model_copy(update={"capacity": capacity}), bundle.histories()


def cohort(snapshot, histories, mode):
    """Выбрать строки по доступности 24 недель до решения, без подстановки нулей.

    Режим all оставляет исходный ассортимент, history требует неотрицательные
    продажи нетто, priced дополнительно требует цену и себестоимость. Выборки
    сохраняют общие ресурсы и поэтому не моделируют исключённые товары.
    """
    if mode == "all":
        return snapshot
    if mode not in ("history", "priced"):
        raise ValueError("Неизвестный состав")
    keep = [
        i
        for i, r in enumerate(snapshot.lines)
        if (mode != "priced" or r.price is not None and r.cost is not None)
        and all(
            histories[r.key].get(snapshot.inputs.stock_at - n * WEEK, -1) >= 0
            for n in range(1, 25)
        )
    ]
    if not keep:
        raise ValueError("Нет рядов с достаточной историей")
    fields = snapshot.model_dump()
    for key in ("lines", "forecast_ids"):
        fields[key] = [fields[key][i] for i in keep]
    return BusinessSnapshot.model_validate(fields)


def main():
    """Проверить общий состав и две диагностические выборки, вывести только охват."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive")
    p.add_argument("database", type=Path)
    p.add_argument("--version")
    args = p.parse_args()
    snapshot, histories = asyncio.run(
        read_inputs(Run.open(args.archive), args.database, args.version)
    )
    for mode in ("all", "history", "priced"):
        subset = cohort(snapshot, histories, mode)
        errors = rolling_errors(subset, histories)
        print(
            mode,
            len(subset.lines),
            len({r.sku for r in subset.lines}),
            "общих недель",
            len(errors),
            flush=True,
        )
        if len(errors) < 16:
            print("Недостаточно общей истории для испытаний")
            continue
        trial = Trial(
            digest=fingerprint(subset),
            scenario=ScenarioDefinition(),
            policy=DecisionPolicy(),
            residuals=errors,
            seed=17,
            count=100,
        )
        result = summarize_risk(subset, trial, deadline=monotonic() + 600)
        if result.limited or sum(result.shortage_distribution.values()) != 100:
            raise ValueError("Серия испытаний неполна")
        print(
            "Испытания",
            result.completed,
            "показатели",
            sorted(result.ranges),
            flush=True,
        )


if __name__ == "__main__":
    main()
