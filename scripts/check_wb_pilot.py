"""Подготовка WB-007 без сети: настройки или сверка сохранённого снимка."""

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from pydantic import ValidationError

from src.core.config import PROJECT_ROOT, AppSettings
from src.integrations.wildberries.config import WBSettings
from src.reports.reconciliation import (
    WBControlTotals,
    reconcile_wb_report,
    wb_pilot_preflight,
)
from src.reports.store import WBReportStore


def main() -> None:
    """Ни одна команда не загружает WB, не запускает LLM и не меняет .env.

    preflight печатает только признаки наличия настроек. reconcile читает свою
    готовую версию из SQLite и JSON контрольных итогов, сохраняет результат
    внутри игнорируемого data/. Коды: 0 — настройки готовы/итоги совпали,
    1 — расхождение, 2 — недоступность, несопоставимость или ошибка входа.
    Успешная офлайн-сверка не завершает проверку рабочего кабинета WB-007.
    """
    parser = argparse.ArgumentParser(
        description="WB-007: офлайн-подготовка, без запросов WB"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preflight")
    compare = commands.add_parser("reconcile")
    compare.add_argument("--report-id", required=True)
    compare.add_argument("--control", type=Path, required=True)
    compare.add_argument(
        "--output", type=Path, default=PROJECT_ROOT / "data" / "wb-reconciliation.json"
    )
    args = parser.parse_args()
    try:
        settings = WBSettings()
        if args.command == "preflight":
            result = wb_pilot_preflight(settings)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            raise SystemExit(0 if result["ready_to_attempt"] else 2)
        output = args.output.resolve()
        if (
            not output.is_relative_to((PROJECT_ROOT / "data").resolve())
            or output.suffix != ".json"
        ):
            raise ValueError(
                "Результат сверки должен находиться в data/ и иметь расширение .json"
            )
        if (
            output == args.control.resolve()
            or output == settings.database_path.resolve()
        ):
            raise ValueError("Нельзя перезаписывать входной файл или базу")
        control = WBControlTotals.model_validate_json(
            args.control.read_text(encoding="utf-8-sig")
        )
        store = WBReportStore(
            settings.database_path,
            AppSettings().owner_id,
            settings.account_id,
            settings.mode,
        )
        report = asyncio.run(store.get(args.report_id))
        if report is None:
            raise ValueError(
                "Готовый отчёт недоступен в текущей области владельца/кабинета/режима"
            )
        result = reconcile_wb_report(report, control)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            result.model_dump_json(indent=2), encoding="utf-8", newline="\n"
        )
        print(
            f"Статус сверки: {result.status}. Результат сохранён локально в data/. Рабочий API не проверялся."
        )
        raise SystemExit({"matched": 0, "mismatch": 1}.get(result.status, 2))
    except (ValidationError, OSError, ValueError, sqlite3.Error):
        # Не печатаем ValidationError: он может содержать значения контроля/настроек.
        print(
            "Проверка не выполнена: проверьте настройки, формат контрольного файла, ID отчёта и путь результата. Подробные значения не выводятся."
        )
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
