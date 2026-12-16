"""Офлайн-подготовка 1С: demo/preflight/reconcile, без реального API и LLM."""

import argparse
import asyncio
import json
import sqlite3
from datetime import date
from pathlib import Path
from uuid import uuid4

from src.core.config import AppSettings
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.company import CompanyService
from src.reports.onec import RetailReportService
from src.reports.onec_reconciliation import (
    OneCControlTotals,
    onec_preflight,
    reconcile_onec_report,
)
from src.reports.store import WBReportStore
from src.reports.wb import WBReportService


async def demo() -> dict:
    """Проверить все нормализованные mock-блоки в новой изолированной SQLite.

    Создаёт demo-отчёты и сверяет розницу с независимым эталоном. Общая сумма
    без канонической таблицы событий остаётся неизвестной. Это офлайн-smoke,
    не реальная УНФ/WB, не эксперимент RES-001. .env не изменяется.
    """
    directory = Path("data") / f"onec-offline-{uuid4()}"
    directory.mkdir(parents=True)
    owner, week = "offline-demo", date(2026, 11, 30)
    settings = OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        database_id="synthetic-offline",
        db_path=directory / "onec.sqlite3",
    )
    retail = RetailService(settings, owner)
    report = await RetailReportService(retail).create(week, include_yoy=True)
    channels = ChannelService(settings, owner)
    results = {
        c: await channels.collect(c, week)
        for c in ("online", "wholesale", "golden_apple", "production")
    }
    wb = WBSettings(
        _env_file=None, enabled=True, mode="mock", db_path=directory / "wb.sqlite3"
    )
    wb_report = await WBReportService(
        WBWeeklySummaryService(WBService(wb, owner)),
        WBReportStore(wb.database_path, owner, wb.account_id, "mock"),
    ).create(week)
    company = await CompanyService(retail, wb).from_saved(
        report.report_id,
        {c: r.snapshot_id for c, r in results.items() if c != "production"},
        wb_report.report_id,
    )
    control = OneCControlTotals(
        database_id=settings.database_id,
        mode="mock",
        period=report.summary.current.period,
        timezone="Europe/Moscow",
        methodology_version="onec-retail-demo-v1",
        source_name="Независимый синтетический эталон",
        metrics=tuple(
            {"id": key, "unit": unit, "value": value, "definitions_match": True}
            for key, unit, value in (
                ("revenue", "RUB", "1600.10"),
                ("sale_checks", "checks", "2"),
                ("units", "units", "2"),
                ("average_check", "RUB/check", "800.05"),
            )
        ),
    )
    reconciliation = reconcile_onec_report(report, control)
    payload = {
        "status": "passed"
        if reconciliation["status"] == "matched"
        and all(r.status == "complete" for r in results.values())
        else "failed",
        "mode": "mock",
        "real_api_tested": False,
        "llm_used": False,
        "retail_report_id": report.report_id,
        "wb_report_id": wb_report.report_id,
        "company_summary_id": company.summary_id,
        "selected_channels_revenue": str(company.selected_channels_revenue)
        if company.selected_channels_revenue is not None
        else None,
        "source_status": {
            "retail": report.summary.current.status,
            "wb": wb_report.summary.status,
            **{c: r.status for c, r in results.items()},
        },
        "channel_snapshots": {c: r.snapshot_id for c, r in results.items()},
        "reconciliation": reconciliation,
    }
    (directory / "retail-control.json").write_text(
        control.model_dump_json(indent=2), encoding="utf-8"
    )
    (directory / "result.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "status": payload["status"],
        "output": str(directory / "result.json"),
        "real_api_tested": False,
    }


def main() -> None:
    """Печатать только безопасный итог; коды 0 — подготовка/совпадение, 1 — несовпадение, 2 — ошибка."""
    parser = argparse.ArgumentParser(
        description="Офлайн-подготовка 1С, без источников и модели"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preflight")
    commands.add_parser("demo")
    check = commands.add_parser("reconcile")
    check.add_argument("--report-id", required=True)
    check.add_argument("--control", type=Path, required=True)
    check.add_argument(
        "--output", type=Path, default=Path("data/onec-reconciliation.json")
    )
    args = parser.parse_args()
    try:
        if args.command == "demo":
            result = asyncio.run(demo())
        elif args.command == "preflight":
            result = onec_preflight(OneCSettings())
        else:
            with args.control.open("rb") as file:
                raw = file.read(256001)
            if len(raw) > 256000:
                raise ValueError("Слишком большой контроль")
            control = OneCControlTotals.model_validate_json(raw)
            report = asyncio.run(
                RetailReportService(
                    RetailService(OneCSettings(), AppSettings().owner_id)
                ).get(args.report_id)
            )
            if report is None:
                raise ValueError("Снимок недоступен")
            result = reconcile_onec_report(report, control)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(
            0
            if result["status"] in {"passed", "matched", "offline_preparation_only"}
            else 1
        )
    except (ValueError, OSError, sqlite3.Error):
        print(
            "Проверьте параметры, контрольный файл и локальное хранилище; чувствительные значения не выводятся."
        )
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
