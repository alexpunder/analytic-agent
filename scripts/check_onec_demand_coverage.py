"""Проверить видимость розничной истории через разрешённые HTTPS GET 1С."""

import argparse
import asyncio
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from src.analytics.demand_history import DemandHistoryInput
from src.analytics.wb_weekly import MOSCOW
from src.integrations.onec.odata import (
    RECEIPTS,
    WEEK_HEADER_FIELDS,
    ODataIssue,
    ODataSettings,
    _read_json,
    open_odata_client,
)
from src.integrations.onec.odata_demand import compare_demand_week_with_register

MAX_PROBE_WEEKS = 12


async def read_coverage(settings: ODataSettings, weeks: list[date]) -> list[dict]:
    """Вернуть счётчики видимых и проведённых документов за контрольные недели."""
    if not settings.enabled:
        raise ODataIssue("disabled")
    today = datetime.now(MOSCOW).date()
    if not 0 < len(set(weeks)) == len(weeks) <= MAX_PROBE_WEEKS or any(
        day.weekday() or today - day < timedelta(days=7) for day in weeks
    ):
        raise ODataIssue("invalid_control_weeks")
    base = settings.endpoint()
    result = []
    async with (
        asyncio.timeout(75),
        open_odata_client(settings, base, None, weekly=True) as client,
    ):
        for start in sorted(weeks):
            end = start + timedelta(days=7)
            period = f"Date ge datetime'{start}T00:00:00' and Date lt datetime'{end}T00:00:00'"
            sample = {"week_start": start.isoformat()}
            for name, resource in zip(("sales", "returns"), RECEIPTS, strict=True):
                counts = {}
                for key, filter_text in (
                    ("visible", period),
                    (
                        "posted_not_deleted",
                        f"{period} and Posted eq true and DeletionMark eq false",
                    ),
                ):
                    data = await _read_json(
                        client,
                        base,
                        resource,
                        {
                            "$format": "json",
                            "$select": ",".join(WEEK_HEADER_FIELDS),
                            "$filter": filter_text,
                            "$top": 1,
                            "$inlinecount": "allpages",
                        },
                    )
                    count = data.get("odata.count")
                    if type(count) not in (str, int) or not re.fullmatch(
                        r"[0-9]{1,10}", str(count)
                    ):
                        raise ODataIssue("invalid_count")
                    counts[key] = int(count)
                if counts["posted_not_deleted"] > counts["visible"]:
                    raise ODataIssue("inconsistent_counts")
                sample[name] = counts
            result.append(sample)
    return result


async def verify_history(
    settings: ODataSettings, history: DemandHistoryInput, weeks: list[date]
) -> list[dict]:
    if not 0 < len(set(weeks)) == len(weeks) <= MAX_PROBE_WEEKS:
        raise ODataIssue("invalid_control_weeks")
    return [
        {
            "week_start": week.isoformat(),
            "matched": await compare_demand_week_with_register(settings, history, week),
        }
        for week in sorted(weeks)
    ]


def main() -> int:
    """Вывести только счётчики; заголовки и параметры доступа остаются локально."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--week-start", action="append", required=True, type=date.fromisoformat
    )
    parser.add_argument(
        "--history", type=Path, help="Сверить этот локальный снимок по регистру продаж"
    )
    args = parser.parse_args()
    try:
        settings = ODataSettings()
        if args.history is not None:
            data = DemandHistoryInput.model_validate_json(args.history.read_bytes())
            checks = asyncio.run(verify_history(settings, data, args.week_start))
            print(json.dumps({"weeks": checks}, indent=2))
            return int(not all(item["matched"] for item in checks))
        samples = asyncio.run(read_coverage(settings, args.week_start))
    except ODataIssue as exc:
        print(f"Проверка 1С не удалась ({exc.code}).", file=sys.stderr)
        return 2
    except (OSError, TimeoutError, ValidationError):
        print(
            "Проверка 1С не завершена. Проверьте вход, доступ и настройки.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps({"weeks": samples}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
