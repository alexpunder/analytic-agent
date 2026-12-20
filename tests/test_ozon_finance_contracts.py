"""Проверки предоставленных схем, обхода финансового протокола и сохранения точности."""

import asyncio
import base64
import hashlib
import io
import json
import zipfile
from datetime import date
from decimal import Decimal

import httpx
import pytest
from jsonschema.exceptions import ValidationError as SchemaError
from openapi_schema_validator import OAS30Validator

from src.integrations.marketplaces.contracts import ozon_snapshot, validate_ozon
from src.integrations.marketplaces.models import MarketplaceScope, Window
from src.integrations.marketplaces.native import NativeSourceError
from src.integrations.marketplaces.ozon_finance import OzonFinanceCollector
from src.integrations.marketplaces.ozon_finance_mock import OzonFinanceMock
from src.integrations.marketplaces.ozon_models import OzonFinanceSnapshot
from src.integrations.marketplaces.planning import build_marketplace_plan


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("Real network is forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


@pytest.fixture
def window():
    return Window(start="2026-11-30", end="2026-12-06")


def collect(window, scenario="normal", **budgets):
    mock = OzonFinanceMock(window.start, scenario)
    collector = OzonFinanceCollector(
        "test-client", httpx.MockTransport(mock), **budgets
    )
    return asyncio.run(collector.collect(window)), mock


def test_snapshot_is_self_contained_and_vendor_changes_are_explicit():
    snapshot = ozon_snapshot()
    assert len(snapshot["source_sha256"]) == 64
    actions = [n["action"] for n in snapshot["normalizations"]]
    assert actions.count("remove_enum_null") == 3
    assert actions.count("normalize_date_placeholder") == 5
    assert "$ref" not in json.dumps(snapshot)
    for endpoint in snapshot["endpoints"].values():
        if endpoint["request"] is not None:
            OAS30Validator.check_schema(endpoint["request"])
        for schema in endpoint["responses"].values():
            OAS30Validator.check_schema(schema)
    validate_ozon("accrual_day", {"date": "2026-11-30", "last_id": ""})
    with pytest.raises(SchemaError):
        validate_ozon("accrual_day", {"date": "2026-02-31", "last_id": ""})
    with pytest.raises(SchemaError):
        validate_ozon("accrual_day", {"date": "2026-11-30"})
    validate_ozon("accrual_types", None)
    with pytest.raises(ValueError):
        validate_ozon("accrual_types", {})
    with pytest.raises(SchemaError):
        validate_ozon(
            "accrual_types",
            {"accrual_types": [{"id": 10, "description": 5}]},
            response_status=200,
        )


def test_complete_mock_protocol_keeps_money_and_files_without_financial_guesses(window):
    result, mock = collect(window)
    assert OzonFinanceSnapshot.model_validate_json(result.model_dump_json()) == result
    assert result.source_complete and result.status == "partial"
    assert (
        result.net_revenue_before_platform_discount is None
        and result.realized_units is None
    )
    assert (
        len(result.accruals) == 4
        and len(result.documents) == 4
        and len(result.files) == 8
    )
    assert not result.unknown_type_ids
    assert {r.total_amount.currency for r in result.accruals} == {"RUB", "CNY"}
    assert any(r.total_amount.amount < 0 for r in result.accruals)
    first = result.accruals[0]
    assert first.total_amount.amount == Decimal("850.10")
    assert any(
        c.path.endswith("seller_price")
        and c.money.amount == Decimal("1000.10")
        and c.quantity == 2
        for c in first.components
    )
    # Итог, цена продавца, комиссии и вложенные подытоги — отдельные значения, не сумма выручки.
    for file in result.files:
        body = base64.b64decode(file.content_base64, validate=True)
        assert hashlib.sha256(body).hexdigest() == file.sha256
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert "xl/workbook.xml" in archive.namelist()
        assert file.layout_status == "synthetic_transport_only"
    assert {d.period.start.month for d in result.documents} == {11, 12}
    assert len({d.number for d in result.documents}) == 4
    assert {f.variant for f in result.files} == {"realization", "posting"}
    assert "https://" not in result.model_dump_json()
    assert any(p.download_url_redacted for p in result.pages)
    for page in result.pages:
        assert hashlib.sha256(page.response_json.encode()).hexdigest() == page.sha256
        if not page.download_url_redacted:
            assert page.wire_sha256 == page.sha256
    requests = [payload for kind, _, payload in mock.calls if kind == "accrual_day"]
    assert requests[0] == {"date": "2026-11-30", "last_id": ""}
    assert requests[1]["date"] == requests[0]["date"] and requests[1]["last_id"]
    assert all(r["date"] in r["last_id"] for r in requests if r["last_id"])


@pytest.mark.parametrize(
    "scenario,code",
    [
        ("forbidden", "403"),
        ("rate_limited", "429"),
        ("repeat_cursor", "cursor"),
        ("duplicate_accrual", "conflicting"),
        ("missing_money", "invalid_or_conflicting"),
        ("never_ready", "not_ready"),
        ("failed_report", "failed"),
        ("expired_link", "download_http_403"),
    ],
)
def test_source_failures_never_return_successful_truncation(window, scenario, code):
    with pytest.raises(NativeSourceError, match=code):
        collect(window, scenario)


def test_unknown_fee_is_preserved_instead_of_classified_by_name(window):
    result, _ = collect(window, "unknown_type")
    assert result.unknown_type_ids == (999,)
    assert any(c.type_id == 999 for r in result.accruals for c in r.components)
    assert result.net_revenue_before_platform_discount is None


@pytest.mark.parametrize(
    "budget",
    [
        {"max_pages_per_day": 1},
        {"max_rows": 1},
        {"max_reports": 3},
        {"max_polls": 1},
        {"max_total_bytes": 1},
        {"max_requests": 1},
    ],
)
def test_budgets_are_hard_failures(window, budget):
    with pytest.raises(NativeSourceError):
        collect(window, **budget)


def test_missing_money_is_allowed_by_vendor_schema_but_rejected_by_runtime():
    # required не выдумывается в snapshot; безопасный декодер усиливает условия отдельно.
    body = {
        "accruals": [
            {
                "accrual_id": 1,
                "date": "2026-11-30",
                "accrued_category": "NON_ITEM",
                "total_amount": {"currency": "RUB"},
            }
        ],
        "last_id": "",
    }
    validate_ozon("accrual_day", body, response_status=200)
    bad = {
        "accruals": [{"total_amount": {"amount": 1.01, "currency": "RUB"}}],
        "last_id": "",
    }
    with pytest.raises(SchemaError):
        validate_ozon("accrual_day", bad, response_status=200)


def test_snapshot_identity_is_scoped_and_repeatable(window):
    one, _ = collect(window)
    two, _ = collect(window)
    assert one.snapshot_id == two.snapshot_id
    foreign = asyncio.run(
        OzonFinanceCollector(
            "another-client", httpx.MockTransport(OzonFinanceMock(window.start))
        ).collect(window)
    )
    assert foreign.snapshot_id != one.snapshot_id


def test_planner_now_has_valid_financial_bodies_instead_of_blocked_schema(window):
    scope = MarketplaceScope(
        owner_id="owner",
        ozon_client_id="test-client",
        yandex_business_id=123,
        yandex_campaign_ids=(456,),
    )
    plan = build_marketplace_plan(window.start, scope, as_of=date(2026, 12, 17))
    assert plan.ozon_contract_sha256 == ozon_snapshot()["source_sha256"]
    for request in plan.requests:
        if request.marketplace != "ozon":
            continue
        assert request.schema_status == "provided_snapshot"
        validate_ozon(
            request.kind, request.body.model_dump(mode="json") if request.body else None
        )
    lists = [
        r
        for r in plan.requests
        if r.marketplace == "ozon" and r.kind == "realization_list"
    ]
    assert next(r for r in lists if r.window.start == date(2026, 11, 1)).used_by == (
        "current",
        "previous",
    )


def test_no_live_or_reusing_collector_and_posting_drilldown(window):
    with pytest.raises(ValueError):
        OzonFinanceCollector("client", None)
    mock = OzonFinanceMock(window.start)
    collector = OzonFinanceCollector("client", httpx.MockTransport(mock))
    result = asyncio.run(
        collector.collect(window, posting_numbers=("demo-posting-sale",))
    )
    assert any(p.kind == "accrual_postings" for p in result.pages)
    with pytest.raises(ValueError):
        asyncio.run(collector.collect(window))
    empty = OzonFinanceMock(date(2021, 12, 1))
    with pytest.raises(ValueError):
        asyncio.run(
            OzonFinanceCollector("client", httpx.MockTransport(empty)).collect(
                Window(start="2021-12-01", end="2021-12-07")
            )
        )
    assert not empty.calls
