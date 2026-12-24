from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from uuid import UUID

import pytest
from openpyxl import Workbook

from src.core.config import AppSettings
from src.integrations.onec.odata_products import CostSale
from src.reports.owners.constants import ChannelId
from src.reports.owners.live_costing import calculate_costs
from src.reports.owners.models import WeekPeriod
from src.reports.owners.presentation import limitation_label
from src.reports.owners.workbooks import (
    CostLink,
    CostProfile,
    WeeklyWorkbookFiles,
    WorkbookFile,
    read_cost_book,
    read_labor_hours,
)

WEEK = WeekPeriod(start=date(2026, 11, 30), end=date(2026, 12, 6))


def test_source_directory_takes_precedence_over_legacy_paths(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.config.PROJECT_ROOT", tmp_path)
    for key in ("TIMESHEET", "COST_BOOK", "COST_PROFILE"):
        monkeypatch.delenv(f"AGENT_OWNER_{key}_PATH", raising=False)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "Производственный табель 2026.xlsx").write_bytes(b"legacy timesheet")
    settings = AppSettings(_env_file=None)
    assert (
        WeeklyWorkbookFiles.from_settings(settings).timesheet.body
        == b"legacy timesheet"
    )

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "Табель.xlsx").write_bytes(b"timesheet")
    (inputs / "Себестоимость.xlsx").write_bytes(b"calculator")
    (inputs / "owner-cost-profile.json").write_bytes(b"profile")
    configured = WeeklyWorkbookFiles.from_settings(settings)
    assert configured.timesheet.body == b"timesheet"
    assert configured.calculator.body == b"calculator"
    assert configured.sku_profile.body == b"profile"

    (inputs / "Табель.xlsx").unlink()
    monkeypatch.setenv("AGENT_OWNER_TIMESHEET_PATH", "inputs/Табель.xlsx")
    explicit = AppSettings(_env_file=None)
    assert WeeklyWorkbookFiles.from_settings(explicit).timesheet.body is None


def _file(w):
    out = BytesIO()
    w.save(out)
    return WorkbookFile(body=out.getvalue(), digest="fixture")


def _month(w, title, area=False):
    sheet = w.create_sheet(title)
    for day in range(1, 32):
        sheet.cell(4, day + 3 + (day > 15), day)
    if area:
        sheet.cell(8, 1, "Участок производства свечей")
    sheet.cell(9, 1, 1)
    sheet.cell(9, 2, "Тестовый сотрудник")
    return sheet


def test_timesheet_cross_month_matches_exact_roster_without_preserving_person_data():
    workbook = Workbook()
    november = _month(workbook, "Ноябрь 2026")
    december = _month(workbook, "Декабрь 2026", area=True)
    november.cell(9, 34, "Я")
    november.cell(10, 34, 8)
    december.cell(9, 4, "Я")
    december.cell(10, 4, 6)
    december.cell(9, 5, "Я")
    for col in range(6, 10):
        december.cell(9, col, "В")
    result = read_labor_hours(_file(workbook), (WEEK,))[WEEK.start]
    assert result.hours["candles"] == Decimal(14)
    assert result.uncertain["candles"] == 1
    assert not result.complete("candles")
    assert not result.missing_days
    assert "Тестовый сотрудник" not in repr(result)


def _calculator():
    workbook = Workbook()
    sheet = workbook.create_sheet("Карточки")
    for i, label in enumerate(
        (
            "Лист калькулятора",
            "Карточка",
            "Сырьё, ₽/шт",
            "Упаковка, ₽/шт",
            "Итого по калькулятору",
        ),
        1,
    ):
        sheet.cell(4, i, label)
    for i, value in enumerate(("Свечи", "Свеча", 20, 2, 22), 1):
        sheet.cell(5, i, value)
    sheet.cell(6, 1, "Состав карточек")
    boxes = workbook.create_sheet("Цены коробок")
    boxes["B3"] = "Цена, ₽/шт"
    boxes["A4"], boxes["B4"] = "Коробка тест", 10
    summary = workbook.create_sheet("Свод")
    summary["A2"], summary["C2"] = "Руки, ₽/шт", 50
    detail = workbook.create_sheet("По номенклатуре")
    detail["A4"], detail["H4"] = "Канал", "Итого, ₽/шт"
    for i, value in enumerate(
        ("ЗЯ", "ЗЯ вкладыш тест", "упаковка ЗЯ (цена закупки 1С)", 400, 6, 0, 0, 6), 1
    ):
        detail.cell(5, i, value)
    return workbook


def test_cost_calculation_uses_signed_sales_and_separate_packing_not_book_month_totals():
    book = read_cost_book(_file(_calculator()))
    assert book.boxes["зя вкладыш тест"] == 6
    id_, packing = UUID(int=1), UUID(int=2)
    profile = CostProfile(
        valid_from=WEEK.start,
        valid_through=WEEK.end,
        version="test",
        links=(
            CostLink(
                item=id_, label="Свеча", card="Свеча", channel=ChannelId.GOLDEN_APPLE
            ),
        ),
        reseller_packs={packing: "ЗЯ вкладыш тест"},
    )
    sales = (
        CostSale(
            channel=ChannelId.GOLDEN_APPLE,
            item=id_,
            label="Свеча",
            kind="Запас",
            coffee=False,
            revenue=200,
            units=1,
        ),
        CostSale(
            channel=ChannelId.GOLDEN_APPLE,
            item=packing,
            label="Вкладыш",
            kind="Запас",
            coffee=False,
            revenue=10,
            units=1,
        ),
        CostSale(
            channel=ChannelId.RETAIL,
            item=id_,
            label="Свеча",
            kind="Запас",
            coffee=False,
            revenue=-200,
            units=-1,
        ),
    )
    result = calculate_costs(
        sales,
        {ChannelId.GOLDEN_APPLE: Decimal(210), ChannelId.RETAIL: Decimal(-200)},
        book,
        profile,
        WEEK,
    )
    assert result[ChannelId.GOLDEN_APPLE].net_cost == Decimal(78)
    assert result[ChannelId.GOLDEN_APPLE].gross_margin == Decimal(132)
    assert result[ChannelId.RETAIL].net_cost == Decimal(-72)
    assert result[ChannelId.RETAIL].covered_margin_percent is None
    scaled = profile.model_copy(
        update={"links": (profile.links[0].model_copy(update={"factor": Decimal(2)}),)}
    )
    scoped = calculate_costs(
        sales,
        {ChannelId.GOLDEN_APPLE: Decimal(210), ChannelId.RETAIL: Decimal(-200)},
        book,
        scaled,
        WEEK,
    )
    assert scoped[ChannelId.GOLDEN_APPLE].net_cost == Decimal(150)
    assert scoped[ChannelId.RETAIL].net_cost is None
    following = WeekPeriod(
        start=WEEK.start + timedelta(days=7), end=WEEK.end + timedelta(days=7)
    )
    with pytest.raises(ValueError, match="не покрывает весь период"):
        calculate_costs(sales, {}, book, profile, following)
    pilot = CostProfile.model_validate(
        profile.model_dump() | {"pilot_through": following.end}
    )
    continued = calculate_costs(
        sales,
        {ChannelId.GOLDEN_APPLE: Decimal(210), ChannelId.RETAIL: Decimal(-200)},
        book,
        pilot,
        following,
    )
    assert continued == result
    from src.reports.owners.models import MonthPeriod

    current = MonthPeriod(kind="month", start=date(2026, 11, 1), end=date(2026, 11, 30))
    previous = current.comparable(current.previous_start)
    prices = pilot.model_copy(update={"valid_from": current.start})
    assert (
        calculate_costs(
            sales,
            {ChannelId.GOLDEN_APPLE: Decimal(210), ChannelId.RETAIL: Decimal(-200)},
            book,
            prices,
            previous,
            comparison_for=current,
        )
        == result
    )
    for other in (None, previous, current.comparable(date(2025, 11, 1))):
        with pytest.raises(ValueError, match="не покрывает"):
            calculate_costs(sales, {}, book, prices, previous, comparison_for=other)
    assert pilot.valid_through == WEEK.end
    beyond = WeekPeriod(
        start=following.start + timedelta(days=7), end=following.end + timedelta(days=7)
    )
    with pytest.raises(ValueError, match="не покрывает весь период"):
        calculate_costs(sales, {}, book, pilot, beyond)
    changed = (sales[0].model_copy(update={"label": "Другой товар"}), sales[1])
    partial = calculate_costs(
        changed, {ChannelId.GOLDEN_APPLE: Decimal(210)}, book, profile, WEEK
    )[ChannelId.GOLDEN_APPLE]
    assert partial.net_cost is None and partial.gross_margin is None
    assert partial.direct_cost == Decimal(6) and partial.audit.gaps[0].sku == str(id_)
    assert partial.covered_margin == Decimal(4)
    assert partial.covered_margin_percent == Decimal(40)
    assert "подтверждённая карточка" in limitation_label(
        partial.reason, fallback="См. ограничения раздела"
    )
    mismatch = calculate_costs(
        sales[:2], {ChannelId.GOLDEN_APPLE: Decimal(211)}, book, profile, WEEK
    )[ChannelId.GOLDEN_APPLE]
    assert mismatch.net_cost is None and mismatch.gross_margin is None
    assert mismatch.covered_margin_percent is None
    assert "расходится с выручкой" in limitation_label(mismatch.reason)


def test_cost_rejects_an_inconsistent_card():
    workbook = _calculator()
    workbook["Карточки"]["E5"] = 85
    with pytest.raises(ValueError, match="расходится"):
        read_cost_book(_file(workbook))


def test_timesheet_uses_department_only_for_unassigned_month():
    from src.integrations.onec.odata_timesheet import WorkshopHints

    book = Workbook()
    tab = _month(book, "Ноябрь 2026")
    tab.cell(9, 34, "Я")
    tab.cell(10, 34, 6)
    source = _file(book)
    first = read_labor_hours(source, (WEEK,))[WEEK.start]
    assert first.unknown_months == ((2026, 11),)
    hints = {(2026, 11): WorkshopHints({("тестовый", "сотрудник"): "body"})}
    second = read_labor_hours(source, (WEEK,), hints)[WEEK.start]
    assert second.hours["body"] == second.assigned_by_register == 6
    assert not second.unallocated_hours and "сотрудник" not in repr(second)
