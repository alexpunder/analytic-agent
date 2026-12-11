"""Ручной технический запуск 1С без агента: load или чтение сохранённого запуска."""

import argparse
import asyncio
import json
import sqlite3

from pydantic import ValidationError

from src.core.config import AppSettings
from src.integrations.onec.client import OneCError
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.models import OneCRequest
from src.integrations.onec.service import OneCService


def main() -> None:
    """Показать ID/полноту загрузки без исходных тел, секретов и превью.

    load использует явный ONEC_MODE и ONEC_ENABLED; live дополнительно требует
    подтверждённого профиля оператора. get читает только свою область, даже если
    сбор выключен. Коды: 0 — complete, 1 — partial/unavailable, 2 — неверные
    настройки/аргументы, выключенный сбор или недоступный ID. running после
    перезапуска не признаётся complete. Валидационные ошибки не печатают входы.
    """
    parser = argparse.ArgumentParser(description="Ограниченный адаптер 1С, без LLM")
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("load")
    load.add_argument(
        "--kind", choices=("metadata_list", "metadata_detail", "query"), required=True
    )
    load.add_argument("--meta-type")
    load.add_argument("--name-mask")
    load.add_argument("--filter")
    load.add_argument(
        "--template-id", choices=("connection_probe_v1", "numeric_probe_v1")
    )
    saved = commands.add_parser("get")
    saved.add_argument("--run-id", required=True)
    args = parser.parse_args()
    try:
        service = OneCService(OneCSettings(), AppSettings().owner_id)
        if args.command == "load":
            query = OneCRequest(
                kind=args.kind,
                meta_type=args.meta_type,
                name_mask=args.name_mask,
                filter=args.filter,
                template_id=args.template_id,
            )
            result = asyncio.run(service.load(query))
        else:
            record = asyncio.run(service.store.get(args.run_id))
            if record is None:
                print("Запуск недоступен в текущей области владельца/базы/режима.")
                raise SystemExit(2)
            if record["result"] is None:
                print(
                    "Запуск не завершён; после перезапуска running может означать прерванную загрузку."
                )
                raise SystemExit(1)
            result = record["result"]
        print(
            json.dumps(
                result.model_dump(mode="json", exclude={"preview"}),
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(0 if result.status == "complete" else 1)
    except (ValidationError, OneCError, sqlite3.Error, OSError):
        print(
            "Не удалось выполнить операцию 1С. Проверьте аргументы, настройки доступа и локальное хранилище; чувствительные значения не выводятся."
        )
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
