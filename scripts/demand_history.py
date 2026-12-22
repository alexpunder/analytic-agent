"""Подготовить локальный недельный ряд прогноза из нормализованного JSON."""

import argparse
import sys
from pathlib import Path

from pydantic import ValidationError

from src.analytics.demand_history import DemandHistoryInput, build_demand_history


def main() -> int:
    """Прочитать локальный вход и вывести версию ряда в JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Нормализованный локальный JSON")
    args = parser.parse_args()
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
    print(build_demand_history(data).model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
