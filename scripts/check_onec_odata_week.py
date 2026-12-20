"""Сверить строки запасов с заголовками чеков 1С за закрытую неделю."""

import argparse
import asyncio
from datetime import date

from pydantic import ValidationError

from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_week import read_odata_week_audit


def main() -> int:
    """Прочитать явно выбранную неделю через локальные настройки подключения."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--week-start", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    try:
        audit = asyncio.run(read_odata_week_audit(ODataSettings(), args.week_start))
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
    print(audit.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
