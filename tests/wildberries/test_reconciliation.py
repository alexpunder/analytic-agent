"""Офлайн-подготовка пилота: точная сверка, явные определения, отсутствие сети."""

import asyncio
import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from scripts import check_wb_pilot as cli
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.reconciliation import (
    ControlMetric,
    WBControlTotals,
    reconcile_wb_report,
    wb_pilot_preflight,
)
from src.reports.store import WBReportStore
from src.reports.wb import WBReportService

pytestmark = pytest.mark.anyio


@pytest.fixture
async def report(wb_service):
    from datetime import date

    store = WBReportStore(
        wb_service.settings.database_path, "test-owner", "test-account", "mock"
    )
    return await WBReportService(WBWeeklySummaryService(wb_service), store).create(
        date(2026, 11, 30)
    )


@pytest.fixture
def controls(report):
    return WBControlTotals(
        account_id=report.summary.account_id,
        mode="mock",
        period=report.summary.period,
        timezone="Europe/Moscow",
        methodology_version=report.summary.methodology_version,
        source_name="Синтетический контроль",
        metrics=[
            ControlMetric(
                id="revenue_before_spp",
                unit="money",
                currency="RUB",
                value="1500.00",
                definitions_match=True,
            )
        ],
    )


def test_preflight_has_no_secrets_or_access_claim():
    settings = WBSettings(
        _env_file=None,
        enabled=True,
        mode="live",
        account_id="private-account",
        api_token="SECRET-TOKEN",
    )
    result = wb_pilot_preflight(settings)
    assert result["ready_to_attempt"] is True
    assert result["access_verified"] is False
    assert "SECRET" not in str(result) and "private-account" not in str(result)
    settings.mode = "mock"
    assert wb_pilot_preflight(settings)["ready_to_attempt"] is False
    assert settings.mode == "mock"


async def test_exact_match_tolerance_and_mismatch(report, controls):
    original = report.model_dump_json()
    result = reconcile_wb_report(report, controls)
    assert result.status == "matched"
    assert result.rows[0].difference == Decimal("0.00")
    controls.metrics[0].value = Decimal("1499.99")
    result = reconcile_wb_report(report, controls)
    assert result.status == "mismatch" and result.rows[0].difference == Decimal("0.01")
    controls.metrics[0].tolerance = Decimal("0.01")
    assert reconcile_wb_report(report, controls).status == "matched"
    assert report.model_dump_json() == original


async def test_difference_keeps_low_digits_for_large_decimal(report, controls):
    metric = next(m for m in report.summary.metrics if m.id == "revenue_before_spp")
    metric.current.value = Decimal("1E+70")
    controls.metrics[0].value = Decimal("0.01")
    result = reconcile_wb_report(report, controls)
    assert result.rows[0].difference == Decimal("9" * 70 + ".99")


@pytest.mark.parametrize(
    "field,value",
    [
        ("account_id", "other"),
        ("mode", "live"),
        ("methodology_version", "future"),
        ("period", {"start": "2026-11-23", "end": "2026-11-29"}),
    ],
)
async def test_metadata_mismatch_is_not_comparable(report, controls, field, value):
    data = controls.model_dump(mode="json")
    data[field] = value
    result = reconcile_wb_report(report, WBControlTotals.model_validate(data))
    assert result.status == "not_comparable"
    assert result.rows[0].actual is None


@pytest.mark.parametrize(
    "changes",
    [
        {"definitions_match": False},
        {"unit": "percent"},
        {"currency": "USD"},
        {"id": "unknown_metric"},
        {"id": "cost_of_goods"},
    ],
)
async def test_definition_units_currency_and_unknowns(report, controls, changes):
    data = controls.model_dump(mode="json")
    data["metrics"][0].update(changes)
    result = reconcile_wb_report(report, WBControlTotals.model_validate(data))
    assert result.status == "not_comparable"
    assert result.rows[0].actual is None


@pytest.mark.parametrize(
    "status,value", [("partial", "1500.00"), ("unavailable", None), ("undefined", None)]
)
async def test_partial_and_null_are_not_zero(report, controls, status, value):
    metric = next(m for m in report.summary.metrics if m.id == "revenue_before_spp")
    metric.current.status = status
    metric.current.value = Decimal(value) if value else None
    result = reconcile_wb_report(report, controls)
    assert result.status == "unavailable"
    assert result.rows[0].actual is None and result.rows[0].difference is None


@pytest.mark.parametrize(
    "changes",
    [
        {"value": 0.1},
        {"value": True},
        {"value": "NaN"},
        {"tolerance": "-0.01"},
        {"unit": "item", "value": "1.5"},
        {"definitions_match": "yes"},
    ],
)
def test_ambiguous_control_numbers_are_rejected(changes):
    data = {
        "id": "orders_units",
        "unit": "item",
        "value": "3",
        "definitions_match": True,
    }
    data.update(changes)
    with pytest.raises(ValidationError):
        ControlMetric.model_validate(data)


async def test_duplicate_controls_are_rejected(controls):
    data = controls.model_dump(mode="json")
    data["metrics"] *= 2
    with pytest.raises(ValidationError, match="повторяются"):
        WBControlTotals.model_validate(data)


async def test_cli_preflight_is_offline_and_safe(monkeypatch, capsys):
    monkeypatch.setenv("WB_MODE", "mock")
    monkeypatch.setenv("WB_API_TOKEN", "SECRET-TOKEN")
    monkeypatch.setattr(
        cli.asyncio, "run", lambda *a: pytest.fail("No async work for preflight")
    )
    monkeypatch.setattr("sys.argv", ["check_wb_pilot.py", "preflight"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    text = capsys.readouterr().out
    assert "SECRET" not in text
    assert json.loads(text)["access_verified"] is False


async def test_cli_reconciles_saved_report_without_loading_source(
    report, controls, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("WB_ACCOUNT_ID", "test-account")
    monkeypatch.setattr(
        "src.integrations.wildberries.service.WBService.load",
        AsyncMock(side_effect=AssertionError("No WB requests")),
    )
    # Переносим только разрешённый корень вывода CLI в изолированный tmp_path.
    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    control_file = tmp_path / "control.json"
    control_file.write_text(controls.model_dump_json(), encoding="utf-8")
    output = tmp_path / "data" / "result.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "check_wb_pilot.py",
            "reconcile",
            "--report-id",
            report.report_id,
            "--control",
            str(control_file),
            "--output",
            str(output),
        ],
    )
    with pytest.raises(SystemExit) as error:
        await asyncio.to_thread(cli.main)
    assert error.value.code == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["status"] == "matched" and result["mode"] == "mock"
    assert result["rows"][0]["difference"] == "0.00"
    assert "1500" not in capsys.readouterr().out


async def test_cli_rejects_output_outside_data_before_reading(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    outside = tmp_path / "unsafe.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "check_wb_pilot.py",
            "reconcile",
            "--report-id",
            "missing",
            "--control",
            "missing.json",
            "--output",
            str(outside),
        ],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2 and not outside.exists()
