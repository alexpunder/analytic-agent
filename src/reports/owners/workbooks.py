"""Локальные первичные книги недельного отчёта. Табель наружу отдаёт только итоги."""

import calendar
import hashlib
import io
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from uuid import UUID
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import Field, field_validator, model_validator

from src.core.config import AppSettings
from src.reports.owners.base import Contract, Date, Exact, Text
from src.reports.owners.constants import ChannelId
from src.reports.owners.models import ReportPeriod

TAB_VERSION = "owners-production-timesheet-v3"
COST_VERSION = "owners-cost-calculator-v1"
COST_PILOT_VERSION = "owners-cost-calculator-pilot-v1"
LABOR_RATE_VERSION = "owners-labor-nov-2026-dec-projection-v3"
AREAS = {"candles": "Свечи", "diffusers": "Диффузоры", "body": "ГШБ"}
MONTHS = "январь февраль март апрель май июнь июль август сентябрь октябрь ноябрь декабрь".split()
MONTH_REFERENCE_RATES = {
    "candles": Decimal("486.5"),
    "diffusers": Decimal("503.1"),
    "body": Decimal("490.8"),
}
AREA_HEADERS = {
    "участок производства свечей": "candles",
    "участок производства диффузеров": "diffusers",
    "участок производства гшб": "body",
}
WORK_MARKS = {"Я", "РВ"}
ABSENCE_MARKS = {"Б", "В", "НН", "О"}
MAX_BOOK = 4 * 1024 * 1024
MAX_PROFILE = 1024 * 1024


@dataclass(frozen=True)
class WorkbookFile:
    body: bytes | None = None
    digest: str | None = None
    issue: str | None = None

    @classmethod
    def read(cls, path: Path, limit: int = MAX_BOOK, *, fallback: Path | None = None):
        try:
            with path.open("rb") as file:
                body = file.read(limit + 1)
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and fallback is not None:
                return cls.read(fallback, limit)
            return cls(issue="Локальный исходный файл недоступен")
        if len(body) > limit:
            return cls(issue="Локальный файл превышает лимит чтения")
        return cls(body=body, digest=hashlib.sha256(body).hexdigest())


@dataclass(frozen=True)
class WeeklyWorkbookFiles:
    timesheet: WorkbookFile
    calculator: WorkbookFile
    sku_profile: WorkbookFile
    labor_reference: WorkbookFile | None = None

    @classmethod
    def from_settings(cls, settings: AppSettings):
        """Прочитать настроенные книги и сохранить совместимость со старыми путями."""

        def load(field: str, previous: str, limit: int = MAX_BOOK) -> WorkbookFile:
            fallback = (
                settings.resolve_path(Path(previous))
                if field not in settings.model_fields_set
                else None
            )
            return WorkbookFile.read(
                settings.resolve_path(getattr(settings, field)),
                limit,
                fallback=fallback,
            )

        return cls(
            timesheet=load(
                "owner_timesheet_path", "docs/Производственный табель 2026.xlsx"
            ),
            calculator=load(
                "owner_cost_book_path",
                "docs/Себестоимость_по_номенклатуре_ноябрь_2026_руки_50_₽.xlsx",
            ),
            sku_profile=load(
                "owner_cost_profile_path", "data/owner-cost-profile.json", MAX_PROFILE
            ),
            labor_reference=WorkbookFile.read(
                settings.resolve_path(settings.owner_labor_reference_path), MAX_PROFILE
            ),
        )


class LaborReference(Contract):
    source: Text
    weeks: dict[Date, dict[Literal["candles", "diffusers", "body"], Exact]]

    @field_validator("weeks")
    @classmethod
    def valid_weeks(cls, weeks):
        if any(
            day.weekday() or any(value < 0 for value in hours.values())
            for day, hours in weeks.items()
        ):
            raise ValueError(
                "Для контроля часов нужны понедельники и неотрицательные часы"
            )
        return weeks


def normalized(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("В исходной ячейке ожидается число")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("В исходной ячейке ожидается неотрицательное число")
    return amount


def _book(file: WorkbookFile):
    if file.body is None:
        raise ValueError(file.issue or "Книга недоступна")
    try:
        with zipfile.ZipFile(io.BytesIO(file.body)) as archive:
            infos = archive.infolist()
            if (
                len(infos) > 100
                or sum(row.file_size for row in infos) > 24 * 1024 * 1024
            ):
                raise ValueError("Книга превышает лимит распаковки")
        return load_workbook(
            io.BytesIO(file.body), data_only=True, read_only=True, keep_links=False
        )
    except (OSError, KeyError, zipfile.BadZipFile, InvalidFileException, ParseError):
        raise ValueError("Неподдерживаемая книга Excel") from None


@dataclass(frozen=True)
class LaborHours:
    hours: dict[str, Decimal]
    uncertain: dict[str, int]
    unallocated_hours: Decimal
    unallocated_entries: int
    missing_days: tuple[date, ...]
    unknown_months: tuple[tuple[int, int], ...] = ()
    assigned_by_register: Decimal = Decimal(0)

    def complete(self, area: str) -> bool:
        return not (
            self.uncertain.get(area) or self.unallocated_entries or self.missing_days
        )


def _employees(sheet, year, month):
    rows = []
    for index, row in enumerate(sheet.iter_rows(max_col=37, values_only=True)):
        if index < 500:
            rows.append(row)
        elif any(value is not None for value in row):
            raise ValueError("Вкладка табеля имеет неподдерживаемый размер")
    if len(rows) < 9 or not isinstance(rows[3][3], (float, int)):
        raise ValueError("Вкладка табеля имеет неподдерживаемый размер или заголовок")
    days_in_month = calendar.monthrange(year, month)[1]
    days = {
        int(value): index
        for index, value in enumerate(rows[3][3:35], 3)
        if type(value) in (float, int)
        and int(value) == value
        and 1 <= value <= days_in_month
    }
    if set(days) != set(range(1, days_in_month + 1)):
        raise ValueError("В заголовке табеля отсутствуют дни месяца")
    employee_rows = []
    area = None
    for index in range(7, len(rows)):
        row = rows[index]
        if isinstance(row[0], str) and not any(value is not None for value in row[1:]):
            area = AREA_HEADERS.get(normalized(row[0]), "other")
        if type(row[0]) not in (int, float) or not isinstance(row[1], str):
            continue
        name = normalized(row[1])
        if index + 1 == len(rows) or any(
            value is not None for value in rows[index + 1][:3]
        ):
            raise ValueError("В табеле неоднозначные парные строки сотрудника")
        employee_rows.append((name, area, row, rows[index + 1]))
    if not employee_rows:
        raise ValueError("В выбранном месяце табеля нет строк")
    return days, employee_rows


def read_labor_hours(
    file: WorkbookFile, periods: tuple[ReportPeriod, ...], hints=None
) -> dict[date, LaborHours]:
    """Использовать заголовки участков и точное совпадение сотрудника внутри книги."""
    workbook = _book(file)
    try:
        months = {}
        roster = defaultdict(set)
        for sheet in workbook:
            match = re.fullmatch(r"([а-я]+) (20\d\d)", normalized(sheet.title))
            if not match or match[1] not in MONTHS:
                continue
            month, year = MONTHS.index(match[1]) + 1, int(match[2])
            columns, entries = _employees(sheet, year, month)
            for name, area, _, _ in entries:
                if area:
                    roster[name].add(area)
            months[year, month] = (columns, entries)
        result = {}
        for period in periods:
            hours = dict.fromkeys(AREAS, Decimal(0))
            uncertain = defaultdict(int)
            unallocated = Decimal(0)
            unknown_count = 0
            assigned = Decimal(0)
            unknown_months = set()
            missing = []
            for offset in range((period.end - period.start).days + 1):
                day = period.start + timedelta(days=offset)
                if data := months.get((day.year, day.month)):
                    columns, entries = data
                else:
                    missing.append(day)
                    continue
                col = columns[day.day]
                if all(
                    row[col] is None and cells[col] is None
                    for _, _, row, cells in entries
                ):
                    missing.append(day)
                    continue
                recorded = defaultdict(int)
                for name, _, _, cells in entries:
                    if type(cells[col]) in (int, float) and cells[col] > 0:
                        recorded[name] += 1
                for name, area, row, cells in entries:
                    if area is None and len(roster[name]) == 1:
                        area = next(iter(roster[name]))
                    mapped = False
                    if (
                        area is None
                        and hints
                        and (hint := hints.get((day.year, day.month)))
                    ):
                        words = tuple(name.split())
                        if len(words) == 2:
                            area = hint.assignments.get(words)
                            mapped = area is not None
                    if area is None and isinstance(row[2], str):
                        area = {
                            "мастер участка гшб": "body",
                            "мастер участка диф": "diffusers",
                            "мастер уастка свечи": "candles",
                            "мастер участка свечи": "candles",
                            "специалист чз": "other",
                        }.get(normalized(row[2]))
                    if area == "other":
                        continue
                    mark, raw = row[col], cells[col]
                    if mark is None and raw is None:
                        continue
                    mark = mark.strip().upper() if isinstance(mark, str) else mark
                    if mark in ABSENCE_MARKS and raw in (None, 0):
                        continue
                    try:
                        amount = _number(raw)
                    except (ValueError, InvalidOperation):
                        amount = None
                    valid_work = (
                        mark in WORK_MARKS
                        and amount is not None
                        and 0 <= amount <= 24
                        and recorded[name] <= 1
                    )
                    if area is None:
                        if valid_work:
                            unallocated += amount
                            if amount:
                                unknown_months.add((day.year, day.month))
                        unknown_count += 1
                    elif valid_work:
                        hours[area] += amount
                        if mapped:
                            assigned += amount
                    else:
                        uncertain[area] += 1
            result[period.start] = LaborHours(
                hours,
                dict(uncertain),
                unallocated,
                unknown_count,
                tuple(missing),
                tuple(sorted(unknown_months)),
                assigned,
            )
        return result
    except (OSError, ParseError, zipfile.BadZipFile):
        raise ValueError("Не удалось прочитать листы табеля") from None
    finally:
        workbook.close()


class CostLink(Contract):
    item: UUID
    label: Text
    card: Text
    factor: Exact = Field(default=Decimal(1), gt=0, le=10000)
    divisor: Exact = Field(default=Decimal(1), gt=0, le=10000)
    channel: ChannelId | None = None


class CostProfile(Contract):
    valid_from: Date
    valid_through: Date
    version: Text
    pilot_through: Date | None = None
    links: tuple[CostLink, ...] = Field(max_length=10000)
    reseller_packs: dict[UUID, Text] = Field(default_factory=dict)
    wholesale_at_revenue: frozenset[UUID] = frozenset()
    weighted_cost_items: frozenset[UUID] = frozenset()

    @model_validator(mode="after")
    def pilot_extension(self):
        if self.pilot_through is not None and self.pilot_through <= self.valid_through:
            raise ValueError("Граница пилота должна быть позже срока действия цен")
        return self


@dataclass(frozen=True)
class CostBook:
    cards: dict[str, tuple[Decimal, Decimal]]
    boxes: dict[str, Decimal]
    labor: Decimal


def read_cost_book(file: WorkbookFile) -> CostBook:
    workbook = _book(file)
    try:
        sheet = workbook["Карточки"]
        if tuple(cell.value for cell in sheet[4][:5]) != (
            "Лист калькулятора",
            "Карточка",
            "Сырьё, ₽/шт",
            "Упаковка, ₽/шт",
            "Итого по калькулятору",
        ):
            raise ValueError("Лист карточек калькулятора имеет другую схему")
        cards = {}
        for group, label, materials, box, total in sheet.iter_rows(
            min_row=5, max_row=300, max_col=5, values_only=True
        ):
            if group == "Состав карточек":
                break
            if label is None:
                continue
            if not isinstance(label, str) or normalized(label) in cards:
                raise ValueError("Имена карточек неоднозначны")
            a, b = _number(materials), _number(box)
            if abs(a + b - _number(total)) > Decimal("0.01"):
                raise ValueError("Сумма сырья и коробки расходится с итогом карточки")
            cards[normalized(label)] = (a, b)
        boxes = {}
        if (
            workbook["Цены коробок"]["B3"].value != "Цена, ₽/шт"
            or workbook["Свод"]["A2"].value != "Руки, ₽/шт"
        ):
            raise ValueError("Не подтверждены единицы коробок или прямого труда")
        for name, price in workbook["Цены коробок"].iter_rows(
            min_row=4, max_row=100, max_col=2, values_only=True
        ):
            if isinstance(name, str) and isinstance(price, (int, float)):
                key = normalized(name)
                if key in boxes:
                    raise ValueError("Имена коробок неоднозначны")
                boxes[key] = _number(price)
        # Отдельные вкладыши и наклейки ЗЯ имеют индивидуальные цены в ведомости,
        # включая позиции, которых нет в сокращённом листе коробок.
        detail = workbook["По номенклатуре"]
        if detail["A4"].value != "Канал" or detail["H4"].value != "Итого, ₽/шт":
            raise ValueError("Не подтверждены единицы детальных цен ЗЯ")
        for (
            channel,
            label,
            reference,
            _,
            materials,
            box,
            hands,
            total,
        ) in detail.iter_rows(min_row=5, max_row=500, max_col=8, values_only=True):
            if (
                channel != "ЗЯ"
                or not isinstance(label, str)
                or reference != "упаковка ЗЯ (цена закупки 1С)"
                or not normalized(label).startswith(
                    ("зя коробка ", "зя вкладыш ", "упак ", "наклейка ")
                )
            ):
                continue
            price = _number(total)
            if _number(hands) != 0 or abs(
                _number(materials) + _number(box) - price
            ) > Decimal("0.01"):
                raise ValueError(
                    "Цена отдельной позиции ЗЯ не сходится со строкой калькулятора"
                )
            key = normalized(label)
            if key in boxes and boxes[key] != price:
                raise ValueError("Цена коробки ЗЯ расходится между листами")
            boxes[key] = price
        labor = _number(workbook["Свод"]["C2"].value)
        if not cards or not boxes:
            raise ValueError("Справочник карточек или коробок пуст")
        return CostBook(cards, boxes, labor)
    except (KeyError, OSError, ParseError, zipfile.BadZipFile, InvalidOperation):
        raise ValueError("Не удалось прочитать справочники себестоимости") from None
    finally:
        workbook.close()
