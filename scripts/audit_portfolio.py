"""Локальная карта покрытия. В сеть выходит только явный режим --collect."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from uuid import UUID

from src.integrations.onec.odata_planning import ODataSettings, PlanningProfile
from src.validation.archive import Run, save
from src.validation.coverage import DIRECT
from src.validation.portfolio import audit, inventory
from src.validation.series import build_series


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument(
        "--collect",
        type=Path,
        help="Путь к профилю 1С для чтения справочников через GET",
    )
    parser.add_argument("--week", choices=("w48", "w49", "w50", "w51"), default="w51")
    args = parser.parse_args()
    run = Run.open(args.archive)
    run.verified("coverage")
    root = Path("data/decision-pilot") / args.archive
    root.mkdir(exist_ok=True, parents=True)
    ids = sorted(
        {
            UUID(x.key)
            for x in build_series(run)
            if x.channel in DIRECT and x.level == "product"
        }
    )
    if args.collect:
        s = ODataSettings()
        p = PlanningProfile.model_validate_json(args.collect.read_bytes())
        for n, b in enumerate(batched(ids, 12)):
            path = root / f"spec-{n}.json"
            if path.exists():
                continue
            data = await inventory(b, p, s)
            save(
                path,
                dict(
                    scope=p.publication_scope,
                    sealed=run.meta["sealed"],
                    captured=datetime.now(UTC),
                    keys=b,
                    **data,
                ),
            )
    parts = []
    for n, b in enumerate(batched(ids, 12)):
        path = root / f"spec-{n}.json"
        if not path.exists():
            raise ValueError("Не все части каталога доступны. Завершите сбор.")
        part = json.loads(path.read_bytes())
        if part["keys"] != list(map(str, b)):
            raise ValueError("Другой состав каталога")
        parts.append(part)
    rows, counts = audit(run, args.week, parts)
    save(
        root / f"{args.week}-coverage.json",
        {
            "version": 1,
            "inputs": run.meta["sealed"],
            "week": args.week,
            "rows": [row.model_dump() for row in rows],
            "summary": counts,
        },
    )
    print(json.dumps(counts, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
