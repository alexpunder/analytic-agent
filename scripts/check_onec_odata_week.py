"""Сверить строки запасов с заголовками чеков 1С за закрытую неделю."""

import argparse
import asyncio
from datetime import date

from pydantic import ValidationError

from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_week import read_odata_week_snapshot


def main() -> int:
    """Прочитать явно выбранную неделю через локальные настройки подключения."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--week-start", required=True, type=date.fromisoformat)
    parser.add_argument(
        "--sales-register",
        action="store_true",
        help="Сверить чековые итоги с регистром «Продажи»",
    )
    args = parser.parse_args()
    try:
        snapshot = asyncio.run(
            read_odata_week_snapshot(
                ODataSettings(), args.week_start, check_register=args.sales_register
            )
        )
    except ValidationError:
        print("Проверка 1С остановлена (configuration).")
        return 2
    except ODataIssue as exc:
        reason = (
            exc.code
            if exc.http_status is None
            else f"{exc.code}, HTTP {exc.http_status}"
        )
        print(f"Проверка 1С остановлена ({reason}).")
        return 2
    if args.sales_register:
        if snapshot.register_check is None:
            print("Сверка с регистром недоступна по результатам проверки чеков.")
            return 2
        print(snapshot.register_check.model_dump_json(indent=2))
        return int(snapshot.register_check.status != "matched")
    print(snapshot.audit.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
