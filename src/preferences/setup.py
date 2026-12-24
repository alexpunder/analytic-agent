"""Общие действия окна настроек. Сеть и выпуск только по запросу."""

import asyncio
import sys
from datetime import date

from src.preferences.checks import (
    AI,
    FIELDS,
    ONEC,
    RASK,
    SMTP,
    check_model,
    check_onec,
    check_rask,
    check_smtp,
    model_settings,
    onec_settings,
    smtp_settings,
)
from src.preferences.documents import DOCUMENTS, install_document
from src.preferences.profile import PRIVATE
from src.preferences.schedule import apply_schedule, schedule_from

SCHEDULE = "Расписание"
SECTIONS = (*FIELDS, DOCUMENTS, SCHEDULE)
MASKED = PRIVATE | {"YANDEX_AISTUDIO_FOLDER_ID"}
DEFAULTS = {
    "SMTP_PORT": "1127",
    "SMTP_SECURITY": "ssl",
    "SVODKA_WEEKDAY": "0",
    "SVODKA_TIME": "10:28",
}


def values_for(profile, section, inputs):
    old = profile.values()
    allowed = (
        FIELDS.get(section, {})
        if section != SCHEDULE
        else ("SVODKA_SCHEDULE", "SVODKA_WEEKDAY", "SVODKA_TIME", "SVODKA_AUTO_SEND")
    )
    if section == ONEC:
        allowed = (*allowed, "ONEC_ODATA_ARCHIVE_2025")
    updates = {
        k: v.strip() if k != "ONEC_ODATA_PASSWORD" else v
        for k, v in inputs.items()
        if k in allowed and (v or k not in MASKED)
    }
    # При изменении адреса нельзя отправлять сохранённый пароль новому узлу.
    for address, secret in (
        ("ONEC_ODATA_WEB_URL", "ONEC_ODATA_PASSWORD"),
        ("SMTP_HOSTNAME", "SMTP_API_KEY"),
    ):
        if (
            address in updates
            and updates[address] != old.get(address)
            and secret not in updates
        ):
            updates[secret] = ""
    return DEFAULTS | old | updates


def overview(values):
    return {
        name: "Указаны"
        if all(values.get(key) for key in fields if key != "SMTP_RECIPIENT")
        else "Нужно заполнить"
        for name, fields in FIELDS.items()
    }


def save(profile, updates):
    profile.save(updates, migrate=getattr(sys, "frozen", False))
    profile.activate()


def save_section(profile, section, inputs):
    values = values_for(profile, section, inputs)
    updates = {key: values.get(key, "") for key in FIELDS.get(section, {})}
    if section == AI:
        model_settings(values)
    elif section == ONEC:
        onec_settings(values)
        updates["ONEC_ODATA_ENABLED"] = "true"
        if not values.get("ONEC_ODATA_REPORT_FROM"):
            updates["ONEC_ODATA_REPORT_FROM"] = f"{date.today().year - 2}-01-01"
    elif section == RASK:
        if not values.get("RASK_API_KEY"):
            raise ValueError("Введите ключ РАСК.")
        updates["RASK_MODE"] = "live"
    elif section == SMTP:
        smtp_settings(values)
    elif section == SCHEDULE:
        schedule_from(values)
        enabled = values.get("SVODKA_SCHEDULE") == "true"
        auto = enabled and values.get("SVODKA_AUTO_SEND") == "true"
        if auto:
            smtp_settings(values)
            if not values.get("SMTP_RECIPIENT"):
                raise ValueError("Нужен адрес получателя.")
        updates = {k: v for k, v in values.items() if k.startswith("SVODKA_")}
        updates["SVODKA_AUTO_SEND"] = str(auto).lower()
        previous = profile.values()
        if enabled or previous.get("SVODKA_SCHEDULE") == "true":
            apply_schedule(profile.root, values)
            try:
                save(profile, updates)
            except Exception:
                apply_schedule(profile.root, previous)
                raise
            return
    else:
        raise ValueError("Выберите раздел настроек.")
    save(profile, updates)


def add_document(profile, field, body):
    path, status = install_document(profile, field, body)
    changes = {field: path}
    if field == "AGENT_PRODUCTION_PROFILE_PATH":
        changes["AGENT_PRODUCTION_PLANNING_ENABLED"] = "true"
    save(profile, changes)
    return status


async def probe(section, values, *, paid=False, test_mail=False):
    if section == AI:
        return await check_model(values, paid=paid)
    if section == ONEC:
        return await check_onec(values)
    if section == RASK:
        return await check_rask(values)
    if section == SMTP:
        return await asyncio.to_thread(check_smtp, values, send_test=test_mail)
    raise ValueError("Подключение не выбрано.")
