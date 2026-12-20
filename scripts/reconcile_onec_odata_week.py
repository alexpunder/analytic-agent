"""Сверить сохранённый снимок розницы с контрольной выгрузкой УНФ без сети."""

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from src.core.config import AppSettings
from src.integrations.onec.client import OneCError, decode_json_object
from src.reports.onec_odata import ODataWeekReports
from src.reports.onec_odata_reconciliation import (
    ODataStoreControl,
    reconcile_odata_stores,
)
from src.storage.sqlite import SQLiteDatabase

MAX_CONTROL_BYTES = 1024 * 1024


async def check(report_id: str, control_file: Path | None) -> int:
    """Прочитать свой снимок для сверки или подготовки незаполненного шаблона."""
    try:
        app = AppSettings()
        reports = ODataWeekReports(
            SQLiteDatabase(app.resolve_path(app.memory_db_path)), app.owner_id
        )
        report = await reports.get(report_id)
        if report is None:
            print("Локальный снимок по указанному ID недоступен.")
            return 2
        evidence = await reports.get_store_evidence(report_id)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        print("Не удалось прочитать локальный снимок.")
        return 2
    if control_file is None:
        if not evidence:
            print("В снимке нет локальной детализации по точкам.")
            return 2
        fields = {"net_revenue": None, "returns": None, "sale_checks": None}
        template = {
            "schema_version": 1,
            "source_name": "",
            "week_start": report.audit.week_start.isoformat(),
            "currency": "RUB",
            "stores": [dict(store_id=str(row.store_id), **fields) for row in evidence],
        }
        print(json.dumps(template, indent=2))
        return 0
    try:
        with control_file.open("rb") as file:
            data = file.read(MAX_CONTROL_BYTES + 1)
        if len(data) > MAX_CONTROL_BYTES:
            raise ValueError("Размер контрольного файла")
        control = ODataStoreControl.model_validate(decode_json_object(data))
    except (OSError, ValueError, OneCError):
        print("Проверьте файл контрольной выгрузки и его формат.")
        return 2
    result = reconcile_odata_stores(report, evidence, control)
    print(result.model_dump_json(indent=2))
    return {"matched": 0, "mismatch": 1}.get(result.status, 2)


def main() -> int:
    """Обработать ID снимка и путь к заранее подготовленному JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-id", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--control", type=Path)
    action.add_argument(
        "--template",
        action="store_true",
        help="Вывести схему с ID и пустыми значениями",
    )
    args = parser.parse_args()
    return asyncio.run(check(args.report_id, args.control))


if __name__ == "__main__":
    raise SystemExit(main())
