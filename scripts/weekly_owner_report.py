"""Собрать, открыть или отправить рабочий отчёт из 1С и маркетплейсов."""

import argparse
import asyncio
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from src.core.config import AppSettings
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.onec.odata import ODataSettings
from src.integrations.wildberries.config import WBSettings
from src.reports.onec_odata import ODataWeekReports
from src.reports.owners.hybrid import HybridWeekService, hybrid_archive
from src.reports.owners.models import MonthlyOwnerReportRequest, OwnerReportRequest
from src.reports.owners.pdf_exports import available_pdf_renderers, export_report_pdf
from src.reports.owners.smtp import SmtpSettings, deliver_working_report, smtp_address
from src.reports.owners.workbooks import WeeklyWorkbookFiles
from src.storage.sqlite import SQLiteDatabase


async def _collect(args, app, store):
    service = HybridWeekService(
        store,
        ODataWeekReports(
            SQLiteDatabase(app.resolve_path(app.memory_db_path)), app.owner_id
        ),
        onec=ODataSettings(),
        wb=WBSettings(),
        marketplace=MarketplaceSettings(),
        workbooks=WeeklyWorkbookFiles.from_settings(app),
        inventory_profile_path=(
            app.resolve_path(app.production_profile_path)
            if app.production_profile_path
            else None
        ),
    )
    if args.action == "refresh":
        parent = await store.get(args.id)
        if parent is None:
            return None
        return await service.create(parent.context.request, refresh_id=args.id)
    if args.action == "create-month":
        return await service.create(
            MonthlyOwnerReportRequest(
                month_start=args.month_start,
                through=args.through,
                include_yoy=args.yoy,
            )
        )
    return await service.create(
        OwnerReportRequest(week_start=args.week_start, include_yoy=args.yoy)
    )


async def _run(args, app):
    store = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    if args.action == "get":
        return await store.get(args.id)
    if args.action == "status":
        return await store.status(args.id)
    if args.action == "pdf":
        report = await store.get(args.id)
        if report is None:
            raise ValueError("Готовый отчёт для PDF недоступен.")
        content = await asyncio.to_thread(
            export_report_pdf, report, renderer=args.renderer
        )
        with args.output.open("xb") as output:
            output.write(content)
        return {"id": report.id, "pdf": str(args.output)}
    recipient = smtp_address(args.send_to) if args.send_to is not None else None
    smtp = SmtpSettings() if recipient else None
    if args.action == "send":
        result = {"id": args.id, "status": "ready"}
    else:
        run = await _collect(args, app, store)
        if smtp is None or run is None:
            return run
        result = {"id": run.id, "status": run.status, "data_status": run.data_status}
    if result["status"] != "ready":
        return {**result, "delivery": None}
    delivery = await deliver_working_report(
        store, result["id"], smtp, recipient, retry_rejected=args.retry_rejected
    )
    return {
        **result,
        "delivery": delivery.status,
        "smtp_stage": delivery.stage,
        "smtp_code": delivery.code,
    }


def main() -> int:
    """Запустить CLI. Get и status читают архив даже при выключенных API."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(send_to=None, retry_rejected=False)
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("create")
    create.add_argument("week_start", type=date.fromisoformat)
    create.add_argument("--yoy", action="store_true")
    month = commands.add_parser("create-month")
    month.add_argument("month_start", type=date.fromisoformat)
    month.add_argument("--through", required=True, type=date.fromisoformat)
    month.add_argument("--yoy", action="store_true")
    for action in ("get", "status"):
        commands.add_parser(action).add_argument("id")
    pdf = commands.add_parser(
        "pdf", help="Сохранить PDF из архива без запросов к источникам"
    )
    pdf.add_argument("id")
    pdf.add_argument("output", type=Path)
    pdf.add_argument("--renderer", choices=available_pdf_renderers())
    refresh = commands.add_parser("refresh")
    refresh.add_argument("id")
    for command in (create, month, refresh):
        command.add_argument(
            "--send-to", metavar="EMAIL", help="Отправить готовую версию через SMTP"
        )
    send = commands.add_parser(
        "send", help="Доставить сохранённую версию без сбора источников"
    )
    send.add_argument("id")
    send.add_argument("--send-to", required=True, metavar="EMAIL")
    send.add_argument(
        "--retry-rejected",
        action="store_true",
        help="Повторить после устранения подтверждённого отказа SMTP",
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args, AppSettings()))
    except ValidationError:
        parser.exit(2, "Проверьте параметры периода, источников и SMTP.\n")
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(2, "Не удалось открыть локальный архив.\n")
    if result is None:
        print("Отчёт недоступен.", file=sys.stderr)
        return 2
    if isinstance(result, dict):
        print(json.dumps(result, ensure_ascii=False))
        return int("delivery" in result and result["delivery"] != "sent")
    print(result.model_dump_json(indent=2))
    return int(result.status == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
