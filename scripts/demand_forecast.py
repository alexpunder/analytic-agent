"""Рассчитать локальный базовый прогноз и при наличии факта проверить его."""

import argparse
import os
import sys
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from scripts.demand_history import parse_cutoff
from src.analytics.demand_forecast import build_demand_backtest, build_demand_forecast
from src.analytics.demand_history import DemandHistoryInput


def main() -> int:
    """Принять сохранённые входы и вывести JSON со всеми методами и датами."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Снимок входов прогноза")
    parser.add_argument(
        "--as-of",
        action="append",
        required=True,
        type=parse_cutoff,
        help="Дата или момент решения",
    )
    parser.add_argument(
        "--target-start", type=date.fromisoformat, help="Первая прогнозная неделя"
    )
    parser.add_argument("--weeks", required=True, type=int, help="Горизонт в неделях")
    parser.add_argument(
        "--actuals", type=Path, help="Отдельный снимок для проверки по факту"
    )
    parser.add_argument(
        "--require-snapshot",
        action="store_true",
        help="Требовать доступный на момент решения снимок",
    )
    parser.add_argument(
        "--output", type=Path, help="Сохранить в новый локальный файл JSON"
    )
    args = parser.parse_args()
    if len(args.as_of) > 1 and (args.actuals is None or args.target_start is not None):
        parser.error(
            "Несколько дат требуют --actuals и используют недели начиная с каждой даты"
        )
    try:
        data = DemandHistoryInput.model_validate_json(args.input.read_bytes())
        actuals = (
            DemandHistoryInput.model_validate_json(args.actuals.read_bytes())
            if args.actuals is not None
            else None
        )
    except (OSError, ValidationError):
        print("Не удалось прочитать валидный файл входов прогноза.", file=sys.stderr)
        return 2
    try:
        if len(args.as_of) > 1 and actuals is not None:
            result = build_demand_backtest(
                data,
                actuals,
                args.as_of,
                args.weeks,
                require_snapshot=args.require_snapshot,
            )
        else:
            result = build_demand_forecast(
                data,
                args.as_of[0],
                args.weeks,
                target_start=args.target_start,
                actuals=actuals,
                require_snapshot=args.require_snapshot,
            )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    payload = result.model_dump_json(indent=2)
    if args.output is None:
        print(payload)
        return 0
    try:
        with NamedTemporaryFile(
            dir=args.output.parent, mode="w", encoding="utf-8", delete_on_close=False
        ) as file:
            file.write(payload)
            file.close()
            os.link(file.name, args.output)
    except OSError:
        print("Не удалось сохранить новый файл прогноза.", file=sys.stderr)
        return 2
    print("Снимок прогноза сохранён.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
