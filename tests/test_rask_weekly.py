"""Сверка REST и XLSX в недельной сводке, включая разрывы календаря."""

import json
import re
from datetime import date, datetime
from decimal import Decimal
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from openpyxl import Workbook, load_workbook

from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.marketplaces.rask_api import (
    BASE_URL,
    GENERAL,
    GENERAL_DELIVERY,
    MOCK_KEY,
    SELLERS,
    WEEKLY,
    RaskClient,
    RaskMock,
)
from src.integrations.marketplaces.rask_data import RaskError
from src.integrations.marketplaces.rask_xlsm import load_rask_inputs, read_rask_book
from src.integrations.onec.odata import ODataSettings
from src.integrations.wildberries.config import WBSettings
from src.reports.onec_odata import ODataWeekReports
from src.reports.owners.constants import SectionId
from src.reports.owners.discussion import _demo_facts
from src.reports.owners.hybrid import HybridWeekService, hybrid_archive
from src.reports.owners.models import (
    MonthlyOwnerReportRequest,
    MonthPeriod,
    OwnerReportRequest,
)
from src.reports.owners.smtp import SmtpSettings, deliver_working_report
from src.storage.sqlite import SQLiteDatabase

START = date(2026, 11, 30)
END = date(2026, 12, 6)
YIELDS = (
    (48, "48 (23.11-29.11)", 43.20, 3, 5, 10.40, 4, 33.25, -4.5, 0),
    (49, "49 (30.11-30.11)", 12.35, 1, 1, 4.30, 12, 7.30, -0.5, 0),
    (49, "49 (01.12-06.12)", 50.10, 4, 7, None, 9, 41.80, -2.0, 0),
    (50, "50 (07.12-10.12)", 50, 5, 8, 6, 3, 40, -1.0, 0),
)


def _write_book(path, market, rows=YIELDS):
    book = Workbook()
    sheet = book.active
    sheet.title, line, ads, stock, units = {
        "wb": (
            "По неделям",
            10,
            "Реклама баланс + счет",
            "Остатки на складах",
            "Итого кол-во реализованного товара",
        ),
        "ozon": (
            "Периоды",
            13,
            "Внутренняя реклама",
            "Остатки на складах",
            "Итого кол-во реализованного товара",
        ),
        "yandex": (
            "По неделям",
            9,
            "Стоимость услуг продвижения (реклама)",
            "Количество остатков на складах",
            "Количество реализованного товара",
        ),
    }[market]
    revenue = (
        "Реализация до СПП"
        if market == "yandex"
        else "Вся стоимость реализованного товара до СПП"
    )
    orders = "Доставки" if market == "wb" else "Заказы"
    headers = (
        "Год",
        "Неделя",
        "Период",
        revenue,
        units,
        orders,
        ads,
        stock,
        "Продажи после СПП",
        "Возвраты после СПП",
        "Выкупы ЕАЭС после СПП",
        "Себестоимость реализованного товара",
        "Операционная прибыль",
    )
    for col, header in enumerate(headers, 1):
        sheet.cell(line, col, header)
    for i, row in enumerate(rows, line + 1):
        cost = 9 if market == "wb" else -9
        for col, value in enumerate((2026, *row, cost, 12), 1):
            sheet.cell(i, col, value)
    book.save(path)


@pytest.fixture
def manifest(tmp_path):
    books = {}
    for market, seller in (("wb", "101"), ("ozon", "102"), ("yandex", "103")):
        path = tmp_path / (market + ".xlsx")
        _write_book(path, market)
        books[market] = {
            "path": path.name,
            "seller_id": seller,
            "primary_revenue": market != "ozon",
        }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"books": books}), encoding="utf-8")
    return manifest_path


def test_rask_book_rejects_overlapping_periods(tmp_path):
    path = tmp_path / "overlap.xlsx"
    _write_book(path, "wb", (YIELDS[1], YIELDS[1], YIELDS[2]))
    with pytest.raises(RaskError, match="Пересечение"):
        read_rask_book(path, "wb")


@pytest.mark.anyio
async def test_rask_mock_routes_and_contract_match_weekly_book(manifest):
    inputs = load_rask_inputs(manifest)
    workbook = next(item.book for item in inputs if item.marketplace == "ozon")
    assert workbook is not None
    assert workbook.incomplete == frozenset({date(2026, 12, 7)})
    expected = next(row for row in workbook.weeks if row.start == START)
    assert expected.values.revenue == Decimal("62.45")
    assert expected.values.realized_units == 5
    assert expected.values.advertising is None
    assert expected.values.stock == 9
    requested = []
    mock = RaskMock(inputs)

    def handle(request):
        requested.append(request)
        return mock.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = RaskClient(http, MOCK_KEY)
        assert {seller.foreignSellerId for seller in await client.sellers()} == {
            "101",
            "102",
            "103",
        }
        assert await client.weekly("ozon", "102", (END, date(2026, 12, 13))) == (
            expected,
        )
        banner = await client.general("ozon", "102", START, END)
        assert banner.revenue == expected.values.revenue
        assert banner.realized_units == expected.values.realized_units
        assert banner.profit == expected.values.profit
        assert [r.url.path for r in requested] == [SELLERS, WEEKLY, GENERAL]
        assert requested[1].url.params.get_list("dateEndWeekWb") == [
            "2026-12-06T00:00:00+03:00",
            "2026-12-13T00:00:00+03:00",
        ]
        assert requested[2].url.params["deliveryMethod"] == GENERAL_DELIVERY
        assert all(req.headers["X-API-Key"] == MOCK_KEY for req in requested)
        assert (await http.get(BASE_URL + SELLERS)).status_code == 401
        assert (
            await http.get(BASE_URL + WEEKLY, headers=client.headers)
        ).status_code == 400
        assert (
            await http.get(
                BASE_URL + WEEKLY, params={"wbSellerIds": "999"}, headers=client.headers
            )
        ).status_code == 403
        assert (
            await http.post(BASE_URL + WEEKLY, headers=client.headers)
        ).status_code == 405
        assert (
            await http.get(BASE_URL + "/missing", headers=client.headers)
        ).status_code == 404


@pytest.mark.anyio
async def test_rask_modes_save_equal_weekly_report_metrics(
    manifest, tmp_path, monkeypatch
):
    async def forbidden(*args, **kwargs):
        pytest.fail("Площадка из профиля Раска не должна обращаться к прямому API")

    monkeypatch.setattr(HybridWeekService, "_wb", forbidden)
    monkeypatch.setattr(HybridWeekService, "_market", forbidden)
    monkeypatch.setattr(HybridWeekService, "_finance", forbidden)
    archive = hybrid_archive(tmp_path / "owners.sqlite3", "fixture")
    reports = []
    for route in ("workbook", "api_mock"):
        service = HybridWeekService(
            archive,
            ODataWeekReports(SQLiteDatabase(tmp_path / "memory.sqlite3"), "fixture"),
            onec=ODataSettings(_env_file=None, enabled=False),
            wb=WBSettings(_env_file=None),
            marketplace=MarketplaceSettings(
                _env_file=None, rask_mode=route, rask_manifest_path=manifest
            ),
        )
        request = OwnerReportRequest(week_start=START, include_yoy=True)
        run = await service.create(request)
        assert run.status == "ready", run.error
        assert (await service.create(request)).id == run.id
        report = await archive.get(run.id)
        assert report is not None
        reports.append(report)
        relevant = [s for s in report.sources if s.binding_key.startswith("rask-")]
        assert len(relevant) == 9
        assert all(
            s.snapshot_id and s.adapter_version.endswith(route)
            for s in relevant
            if s.period.start == START
        )
        assert all(not s.snapshot_id for s in relevant if s.period.start.year == 2025)

    def amounts(report):
        return {
            metric.id: (metric.value, metric.currency, metric.data_status)
            for section in report.sections
            for series in section.metric_series()
            for metric in (series.current, series.previous, series.year_ago)
            if metric
        }

    assert reports[0].id != reports[1].id
    assert amounts(reports[0]) == amounts(reports[1])
    view = _demo_facts(
        reports[1], SectionId.MARKETPLACES, "rask_operating_profit", "ozon"
    )
    assert len(view.facts) == 1
    assert "Раск · локальный mock REST · для сверки" in view.facts[0].text
    market = next(
        section.payload
        for section in reports[0].sections
        if section.id == SectionId.MARKETPLACES
    )
    for row in market.rows:
        by_metric = {
            series.current.definition_id: series.current.value for series in row.series
        }
        if row.channel == "lamoda":
            assert by_metric["revenue"] is None
            continue
        assert by_metric["revenue"] == Decimal("62.45")
        assert by_metric["average_price"] == Decimal("12.49")
        assert by_metric["rask_cost"] == Decimal("18")
        assert by_metric["rask_operating_profit"] == Decimal("24")
    summary = next(
        section.payload
        for section in reports[0].sections
        if section.id == SectionId.SUMMARY
    )
    assert set(summary.total_channels) == {"wb", "yandex"}
    assert next(
        item.current.value
        for item in summary.series
        if item.current.definition_id == "covered_revenue"
    ) == Decimal("124.90")


@pytest.mark.anyio
async def test_smtp_retries_rejected_working_snapshot_only_explicitly(
    manifest, tmp_path, monkeypatch
):
    archive = hybrid_archive(tmp_path / "smtp.sqlite3", "fixture")
    service = HybridWeekService(
        archive,
        ODataWeekReports(SQLiteDatabase(tmp_path / "memory.sqlite3"), "fixture"),
        onec=ODataSettings(_env_file=None, enabled=False),
        wb=WBSettings(_env_file=None),
        marketplace=MarketplaceSettings(
            _env_file=None, rask_mode="workbook", rask_manifest_path=manifest
        ),
    )
    run = await service.create(OwnerReportRequest(week_start=START))
    assert run.status == "ready", run.error
    settings = SmtpSettings(
        _env_file=None,
        hostname="smtp.example.test",
        login="fixture-login",
        api_key="fixture-key",
        sender="reports@example.test",
        report_base_url="https://reports.example.test/app",
    )
    recipient = "owner@example.test"
    attempts = []
    senders = []

    class Smtp:
        def __init__(self, hostname, port, *, context, timeout):
            assert hostname == settings.hostname and port == settings.port
            assert context.check_hostname

        def login(self, login, key):
            assert (login, key) == ("fixture-login", "fixture-key")

        def mail(self, sender):
            senders.append(sender)
            return 250, b""

        def rcpt(self, address):
            assert address == recipient
            return 250, b""

        def data(self, message):
            attempts.append(message)
            return (501 if len(attempts) == 1 else 250), b""

        def close(self):
            pass

    monkeypatch.setattr("src.reports.owners.smtp.smtplib.SMTP_SSL", Smtp)
    rejected = await deliver_working_report(archive, run.id, settings, recipient)
    assert (rejected.status, rejected.stage, rejected.code) == ("rejected", "data", 501)
    assert (
        await deliver_working_report(archive, run.id, settings, recipient)
    ).status == "rejected"
    with pytest.raises(ValueError, match="с другими адресами"):
        await deliver_working_report(
            archive, run.id, settings, "other@example.test", retry_rejected=True
        )
    corrected = settings.model_copy(update={"sender": "reports@verified.example.test"})
    sent = await deliver_working_report(
        archive, run.id, corrected, recipient, retry_rejected=True
    )
    assert (sent.status, sent.stage, sent.code) == ("sent", "data", 250)
    assert (
        await deliver_working_report(
            archive, run.id, corrected, recipient, retry_rejected=True
        )
    ).status == "sent"
    assert len(attempts) == 2 and senders == [settings.sender, corrected.sender]
    message = BytesParser(policy=policy.default).parsebytes(attempts[1])
    assert message["Message-ID"] == f"<{run.id}@verified.example.test>"
    assert "Демо" not in message["Subject"]
    assert message.get_body(("html",)) is None
    assert (
        f"https://reports.example.test/app?owner_report={run.id}"
        in message.get_body(("plain",)).get_content()
    )
    (attachment,) = message.iter_attachments()
    assert attachment.get_content_type() == "application/pdf"
    assert attachment.get_filename() == "owner-report-2026-11-30-2026-12-06-v1.pdf"
    pdf = attachment.get_payload(decode=True)
    assert pdf.startswith(b"%PDF-") and len(re.findall(rb"/Type /Page\b", pdf)) >= 7


@pytest.mark.anyio
async def test_month_uses_exact_fragments_and_yandex_monthly_cutoff(manifest, tmp_path):
    # У Яндекс Маркета первая неделя декабря вместе с 30 ноября.
    path = manifest.parent / "yandex.xlsx"
    mixed = (49, "49 (30.11-06.12)", 130, 12, 12, 7, 9, 100, -4, 0)
    _write_book(path, "yandex", (YIELDS[0], mixed, YIELDS[-1]))
    book = load_workbook(path)
    params = book.create_sheet("Параметры")
    params["I5"] = "Последняя_дата_продаж"
    params["I6"] = datetime(2026, 12, 6)
    income = book.create_sheet("ОПиУ - месяцы")
    income["D2"], income["G2"] = "2026 ИТОГО", "декабрь"
    income["C3"], income["G3"] = "Реализация до СПП", 91
    income["C55"], income["G55"] = "Итого количество реализованного товара, шт", 11
    income["C40"], income["G40"] = "Операционная прибыль (EBITDA)", 21
    book.save(path)

    archive = hybrid_archive(tmp_path / "monthly.sqlite3", "fixture")
    service = HybridWeekService(
        archive,
        ODataWeekReports(SQLiteDatabase(tmp_path / "memory.sqlite3"), "fixture"),
        onec=ODataSettings(_env_file=None, enabled=False),
        wb=WBSettings(_env_file=None),
        marketplace=MarketplaceSettings(
            _env_file=None, rask_mode="api_mock", rask_manifest_path=manifest
        ),
    )
    month = date(2026, 12, 1)
    run = await service.create(
        MonthlyOwnerReportRequest(month_start=month, through=END)
    )
    assert run.status == "ready", run.error
    saved = await archive.get(run.id)
    assert saved.context.periods.current == MonthPeriod(
        kind="month", start=month, end=END
    )
    assert saved.context.periods.current.partial
    marketplace = next(
        s.payload for s in saved.sections if s.id == SectionId.MARKETPLACES
    )
    amounts = {
        row.channel: {
            metric.current.definition_id: metric.current.value for metric in row.series
        }
        for row in marketplace.rows
    }
    assert amounts["wb"]["revenue"] == amounts["ozon"]["revenue"] == Decimal("50.10")
    assert amounts["yandex"]["revenue"] == Decimal("91")
    assert amounts["yandex"]["rask_ebitda"] == Decimal("21")
    assert amounts["yandex"]["rask_operating_profit"] is None
    later_run = await service.create(
        MonthlyOwnerReportRequest(month_start=month, through=date(2026, 12, 10))
    )
    later = await archive.get(later_run.id)
    source = next(
        s
        for s in later.sources
        if s.binding_key == "rask-yandex" and s.period.start == month
    )
    assert source.data_status == "unavailable"
