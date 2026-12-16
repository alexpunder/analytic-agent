"""Ручной технический запуск 1С без агента: load или чтение сохранённого запуска."""

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

from pydantic import ValidationError

from src.core.config import AppSettings
from src.integrations.onec.client import OneCError
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.models import OneCRequest
from src.integrations.onec.profile import ProfileService, ProfileSpec
from src.integrations.onec.service import OneCService


def main() -> None:
    """Загрузить технический набор или проверить профиль без запуска агента.

    load использует явный ONEC_MODE и ONEC_ENABLED; live дополнительно требует
    подтверждённого профиля оператора. get читает только свою область, даже если
    сбор выключен. Коды: 0 — complete, 1 — partial/unavailable, 2 — неверные
    настройки/аргументы, выключенный сбор или недоступный ID. running после
    перезапуска не признаётся complete. Валидационные ошибки не печатают входы.
    profile-build/get/check работают офлайн по своей SQLite. build показывает
    квитанцию, get явно выводит состав выбранных метаданных и ручной spec.
    check возвращает код 1 при несовместимости, 0 при совпадении снимков,
    2 при ошибке; совпадение не подтверждает бизнес-маппинг и доступ к live.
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
    profile = commands.add_parser("profile-build")
    profile.add_argument("--run-id", action="append", required=True)
    profile.add_argument("--spec-file", type=Path)
    profile_get = commands.add_parser("profile-get")
    profile_get.add_argument("--profile-id", required=True)
    profile_check = commands.add_parser("profile-check")
    profile_check.add_argument("--profile-id", required=True)
    profile_check.add_argument("--run-id", action="append", required=True)
    profile_check.add_argument("--spec-file", type=Path)
    args = parser.parse_args()
    try:
        service = OneCService(OneCSettings(), AppSettings().owner_id)
        if args.command.startswith("profile-"):
            profiles = ProfileService(service.store)
            spec = None
            if getattr(args, "spec_file", None):
                with args.spec_file.open("rb") as file:
                    raw = file.read(256001)
                if len(raw) > 256000:
                    raise ValueError("Слишком большой файл профиля")
                spec = ProfileSpec.model_validate_json(raw)
            if args.command == "profile-build":
                spec = spec or ProfileSpec()
                output = asyncio.run(profiles.build(args.run_id, spec))
            elif args.command == "profile-check":
                output = asyncio.run(
                    profiles.compare(args.profile_id, args.run_id, spec)
                )
            else:
                output = asyncio.run(profiles.get(args.profile_id))
                if output is None:
                    raise ValueError("Профиль недоступен")
            # Профиль содержит имена объектов; полное содержимое доступно только
            # явным profile-get, а build выводит краткую квитанцию.
            exclude = (
                {"spec", "objects", "owner_id"}
                if args.command == "profile-build"
                else set()
            )
            print(output.model_dump_json(indent=2, exclude=exclude))
            raise SystemExit(
                1 if getattr(output, "status", None) == "incompatible" else 0
            )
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
    except (ValueError, ValidationError, OneCError, sqlite3.Error, OSError):
        print(
            "Не удалось выполнить операцию 1С. Проверьте аргументы, настройки доступа и локальное хранилище; чувствительные значения не выводятся."
        )
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
