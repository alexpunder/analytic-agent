"""Чтение сохранённых недельных значений из рабочих книг Раска."""

import re
import warnings
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import Field, StrictBool

from src.integrations.marketplaces.models import Contract
from src.integrations.marketplaces.rask_data import (
    Marketplace,
    RaskError,
    RaskValues,
    RaskWeek,
    SellerId,
    sum_values,
)

MAX_BYTES = 64 * 1024 * 1024
MAX_UNPACKED = 192 * 1024 * 1024
MAX_ROWS = 1500
MAX_COLUMNS = 1000
PERIOD_LABEL = re.compile(r"\d+\s*\((\d{2})\.(\d{2})\s*[-–—]\s*(\d{2})\.(\d{2})\)")
COUNT_FIELDS = {
    "realized_units",
    "orders_units",
    "sold_units",
    "returned_units",
    "stock",
}
COMMON = {
    "delivered_units": "Доставки",
    "sold_units": "Продажи",
    "returned_units": "Возвраты",
    "sales_after_spp": "Продажи после СПП",
    "returns_after_spp": "Возвраты после СПП",
    "tax": "Налог",
    "vat": "НДС",
    "cost": "Себестоимость реализованного товара",
    "profit": "Операционная прибыль",
}
PROFILES = {
    "wb": (
        "По неделям",
        10,
        {
            "realized_units": "Итого кол-во реализованного товара",
            "revenue": "Вся стоимость реализованного товара до СПП",
            "after_spp": "Вся стоимость реализованного товара после СПП",
            "commission": "Фактическая комиссия",
            "logistics": "Стоимость логистики",
            "storage": "Хранение",
            "advertising": "Реклама баланс + счет",
            "stock": "Остатки на складах",
        },
    ),
    "ozon": (
        "Периоды",
        13,
        {
            "realized_units": "Итого кол-во реализованного товара",
            "revenue": "Вся стоимость реализованного товара до СПП",
            "orders_units": "Заказы",
            "orders_value": "Заказы сумма",
            "after_spp": "Вся стоимость реализованного товара после СПП",
            "eaes_after_spp": "Выкупы ЕАЭС после СПП",
            "commission": "Комиссия Факт",
            "logistics": "Итого логистика",
            "advertising": "Внутренняя реклама",
            "stock": "Остатки на складах",
        },
    ),
    "yandex": (
        "По неделям",
        9,
        {
            "realized_units": "Количество реализованного товара",
            "revenue": "Реализация до СПП",
            "orders_units": "Заказы",
            "orders_value": "Заказы до СПП",
            "after_spp": "Реализация после СПП",
            "commission": "Размещение товара на витрине (комиссия ЯМ)",
            "logistics": "Стоимость услуг логистики",
            "storage": "Стоимость услуг склада (хранение)",
            "advertising": "Стоимость услуг продвижения (реклама)",
            "stock": "Количество остатков на складах",
        },
    ),
}


class RaskBookInput(Contract):
    """Книга и явно назначенный ей кабинет. Покрытие подтверждает оператор."""

    path: Path
    seller_id: SellerId
    primary_revenue: StrictBool = False


class RaskManifest(Contract):
    """Выбранные каналы, остальные продолжают использовать штатные источники."""

    books: dict[Marketplace, RaskBookInput] = Field(min_length=1, max_length=3)


@dataclass(frozen=True)
class RaskBook:
    digest: str
    sheet: str
    weeks: tuple[RaskWeek, ...]
    ranges: dict[date, tuple[int, ...]]
    incomplete: frozenset[date]
    fragments: tuple[tuple[date, date, int, RaskValues], ...]
    monthly: dict[date, "RaskMonth"]


@dataclass(frozen=True)
class RaskMonth:
    end: date
    values: RaskValues
    evidence: str
    basis: str


@dataclass(frozen=True)
class RaskInput:
    marketplace: Marketplace
    spec: RaskBookInput
    book: RaskBook | None = None
    issue: str | None = None


def load_rask_inputs(manifest_path: Path) -> tuple[RaskInput, ...]:
    """Загрузить выбранные книги с независимым статусом каждой площадки."""
    try:
        with manifest_path.open("rb") as file:
            content = file.read(32_769)
        if len(content) > 32_768:
            raise ValueError
        manifest = RaskManifest.model_validate_json(content)
    except (OSError, ValueError):
        raise RaskError("Не удалось прочитать профиль книг Раска") from None
    result = []
    for market, spec in sorted(manifest.books.items()):
        try:
            book = read_rask_book(manifest_path.parent / spec.path, market)
        except RaskError as exc:
            result.append(RaskInput(market, spec, issue=str(exc)))
        else:
            result.append(RaskInput(market, spec, book=book))
    return tuple(result)


def read_rask_book(path: Path, market: Marketplace) -> RaskBook:
    """Прочитать значения без вычисления формул, макросов и внешних связей."""
    if path.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise RaskError("Для Раска ожидается книга XLSX или XLSM")
    try:
        with path.open("rb") as file:
            content = file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise RaskError("Книга Раска превышает лимит размера")
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 1600 or sum(e.file_size for e in entries) > MAX_UNPACKED:
                raise RaskError("Книга Раска превышает лимит распаковки")
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=".* extension is not supported and will be removed",
                category=UserWarning,
                module=r"openpyxl\.worksheet\._reader",
            )
            workbook = load_workbook(
                BytesIO(content), read_only=True, data_only=True, keep_links=False
            )
            try:
                return _read_weekly_sheet(workbook, market, sha256(content).hexdigest())
            finally:
                workbook.close()
    except RaskError:
        raise
    except (
        OSError,
        BadZipFile,
        InvalidFileException,
        KeyError,
        ParseError,
        StopIteration,
        ArithmeticError,
        TypeError,
        ValueError,
    ):
        raise RaskError(
            "Книга Раска недоступна или её недельный лист не распознан"
        ) from None


def _read_weekly_sheet(workbook, market: Marketplace, digest: str) -> RaskBook:
    name, header_row, profile = PROFILES[market]
    sheet = workbook[name]
    if not (
        header_row < (sheet.max_row or 0) <= MAX_ROWS
        and 1 <= (sheet.max_column or 0) <= MAX_COLUMNS
    ):
        raise RaskError("Размер недельного листа Раска вне поддерживаемых границ")
    rows = sheet.iter_rows(min_row=header_row, values_only=True)
    columns = defaultdict(list)
    for index, value in enumerate(next(rows)):
        if isinstance(value, str):
            columns[" ".join(value.split()).casefold()].append(index)
    required = {"year": "Год", "week": "Неделя", "period": "Период"}
    labels = required | COMMON | profile
    positions = {}
    for field, label in labels.items():
        matches = columns[label.casefold()]
        if len(matches) > 1 or (
            not matches and field in (*required, "revenue", "realized_units")
        ):
            raise RaskError(f"Неоднозначный или отсутствующий заголовок «{label}»")
        if matches:
            positions[field] = matches[0]
    groups = defaultdict(list)
    for number, row in enumerate(rows, header_row + 1):
        year, week, period = (row[positions[key]] for key in required)
        if week is None and (year is None or isinstance(year, str)):
            continue
        try:
            if type(year) is not int or type(week) is not int:
                raise ValueError
            start = date.fromisocalendar(year, week, 1)
            first, last = _interval(start, period)
            values = RaskValues(
                **{
                    field: _number(field, row[position])
                    for field, position in positions.items()
                    if field not in required
                }
            )
        except (ArithmeticError, ValueError):
            raise RaskError(
                f"Некорректный период или значение в строке {number}"
            ) from None
        groups[start].append((first, last, number, values))
    complete, incomplete, ranges = [], set(), {}
    for start, fragments in sorted(groups.items()):
        fragments.sort(key=lambda row: row[0])
        covered = set()
        for first, last, number, _ in fragments:
            days = {first + timedelta(days=i) for i in range((last - first).days + 1)}
            if covered & days:
                raise RaskError(f"Пересечение периодов в строке {number}")
            covered.update(days)
        if len(covered) != 7:
            incomplete.add(start)
            continue
        ranges[start] = tuple(number for _, _, number, _ in fragments)
        complete.append(
            RaskWeek(start=start, values=sum_values([r[3] for r in fragments]))
        )
    if not groups:
        raise RaskError("Недельный лист Раска не содержит данных")
    fragments = tuple(row for group in groups.values() for row in group)
    return RaskBook(
        digest,
        name,
        tuple(complete),
        ranges,
        frozenset(incomplete),
        fragments,
        _yandex_months(workbook) if market == "yandex" else {},
    )


def rask_month(book: RaskBook, start: date, end: date) -> RaskMonth | None:
    """Взять точные дневные границы фрагментов или сохранённый месячный ОПиУ."""
    rows = sorted(row for row in book.fragments if start <= row[0] <= row[1] <= end)
    if (
        sum((last - first).days + 1 for first, last, _, _ in rows)
        == (end - start).days + 1
    ):
        values = sum_values([row[3] for row in rows])
        line_ids = ", ".join(str(row[2]) for row in rows)
        return RaskMonth(
            end, values, f"лист «{book.sheet}», строки {line_ids}", "intervals"
        )
    income = book.monthly.get(start)
    if income is None or income.end != end:
        return None
    days_in_book = sum(
        (min(end, last) - max(start, first)).days + 1
        for first, last, _, _ in book.fragments
        if first <= end and last >= start
    )
    if days_in_book != (end - start).days + 1:
        return None
    # Остаток относится к дате конца, даже если продажи взяты из ОПиУ.
    stock = next((values.stock for _, last, _, values in rows if last == end), None)
    return RaskMonth(
        end,
        income.values.model_copy(update={"stock": stock}),
        income.evidence,
        income.basis,
    )


_MONTH_NAMES = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)
_YANDEX_INCOME_FIELDS = {
    "revenue": "Реализация до СПП",
    "after_spp": "Реализация после СПП",
    "cost": "Себестоимость реализованного товара",
    "logistics": "Стоимость услуг логистики",
    "commission": "Размещение товара на витрине (комиссия)",
    "storage": "Стоимость услуг склада (хранение)",
    "advertising": "Стоимость услуг продвижения (реклама)",
    "tax": "Налоги (кроме зарплатных)",
    "vat": "НДС",
    "ebitda": "Операционная прибыль (EBITDA)",
    "sold_units": "Продано, шт",
    "returned_units": "Возвращено, шт",
    "realized_units": "Итого количество реализованного товара, шт",
}


def _yandex_months(workbook) -> dict[date, RaskMonth]:
    name = "ОПиУ - месяцы"
    if name not in workbook or "Параметры" not in workbook:
        return {}
    marker, through = (
        row[0]
        for row in workbook["Параметры"].iter_rows(
            min_row=5,
            max_row=6,
            min_col=9,
            max_col=9,
            values_only=True,
        )
    )
    if marker != "Последняя_дата_продаж" or not isinstance(through, datetime):
        return {}
    cutoff = through.date()
    rows = list(
        workbook[name].iter_rows(min_row=2, max_row=70, max_col=40, values_only=True)
    )
    header = rows[0]
    if header[3] != f"{cutoff.year} ИТОГО":
        return {}
    data = {
        " ".join(row[2].split()): row for row in rows[1:] if isinstance(row[2], str)
    }
    result = {}
    for column in range(6, 40, 3):
        label = header[column]
        if label not in _MONTH_NAMES:
            continue
        start = date(cutoff.year, _MONTH_NAMES.index(label) + 1, 1)
        if start > cutoff:
            continue
        through = min(cutoff, start.replace(day=monthrange(start.year, start.month)[1]))
        try:
            values = RaskValues(
                **{
                    field: _number(field, data[label][column])
                    for field, label in _YANDEX_INCOME_FIELDS.items()
                    if label in data
                }
            )
        except (ArithmeticError, ValueError):
            continue
        if values.revenue is not None and values.realized_units is not None:
            result[start] = RaskMonth(
                through,
                values,
                f"лист «{name}», колонка {get_column_letter(column + 1)}",
                "opiu",
            )
    return result


def _interval(start: date, label: object) -> tuple[date, date]:
    match = PERIOD_LABEL.fullmatch(label.strip()) if isinstance(label, str) else None
    if not match:
        raise ValueError("Неверная подпись периода")
    a, b, c, d = map(int, match.groups())
    days = (start + timedelta(days=i) for i in range(7))
    dates = {(day.day, day.month): day for day in days}
    if (a, b) not in dates or (c, d) not in dates or dates[a, b] > dates[c, d]:
        raise ValueError("Период выходит за границы недели")
    return dates[a, b], dates[c, d]


def _number(field: str, value: object) -> int | Decimal | None:
    if value is None or (
        isinstance(value, str)
        and value
        in {
            "",
            "-",
            "—",
            "#N/A",
            "#REF!",
            "#DIV/0!",
            "#VALUE!",
            "#NUM!",
            "#NAME?",
            "#NULL!",
        }
    ):
        return None
    if type(value) not in (int, float):
        raise ValueError("Ожидается числовая ячейка")
    number = Decimal(str(value))
    if field in COUNT_FIELDS:
        if number != number.to_integral_value():
            raise ValueError("Ожидается целое количество")
        return int(number)
    with localcontext() as precision:
        precision.prec = 48
        return number.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
