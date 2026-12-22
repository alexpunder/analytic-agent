"""Подготовить локальный недельный ряд прогноза из нормализованного JSON."""

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

from pydantic import ValidationError

from src.analytics.demand_history import (
    DemandHistoryInput,
    build_demand_history,
    build_demand_history_as_of,
)


def parse_cutoff(value: str) -> date | datetime:
    if len(value) == 10:
        return date.fromisoformat(value)
    return datetime.fromisoformat(value)


def main() -> int:
    """Прочитать локальный вход и вывести версию ряда в JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Нормализованный локальный JSON")
    parser.add_argument(
        "--as-of", type=parse_cutoff, help="Дата или момент решения с часовым поясом"
    )
    parser.add_argument(
        "--require-snapshot",
        action="store_true",
        help="Требовать, чтобы снимок уже был собран к моменту решения",
    )
    args = parser.parse_args()
    if args.require_snapshot and args.as_of is None:
        parser.error("--require-snapshot требует --as-of")
    try:
        data = DemandHistoryInput.model_validate_json(args.input.read_bytes())
    except OSError:
        print("Не удалось прочитать файл истории.", file=sys.stderr)
        return 2
    except ValidationError as exc:
        for error in exc.errors(
            include_url=False, include_context=False, include_input=False
        ):
            field = ".".join(map(str, error["loc"])) or "история"
            print(f"{field}: {error['msg']}", file=sys.stderr)
        return 2
    try:
        history = (
            build_demand_history_as_of(
                data, args.as_of, require_snapshot=args.require_snapshot
            )
            if args.as_of is not None
            else build_demand_history(data)
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(history.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
