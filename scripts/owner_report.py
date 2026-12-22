"""Локальный CLI сохранения и чтения полного mock-отчёта."""

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from pydantic import ValidationError

from src.reports.owners.demo_service import demo_report_service
from src.reports.owners.inputs import ManualInput
from src.reports.owners.mail import deliver_demo_report
from src.reports.owners.models import OwnerReportRequest

MAX_MANUAL_BYTES = 2 * 1024 * 1024


async def _run(args: argparse.Namespace) -> int:
    service = demo_report_service(
        args.db.resolve(),
        owner=args.owner,
        wb_account=args.wb_account,
        onec_database=args.onec_database,
        marketplace_profile=args.marketplace_profile,
    )
    if args.command == "create":
        request = OwnerReportRequest.model_validate_json(args.request.read_bytes())
        result = await service.create(request)
    elif args.command == "import-manual":
        with args.input.open("rb") as file:
            content = file.read(MAX_MANUAL_BYTES + 1)
        if len(content) > MAX_MANUAL_BYTES:
            raise ValueError("Размер файла ручных входов больше 2 МиБ")
        result = await service.import_manual(
            args.id, ManualInput.model_validate_json(content)
        )
    elif args.command == "refresh":
        result = await service.refresh(args.id)
    elif args.command == "status":
        result = await service.status(args.id)
    elif args.command == "mailpit":
        status = await deliver_demo_report(service.store, args.id)
        print(json.dumps({"report_id": args.id, "delivery": status}))
        return int(status != "sent")
    else:
        result = await service.get(args.id)
    if result is None:
        print("Отчёт или запуск недоступен в этом scope.", file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return 1 if result.status == "failed" else 0


def main() -> int:
    """Принять JSON OwnerReportRequest или ID и вывести сохранённый результат в JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Локальный файл SQLite")
    parser.add_argument("--owner", default="local")
    parser.add_argument("--wb-account", default="owners-demo-wb")
    parser.add_argument("--onec-database", default="owners-demo-onec")
    parser.add_argument(
        "--marketplace-profile",
        choices=("normalized_stub", "native_analytics_mock"),
        default="normalized_stub",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Собрать отчёт из OwnerReportRequest")
    create.add_argument("request", type=Path, help="Файл запроса в JSON")
    manual = commands.add_parser(
        "import-manual", help="Сохранить ревизию из синтетических локальных входов"
    )
    manual.add_argument("id", help="ID исходного демонстрационного отчёта")
    manual.add_argument("input", type=Path, help="Файл owners-manual-v1 в JSON")
    mailpit = commands.add_parser("mailpit", help="Отправить снимок письмом в Mailpit")
    mailpit.add_argument("id", help="ID готового демонстрационного отчёта")
    for action, help_text in (
        ("get", "Открыть готовый снимок"),
        ("status", "Прочитать состояние запуска"),
        ("refresh", "Собрать новую ревизию готового снимка"),
    ):
        commands.add_parser(action, help=help_text).add_argument("id")
    args = parser.parse_args()
    try:
        return asyncio.run(_run(args))
    except ValidationError:
        parser.exit(
            2, "Некорректная схема запроса, ручных входов или параметров источников.\n"
        )
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(2, "Файл запроса или база SQLite недоступны.\n")


if __name__ == "__main__":
    raise SystemExit(main())
