"""Сохранить локальные входы прогноза по явно выбранным товарам из 1С."""

import argparse
import asyncio
import os
import sys
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from pydantic import ValidationError

from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_demand import read_odata_demand_history


def main() -> int:
    """Сохранить только нормализованные строки без заголовков и учётных данных."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item", action="append", required=True, type=UUID)
    parser.add_argument("--start", required=True, type=date.fromisoformat)
    parser.add_argument("--end-exclusive", required=True, type=date.fromisoformat)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    items = frozenset(args.item)
    if len(items) != len(args.item):
        parser.error("--item должен быть уникальным")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("--output должен быть новым файлом в существующем каталоге")
    try:
        history = asyncio.run(
            read_odata_demand_history(
                ODataSettings(), items, args.start, args.end_exclusive
            )
        )
    except ODataIssue as exc:
        print(f"История 1С недоступна ({exc.code}).", file=sys.stderr)
        return 2
    except ValidationError:
        print("Проверьте конфигурацию подключения 1С.", file=sys.stderr)
        return 2
    try:
        with NamedTemporaryFile(
            dir=args.output.parent, mode="w", encoding="utf-8", delete_on_close=False
        ) as file:
            file.write(history.model_dump_json())
            file.close()
            os.link(file.name, args.output)
    except OSError:
        print("Не удалось сохранить файл истории.", file=sys.stderr)
        return 2
    print(
        f"Сохранено SKU: {len(history.skus)}. Покрытых SKU-недель: {len(history.complete_weeks)}."
    )
    for issue in history.week_issues:
        print(f"{issue.week_start}: {issue.code}", file=sys.stderr)
    return int(bool(history.week_issues))


if __name__ == "__main__":
    raise SystemExit(main())
