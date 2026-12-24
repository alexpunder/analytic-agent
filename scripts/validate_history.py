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
            "retry",
            "reports",
        ),
        default="all",
    )
    parser.add_argument("--include", action="append", default=[])
    parser.add_argument("--anchor")
    from src.validation.archive import PERIODS

    parser.add_argument("--period", choices=PERIODS, action="append")
    args = parser.parse_args()
    if args.action == "collect" and not args.live:
        parser.error("Для сбора укажите --live")
    run = Run.open(args.run, create=args.action == "collect")
    if args.action == "collect":
        from src.validation.collect import collect

        asyncio.run(collect(run, args.part, args.period))
    elif args.action == "activate":
        from src.validation.activate import activate

        activate(run, Run.open(args.anchor) if args.anchor else run)
    elif args.action == "seal":
        for other in args.include:
            run.include(Run.open(other))
        run.seal()
    else:
        from src.validation.pipeline import execute

        execute(run, args.action)
    print("Наборов", len(run.meta["files"]), "ограничений", len(run.meta["issues"]))


if __name__ == "__main__":
    main()
