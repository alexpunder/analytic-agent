"""Перенос настроек РАСК из локального проекта в уже обновлённый профиль Сводки."""

import argparse
import json
import re
from io import StringIO
from pathlib import Path
from shutil import copyfile

from dotenv import dotenv_values

from src.integrations.onec.odata_planning import PlanningProfile

ROOT = Path(__file__).resolve().parents[2]


def sync_pilot_dates(source: Path, target: Path) -> None:
    """Обновить дату пилота только для той же карты и уже включённого пилота."""
    relative = Path("inputs/owner-cost-profile.json")
    installed = target / relative
    if not installed.is_file() or not (source / relative).is_file():
        return
    local = json.loads((source / relative).read_text(encoding="utf-8-sig"))
    old = json.loads(installed.read_text(encoding="utf-8-sig"))
    if (
        isinstance(old, dict)
        and old.get("pilot_through") == "2026-12-20"
        and old.get("valid_from") == "2026-11-01"
        and local == old | {"pilot_through": "2026-12-31"}
    ):
        installed.write_text(
            json.dumps(local, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def activate(source: Path, target: Path) -> None:
    """Обновить только профиль той же публикации после установки версии с REST."""
    env = target / ".env"
    if (
        not (target / "lib/src/integrations/marketplaces/rask_live.pyc").is_file()
        or not env.is_file()
    ):
        raise ValueError("Сначала обновите Сводку в папке действующего профиля.")
    current = dotenv_values(env)
    config = dotenv_values(source / ".env")
    if not config.get("RASK_API_KEY") or config.get("RASK_MODE") != "live":
        raise ValueError("Сначала настройте рабочий профиль РАСК в проекте.")
    if (
        current.get("RASK_API_KEY")
        and current["RASK_API_KEY"] != config["RASK_API_KEY"]
    ):
        raise ValueError("В установке уже задан другой ключ РАСК.")
    for key, alias in (
        ("ONEC_ODATA_WEB_URL", "LINK_1C"),
        ("ONEC_ODATA_USERNAME", "LOGIN_1C"),
    ):
        if not current.get(key) or current[key] != (
            config.get(key) or config.get(alias)
        ):
            raise ValueError("Профили подключения к 1С не совпадают.")
    fields = {
        "RASK_MODE",
        "RASK_API_KEY",
        "ONEC_ODATA_ARCHIVE_2025",
        "ONEC_ODATA_REPORT_FROM",
        "ONEC_ODATA_REPORT_THROUGH",
        "ONEC_ODATA_PILOT_DAY",
    }
    smtp = {"SMTP_FROM", "SMTP_HOSTNAME", "SMTP_PORT", "SMTP_LOGIN", "SMTP_API_KEY"}
    if not current.get("SMTP_REPORT_BASE_URL"):
        fields.add("SMTP_REPORT_BASE_URL")
        config["SMTP_REPORT_BASE_URL"] = "http://127.0.0.1:8517/"
    if not any(current.get(k) for k in smtp):
        fields.update(smtp)
    if config.get("AGENT_PRODUCTION_PROFILE_PATH") and not current.get(
        "AGENT_PRODUCTION_PROFILE_PATH"
    ):
        path = Path(config["AGENT_PRODUCTION_PROFILE_PATH"])
        if path.is_absolute() or path.parent != Path("data"):
            raise ValueError("Нужен относительный путь к профилю внутри data.")
        PlanningProfile.model_validate_json((source / path).read_bytes())
        if (target / path).exists() and (target / path).read_bytes() != (
            source / path
        ).read_bytes():
            raise ValueError("В папке уже есть другой профиль планирования.")
        if not (target / path).exists():
            copyfile(source / path, target / path)
        fields.update(
            ("AGENT_PRODUCTION_PLANNING_ENABLED", "AGENT_PRODUCTION_PROFILE_PATH")
        )
    body = env.read_text(encoding="utf-8-sig")
    for key in sorted(fields):
        value = config.get(key)
        if value is None:
            continue
        if any(c in value for c in ("\r", "\n", "\0", "${")):
            raise ValueError("Недопустимый формат параметра.")
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        line = f"{key}='{escaped}'"
        pattern = rf"(?m)^[ \t]*(?:export[ \t]+)?{key}[ \t]*=.*$"
        if re.search(pattern, body):
            body = re.sub(pattern, lambda _, replacement=line: replacement, body)
        else:
            body = body.rstrip("\n") + "\n" + line + "\n"
    check = dotenv_values(stream=StringIO(body))
    if any(check.get(k) != config[k] for k in fields if k in config) or any(
        check.get(k) != v for k, v in current.items() if k not in fields
    ):
        raise ValueError("Не удалось сохранить существующие настройки.")
    default_profile = Path("inputs/owner-cost-profile.json")
    if all(
        Path(values.get("AGENT_OWNER_COST_PROFILE_PATH") or default_profile)
        == default_profile
        for values in (config, current)
    ):
        sync_pilot_dates(source, target)
    # Сохраняем ACL исходного файла с секретами.
    env.write_text(body, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    try:
        activate(ROOT, parser.parse_args().installation.resolve())
    except (ValueError, OSError):
        parser.exit(
            1,
            "Проверьте версию Сводки, профиль 1С и настройки РАСК. Существующий ключ не заменяется.\n",
        )
    print("Профиль РАСК включён. Перезапустите Сводку.")
