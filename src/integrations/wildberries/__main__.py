"""Ручная загрузка WB без агента и LLM; сеть только при WB_MODE=live."""

import argparse
import asyncio
from datetime import date

from src.core.config import AppSettings
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.models import WBRequest
from src.integrations.wildberries.service import WBService


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Загрузить и сохранить данные WB без LLM"
    )
    parser.add_argument(
        "--kind",
        choices=("finance", "reports", "report_details", "orders", "sales"),
        required=True,
    )
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--report-id", type=int)
    parser.add_argument("--period", choices=("daily", "weekly"), default="weekly")
    args = parser.parse_args()
    query = WBRequest(
        kind=args.kind,
        start=args.start,
        end=args.end,
        report_id=args.report_id,
        period=args.period,
    )
    service = WBService(WBSettings(), AppSettings().owner_id)
    result = asyncio.run(service.load(query))
    print(result.model_dump_json(indent=2))
    if result.status != "complete":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
