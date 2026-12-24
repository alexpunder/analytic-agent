"""Проверка содержимого перед заменой входов аналитического ядра."""

import re
from datetime import datetime
from pathlib import Path

from src.integrations.onec.odata_planning import PlanningProfile
from src.integrations.onec.odata_production import ProductionProfile
from src.integrations.onec.odata_shipments import ShipmentProfile
from src.preferences.profile import atomic_write
from src.reports.owners.workbooks import (
    MAX_BOOK,
    MAX_PROFILE,
    MONTHS,
    CostProfile,
    WorkbookFile,
    _book,
    _employees,
    normalized,
    read_cost_book,
)

BOOKS = {
    "AGENT_OWNER_TIMESHEET_PATH": "Табель.xlsx",
    "AGENT_OWNER_COST_BOOK_PATH": "Себестоимость.xlsx",
    "AGENT_OWNER_COST_PROFILE_PATH": "owner-cost-profile.json",
    "ONEC_ODATA_SHIPMENTS_PROFILE_PATH": "shipments.json",
    "ONEC_ODATA_PRODUCTION_PROFILE_PATH": "production.json",
    "AGENT_PRODUCTION_PROFILE_PATH": "planning.json",
}
DOCUMENTS = "Документы"
LABELS = dict(
    zip(
        BOOKS,
        (
            "Производственный табель",
            "Калькулятор себестоимости",
            "Карта цен SKU",
            "Правила каналов 1С",
            "Профиль производства",
            "Профиль планирования",
        ),
        strict=True,
    )
)


def inspect_document(field, body):
    is_json = BOOKS[field].endswith(".json")
    if len(body) > (MAX_PROFILE if is_json else MAX_BOOK):
        raise ValueError("Размер документа превышает допустимый.")
    if is_json:
        model = {
            "AGENT_OWNER_COST_PROFILE_PATH": CostProfile,
            "ONEC_ODATA_SHIPMENTS_PROFILE_PATH": ShipmentProfile,
            "ONEC_ODATA_PRODUCTION_PROFILE_PATH": ProductionProfile,
            "AGENT_PRODUCTION_PROFILE_PATH": PlanningProfile,
        }[field]
        profile = model.model_validate_json(body)
        if isinstance(profile, CostProfile):
            if profile.valid_through < profile.valid_from:
                raise ValueError("Срок цен не согласован.")
            return (
                f"Цены с {profile.valid_from} по {profile.valid_through}. За пределами периода покрытие ограничено."
                + (
                    f" Пилот по {profile.pilot_through}."
                    if profile.pilot_through
                    else ""
                )
            )
        return "Структура проверена. Привязка к базе проверяется при расчёте."
    file = WorkbookFile(body=body)
    if field == "AGENT_OWNER_COST_BOOK_PATH":
        book = read_cost_book(file)
        if not book.cards:
            raise ValueError("Отсутствуют карточки.")
        return f"Карточек — {len(book.cards)}. Срок действия определяет карта цен."
    workbook = _book(file)
    months = []
    try:
        for sheet in workbook:
            match = re.fullmatch(r"([а-я]+) (20\d\d)", normalized(sheet.title))
            if match and match[1] in MONTHS:
                month, year = MONTHS.index(match[1]) + 1, int(match[2])
                _employees(sheet, year, month)
                months.append(f"{month:02d}.{year}")
    finally:
        workbook.close()
    if not months:
        raise ValueError("Не найдены месяцы табеля.")
    return "Проверены месяцы " + ", ".join(months) + ". Остальные периоды не покрыты."


def install_document(profile, field, body):
    status = inspect_document(field, body)
    path = profile.root / "inputs" / BOOKS[field]
    atomic_write(path, body)
    return str(path.relative_to(profile.root)), status


def document_status(profile, field):
    path = profile.root / Path(
        profile.values().get(field) or ("inputs/" + BOOKS[field])
    )
    if not path.is_file():
        return "Файл не выбран"
    with path.open("rb") as f:
        status = inspect_document(field, f.read(MAX_BOOK + 1))
    stamp = datetime.fromtimestamp(path.stat().st_mtime)
    return f"{stamp:%d.%m.%Y %H:%M} · {status}"
