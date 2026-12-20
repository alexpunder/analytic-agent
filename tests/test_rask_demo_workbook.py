"""Учебный XLSX с явным профилем, точными числами и проверяемым происхождением."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO

import pytest
from openpyxl import load_workbook

from src.integrations.marketplaces import rask_workbook as rask


@pytest.fixture
def demo_file(tmp_path):
    path = tmp_path / "rask-demo.xlsx"
    path.write_bytes(rask.demo_workbook_bytes())
    return path


def test_read_demo_roundtrips_exact_values_and_scope(demo_file):
    snapshot = rask.read_demo_workbook(demo_file)
    assert (snapshot.profile, snapshot.mode) == (rask.PROFILE, "mock")
    assert (snapshot.marketplace, snapshot.account_id, snapshot.currency) == (
        "wb",
        "demo-rask-wb",
        "RUB",
    )
    assert snapshot.file_sha256 == sha256(demo_file.read_bytes()).hexdigest()
    previous, current = snapshot.weeks
    assert [row.week_start for row in snapshot.weeks] == [
        date(2026, 11, 23),
        date(2026, 11, 30),
    ]
    assert previous.returns == 0
    assert previous.rask_gross_margin is None and current.ending_stock is None
    assert (current.deliveries, current.refusals, current.sales, current.returns) == (
        16,
        3,
        13,
        1,
    )
    assert (
        current.realization_before_spp,
        current.realization_after_spp,
        current.seller_transfer,
        current.cost_of_sales,
        current.rask_gross_margin,
    ) == tuple(map(Decimal, ("1220.03", "1100.02", "1000.01", "-500.50", "200.05")))
    assert (
        rask.RaskDemoSnapshot.model_validate_json(snapshot.model_dump_json())
        == snapshot
    )


@pytest.mark.parametrize(
    ("cell", "value", "message"),
    [
        ("A1", "unknown", "маркера"),
        ("C1", "real-account", "область"),
        ("D1", "CNY", "валюта"),
        ("C2", "Неверная колонка", "Заголовки"),
        ("A4", "2026-11-23", "дубли"),
        ("A4", "2026-12-01", "дата"),
        ("G4", "=1+2", "формула"),
        ("G4", 1.23, "значение"),
        ("D4", -1, "значение"),
    ],
)
def test_rejects_mismatched_demo_workbook(demo_file, cell, value, message):
    workbook = load_workbook(BytesIO(demo_file.read_bytes()))
    workbook.active[cell] = value
    workbook.save(demo_file)
    workbook.close()
    with pytest.raises(rask.RaskWorkbookError, match=message):
        rask.read_demo_workbook(demo_file)


def test_size_and_archive_budgets(demo_file, monkeypatch):
    with monkeypatch.context() as settings:
        settings.setattr(rask, "MAX_FILE_BYTES", 1)
        with pytest.raises(rask.RaskWorkbookError, match="размера"):
            rask.read_demo_workbook(demo_file)
    monkeypatch.setattr(rask, "MAX_UNPACKED_BYTES", 1)
    with pytest.raises(rask.RaskWorkbookError, match="распаковки"):
        rask.read_demo_workbook(demo_file)
