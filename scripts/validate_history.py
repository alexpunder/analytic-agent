"""Команды локального аудита. Только collect явно обращается к источникам."""

import argparse
import asyncio

from src.validation.archive import Run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "collect",
            "assemble",
            "seal",
            "analytics",
            "forecast",
            "activate",
            "production",
            "protocol",
            "replay",
        ),
    )
    parser.add_argument("--run", required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--part",
        choices=(
            "all",
            "controls",
            "sources",
            "stock",
            "samples",
            "series",
            "invoices",
            "reports",
        ),
        default="all",
    )
    parser.add_argument("--include", action="append", default=[])
    parser.add_argument("--anchor")
    parser.add_argument("--reports-from", action="append", default=[])
    from src.validation.archive import PERIODS

    parser.add_argument("--period", choices=PERIODS, action="append")
    args = parser.parse_args()
    if args.action == "collect" and not args.live:
        parser.error("Для сбора укажите --live")
    run = Run.open(args.run, create=args.action in ("collect", "assemble"))
    if args.action == "assemble":
        if not args.include or run.meta.get("sealed"):
            parser.error("Нужен открытый набор и --include с исходными данными")
        run.meta.setdefault("scope", Run.open(args.include[0]).meta["scope"])
        for name in args.include:
            run.include(Run.open(name))
        for name in args.reports_from:
            run.import_reports(Run.open(name), set(PERIODS) - run.meta["files"].keys())
        return
    if args.action == "collect":
        from src.validation.collect import collect

        asyncio.run(collect(run, args.part, args.period))
    elif args.action == "activate":
        from src.validation.activate import activate

        activate(run, Run.open(args.anchor) if args.anchor else run)
    elif args.action == "seal":
        for other in args.include:
            run.include(Run.open(other))
        if (
            "w49" in run.meta["files"]
            and "reference" not in run.meta["files"]
            and not run.meta.get("sealed")
        ):
            from pathlib import Path

            from src.validation.documents import inspect_pdf

            if any(Path("docs").glob("*ЛПР*.pdf")):
                run.put("reference", inspect_pdf(run, None, None, None))
            else:
                run.issue("reference", "missing")
        run.seal()
    else:
        from src.validation.pipeline import execute

        execute(run, args.action)
    print("Наборов", len(run.meta["files"]), "ограничений", len(run.meta["issues"]))


if __name__ == "__main__":
    main()
