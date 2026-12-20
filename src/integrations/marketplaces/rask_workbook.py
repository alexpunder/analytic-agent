"""Локальное чтение учебной книги с отдельными полями недельной сводки и ОПиУ."""

from datetime import date
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import Field, StrictInt, ValidationError, field_validator, model_validator

from src.integrations.marketplaces.models import Contract, Exact

PROFILE = "rask-demo-xlsx-v1"
SHEET = "Демо RASK"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_UNPACKED_BYTES = 12 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 100
MAX_WEEKS = 260

Count = Annotated[StrictInt, Field(ge=0)]


class RaskWorkbookError(ValueError):
    """Книга не соответствует ограниченному учебному профилю."""


class RaskWeek(Contract):
    """Поля файла со своими знаками. None обозначает пустую ячейку."""

    week_start: date
    deliveries: Count | None
    refusals: Count | None
    sales: Count | None
    returns: Count | None
    ending_stock: Count | None
    realization_before_spp: Exact | None
    realization_after_spp: Exact | None
    seller_transfer: Exact | None
    cost_of_sales: Exact | None
    rask_gross_margin: Exact | None

    @field_validator("week_start", mode="before")
    @classmethod
    def monday(cls, value: object) -> date:
        if type(value) is date:
            parsed = value
        elif isinstance(value, str) and len(value) == 10:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError("Ожидается дата YYYY-MM-DD")
        else:
            raise ValueError("Ожидается текстовая дата YYYY-MM-DD")
        if parsed.weekday() != 0:
            raise ValueError("Ожидается дата понедельника в формате YYYY-MM-DD")
        return parsed


class RaskDemoSnapshot(Contract):
    """Учебные значения из одного файла с зафиксированной областью и SHA-256."""

    profile: Literal["rask-demo-xlsx-v1"]
    mode: Literal["mock"] = "mock"
    marketplace: Literal["wb", "ozon", "yandex"]
    account_id: str = Field(pattern=r"^demo-[A-Za-z0-9._-]+$", max_length=80)
    currency: Literal["RUB"]
    file_name: str
    file_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    weeks: tuple[RaskWeek, ...] = Field(min_length=1, max_length=MAX_WEEKS)

    @model_validator(mode="after")
    def distinct_weeks(self):
        if len({row.week_start for row in self.weeks}) != len(self.weeks):
            raise ValueError("Книга содержит дубли недель")
        return self


HEADERS = (
    "Начало недели",
    "Доставки",
    "Отказы",
    "Продажи",
    "Возвраты",
    "Остатки на конец периода",
    "Реализация (до СПП)",
    "Реализация (после СПП)",
    "К перечислению за товар",
    "Себестоимость",
    "Валовая маржа RASK",
)


def demo_workbook_bytes() -> bytes:
    """Создать учебный XLSX с двумя неделями, нулями и пропусками."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET
    sheet.append((PROFILE, "wb", "demo-rask-wb", "RUB"))
    sheet.append(HEADERS)
    sheet.append(
        (
            "2026-11-23",
            15,
            2,
            13,
            0,
            40,
            "1300.30",
            "1200.20",
            "1100.10",
            "-520.15",
            None,
        )
    )
    sheet.append(
        (
            "2026-11-30",
            16,
            3,
            13,
            1,
            None,
            "1220.03",
            "1100.02",
            "1000.01",
            "-500.50",
            "200.05",
        )
    )
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def read_demo_workbook(path: Path) -> RaskDemoSnapshot:
    """Прочитать отмеченный учебный XLSX, сохранив исходные значения без расчёта KPI."""
    if path.suffix.casefold() != ".xlsx":
        raise RaskWorkbookError("Ожидается файл .xlsx")
    with path.open("rb") as stream:
        content = stream.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise RaskWorkbookError("Файл превышает лимит размера")
    buffer = BytesIO(content)
    try:
        with ZipFile(buffer) as archive:
            entries = archive.infolist()
            if (
                len(entries) > MAX_ARCHIVE_ENTRIES
                or sum(item.file_size for item in entries) > MAX_UNPACKED_BYTES
            ):
                raise RaskWorkbookError("XLSX превышает лимит распаковки")
        buffer.seek(0)
        workbook = load_workbook(buffer, read_only=True, keep_links=False)
        try:
            result = _read_sheet(workbook, path.name, sha256(content).hexdigest())
        finally:
            workbook.close()
    except RaskWorkbookError:
        raise
    except (
        BadZipFile,
        InvalidFileException,
        KeyError,
        ParseError,
        StopIteration,
        TypeError,
        ValueError,
    ):
        raise RaskWorkbookError(
            "Файл повреждён или данные не соответствуют учебному профилю"
        ) from None
    return result


def _read_sheet(workbook, file_name: str, digest: str) -> RaskDemoSnapshot:
    if workbook.sheetnames != [SHEET]:
        raise RaskWorkbookError(f"Ожидается единственный лист «{SHEET}»")
    sheet = workbook[SHEET]
    if (
        sheet.max_column != len(HEADERS)
        or not 3 <= (sheet.max_row or 0) <= MAX_WEEKS + 2
    ):
        raise RaskWorkbookError("Размер листа не соответствует учебному профилю")
    rows = sheet.iter_rows()
    metadata = tuple(cell.value for cell in next(rows))
    if metadata[0] != PROFILE or any(value is not None for value in metadata[4:]):
        raise RaskWorkbookError(
            "Нет маркера учебного профиля или метаданные содержат лишние поля"
        )
    if tuple(cell.value for cell in next(rows)) != HEADERS:
        raise RaskWorkbookError("Заголовки не совпадают с учебным профилем")
    weeks = []
    for number, row in enumerate(rows, start=3):
        values = tuple(cell.value for cell in row)
        if all(value is None for value in values):
            continue
        if any(cell.data_type in {"f", "e"} for cell in row):
            raise RaskWorkbookError(f"В строке {number} есть формула или ошибка Excel")
        try:
            weeks.append(
                RaskWeek(**dict(zip(RaskWeek.model_fields, values, strict=True)))
            )
        except ValidationError:
            raise RaskWorkbookError(
                f"Некорректная дата или значение в строке {number}"
            ) from None
    try:
        return RaskDemoSnapshot(
            profile=metadata[0],
            marketplace=metadata[1],
            account_id=metadata[2],
            currency=metadata[3],
            file_name=file_name,
            file_sha256=digest,
            weeks=tuple(weeks),
        )
    except ValidationError as error:
        if any(entry["loc"] == () for entry in error.errors()):
            raise RaskWorkbookError("Книга содержит дубли недель") from None
        raise RaskWorkbookError(
            "Неверная область книги, валюта или пустой отчёт"
        ) from None
