"""Технические контракты 1С, точность, полнота, бюджеты и изоляция запусков."""

import asyncio
import json
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from src.integrations.onec.client import OneCClient, OneCError, decode_body
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.models import OneCRequest, OneCResult
from src.integrations.onec.service import OneCService
from src.integrations.onec.store import OneCStore

pytestmark = pytest.mark.anyio
LIST = OneCRequest(kind="metadata_list", meta_type="Справочник")
PROBE = OneCRequest(kind="query", template_id="connection_probe_v1")


async def test_metadata_pages_snapshot_and_filter(service, install_transport):
    requests = install_transport()
    result = await service.load(LIST)
    assert result.status == "complete" and result.rows == 2 and result.pages == 2
    assert not result.profile_verified and not result.connector_version_verified
    assert result.period is None
    assert [json.loads(r.content)["offset"] for r in requests] == [0, 1]
    assert all(
        r.url.path == "/api/get_metadata" and r.method == "POST" for r in requests
    )
    assert all(r.headers["authorization"] == "Bearer mock-only" for r in requests)
    assert (await service.store.get(result.run_id))["result"] == result
    assert len([p async for p in service.store.iter_pages(result.run_id)]) == 2
    before = len(requests)
    await service.store.get(result.run_id)
    assert len(requests) == before
    filtered = await service.load(
        OneCRequest(kind="metadata_list", meta_type="Справочник", name_mask="Магазины")
    )
    assert filtered.rows == 1 and "Магазины" in filtered.preview[0]["ПолноеИмя"]


async def test_decimal_wire_is_exact_and_preview_is_explicit_text(service):
    result = await service.load(
        OneCRequest(kind="query", template_id="numeric_probe_v1")
    )
    assert result.status == "complete"
    pages = [decode_body(p) async for p in service.store.iter_pages(result.run_id)]
    assert pages[0]["data"][0]["Amount"] == Decimal("0.10")
    assert pages[0]["data"][0]["LargeAmount"] == Decimal("123456789012345678.91")
    assert result.preview[0]["LargeAmount"] == "123456789012345678.91"
    assert result.query_version == "numeric_probe_v1"


async def test_detail_is_partial_and_unknown_object_is_unavailable(service):
    result = await service.load(
        OneCRequest(kind="metadata_detail", filter="Справочник.АА_ТестовыеТовары")
    )
    assert result.status == "partial"
    assert "metadata_details_profile_unverified" in result.warnings
    missing = await service.load(
        OneCRequest(kind="metadata_detail", filter="Справочник.Неизвестный")
    )
    assert missing.status == "unavailable" and missing.rows == 0


@pytest.mark.parametrize("kind", ["metadata_list", "query"])
async def test_empty_is_complete_technical_dataset(settings, kind):
    settings.mock_scenario = "empty"
    result = await OneCService(settings).load(
        LIST if kind == "metadata_list" else PROBE
    )
    assert result.status == "complete" and result.rows == 0
    assert not result.profile_verified


@pytest.mark.parametrize(
    "scenario,code",
    [
        ("forbidden", "access"),
        ("source_error", "source"),
        ("timeout", "timeout"),
        ("malformed", "contract"),
    ],
)
async def test_errors_are_safe_and_saved(settings, scenario, code):
    settings.mock_scenario = scenario
    settings.access_token = "SECRET"  # mock не использует даже случайно заданный ключ
    service = OneCService(settings)
    result = await service.load(LIST)
    assert result.status == "unavailable" and result.rows == result.pages == 0
    assert code in result.warnings
    assert (
        "SECRET" not in result.model_dump_json()
        and "private" not in result.model_dump_json()
    )
    assert [p async for p in service.store.iter_pages(result.run_id)] == []
    assert (await service.store.get(result.run_id))["status"] == "unavailable"


async def test_midstream_error_does_not_claim_completeness(settings):
    settings.mock_scenario = "partial"
    result = await OneCService(settings).load(LIST)
    assert result.status == "partial" and result.pages == result.rows == 1


async def test_query_sentinel_detects_truncation(settings):
    settings.mock_scenario = "truncated"
    result = await OneCService(settings).load(PROBE)
    assert result.status == "partial" and result.rows == 1
    assert "query_limit_reached" in result.warnings


@pytest.mark.parametrize(
    "field,value,warning",
    [
        ("max_pages", 1, "pagination"),
        ("max_rows", 1, "rows"),
        ("max_response_bytes", 256, "bytes"),
        ("max_total_bytes", 256, "bytes"),
    ],
)
async def test_budgets_are_finite(settings, field, value, warning):
    setattr(settings, field, value)
    result = await OneCService(settings).load(LIST)
    assert result.status in {"partial", "unavailable"}
    assert warning in result.warnings


@pytest.mark.parametrize(
    "mutation",
    ["duplicate", "count_changed", "bad_next", "zero_progress", "wrong_flag"],
)
async def test_pagination_inconsistency_is_not_success(
    service, install_transport, mutation
):
    def handler(request, fallback):
        response = fallback(request)
        body = response.json()
        offset = json.loads(request.content)["offset"]
        if mutation == "duplicate" and offset:
            body["data"] = [
                {"ПолноеИмя": "Справочник.АА_ТестовыеМагазины", "Синоним": "duplicate"}
            ]
        elif mutation == "count_changed" and offset:
            body.update(count=3, has_more=True, truncated=True)
        elif mutation == "bad_next":
            body["next_offset"] = 0
        elif mutation == "zero_progress":
            body.update(data=[], returned=0, next_offset=0)
        elif mutation == "wrong_flag":
            body["has_more"] = False
        return httpx.Response(200, json=body)

    install_transport(handler)
    result = await service.load(LIST)
    assert result.status != "complete" and "pagination" in result.warnings


@pytest.mark.parametrize("status", [301, 401, 403, 429, 500, 503])
async def test_http_error_is_not_retried_or_redirected(
    service, install_transport, status
):
    requests = install_transport(
        lambda request, fallback: httpx.Response(
            status,
            headers={"location": "https://example.invalid/"},
            content=b"SECRET BODY",
        )
    )
    result = await service.load(PROBE)
    assert len(requests) == 1 and result.status == "unavailable"
    assert "SECRET" not in result.model_dump_json()


async def test_total_timeout_is_bounded_and_no_retry(
    service, install_transport, monkeypatch
):
    from src.integrations.onec import service as module

    calls = []

    async def stalled(self, *args, **kwargs):
        calls.append(1)
        await asyncio.sleep(10)

    monkeypatch.setattr(module.OneCClient, "fetch", stalled)
    service.settings.total_timeout_seconds = 0.01
    result = await service.load(LIST)
    assert result.status == "unavailable" and calls == [1]
    assert "timeout" in result.warnings


async def test_live_requires_explicit_profile_before_network(
    settings, install_transport
):
    settings.mode = "live"
    settings.access_token = "SECRET"
    requests = install_transport()
    result = await OneCService(settings).load(PROBE)
    assert result.status == "unavailable" and "live_profile" in result.warnings
    assert requests == []


async def test_disabled_does_not_create_database(tmp_path):
    settings = OneCSettings(_env_file=None, db_path=tmp_path / "disabled.sqlite3")
    with pytest.raises(OneCError, match="выключена"):
        await OneCService(settings).load(LIST)
    assert not settings.database_path.exists()


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.invalid",
        "https://user:password@example.invalid",
        "http://@localhost",
        "http://localhost/?token=secret",
        "file:///private",
    ],
)
def test_unsafe_base_urls_are_rejected(url):
    with pytest.raises(ValidationError):
        OneCSettings(_env_file=None, base_url=url)


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "query", "template_id": "unknown"},
        {"kind": "query", "template_id": "connection_probe_v1", "query": "EXEC"},
        {"kind": "metadata_list"},
        {"kind": "metadata_detail", "filter": "arbitrary text"},
        {
            "kind": "query",
            "template_id": "connection_probe_v1",
            "filter": "Справочник.Тест",
        },
    ],
)
def test_only_narrow_requests_are_accepted(payload):
    with pytest.raises(ValidationError):
        OneCRequest.model_validate(payload)


@pytest.mark.parametrize(
    "body",
    [
        '{"success":true,"success":false}',
        '{"success":true,"data":NaN}',
        "[1]",
        '{"success":1}',
        "not-json",
    ],
)
def test_ambiguous_json_rejected(body):
    with pytest.raises(OneCError, match="JSON-контракту"):
        decode_body(body)


def test_dates_remain_uninterpreted():
    data = decode_body('{"success":true,"data":{"date":"2026-11-30T23:59:59Z"}}')
    assert data["data"]["date"] == "2026-11-30T23:59:59Z"


def test_utf8_bom_is_consistent_for_wire_and_saved_page():
    raw = b'\xef\xbb\xbf{"success":true,"data":{"value":0.10}}'
    assert decode_body(raw) == decode_body(raw.decode("utf-8"))
    assert decode_body(raw)["data"]["value"] == Decimal("0.10")


@pytest.mark.parametrize(
    "scope",
    [
        ("other", "test-database", "mock"),
        ("test-owner", "other", "mock"),
        ("test-owner", "test-database", "live"),
    ],
)
async def test_snapshots_and_pages_are_scope_isolated(service, scope):
    result = await service.load(PROBE)
    other = OneCStore(service.store.path, *scope)
    assert await other.get(result.run_id) is None
    assert [p async for p in other.iter_pages(result.run_id)] == []
    with pytest.raises(ValueError):
        await other.page(result.run_id, 1, "malicious overwrite")


async def test_idempotent_pages_and_interrupted_state(service):
    first = await service.load(PROBE)
    record = (await service.store.get(first.run_id))["parameters"]
    pending = first.model_copy(update={"run_id": "pending", "dataset_id": "pending"})
    await service.store.start(pending, record)
    await service.store.page("pending", 1, "same")
    await service.store.page("pending", 1, "same")
    with pytest.raises(ValueError):
        await service.store.page("pending", 1, "changed")
    reopened = OneCStore(service.store.path, *service.store.scope)
    assert (await reopened.get("pending"))["status"] == "running"
    assert [p async for p in reopened.iter_pages("pending")] == ["same"]
    with pytest.raises(ValueError):
        await service.store.finish(first)
    second = await service.load(PROBE)
    assert (
        second.run_id != first.run_id
        and second.parameters_hash == first.parameters_hash
    )


async def test_parameters_and_limits_are_reproducible_without_secrets(service):
    result = await service.load(PROBE)
    record = await service.store.get(result.run_id)
    assert record["parameters"]["limits"]["page_size"] == 1
    assert record["parameters"]["request"]["template_id"] == "connection_probe_v1"
    assert "access_token" not in json.dumps(record["parameters"])
    assert OneCResult.model_validate_json(result.model_dump_json()) == result


async def test_live_wire_profile_uses_bearer_and_prefix_without_real_network(settings):
    settings.mode = "live"
    settings.live_profile_confirmed = True
    settings.access_token = "synthetic-token"
    settings.base_url = "http://127.0.0.1:6003/bridge"
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": [{"Probe": 1}],
                "schema": {"columns": [{"name": "Probe", "types": ["Число"]}]},
            },
        )

    client = OneCClient(settings, transport=httpx.MockTransport(respond))
    async with client:
        page = await client.fetch(PROBE)
    assert client.http is None
    assert page.rows == [{"Probe": 1}]
    assert str(requests[0].url) == "http://127.0.0.1:6003/bridge/api/execute_query"
    assert requests[0].headers["authorization"] == "Bearer synthetic-token"
    assert json.loads(requests[0].content)["limit"] == 2
    assert "offset" not in json.loads(requests[0].content)


@pytest.mark.parametrize(
    "body",
    [
        {"success": True, "data": "TOON"},
        {"success": True, "data": [{"Probe": 1}]},
        {
            "success": True,
            "data": [{"Probe": "not-a-number"}],
            "schema": {"columns": [{"name": "Probe", "types": ["Число"]}]},
        },
        {
            "success": True,
            "data": [{"Probe": True}],
            "schema": {"columns": [{"name": "Probe", "types": ["Число"]}]},
        },
        {
            "success": True,
            "data": [{"Probe": 1}],
            "schema": {"columns": [{"name": "Probe", "types": ["Строка"]}]},
        },
        {
            "success": True,
            "data": [{"WrongColumn": 1}],
            "schema": {"columns": [{"name": "Probe", "types": ["Число"]}]},
        },
        {
            "success": True,
            "data": [],
            "schema": {
                "columns": [
                    {"name": "Probe", "types": ["Число"]},
                    {"name": "Probe", "types": ["Число"]},
                ]
            },
        },
    ],
)
async def test_query_schema_mismatch_cannot_be_a_success(
    service, install_transport, body
):
    install_transport(lambda request, fallback: httpx.Response(200, json=body))
    result = await service.load(PROBE)
    assert result.status == "unavailable" and "contract" in result.warnings


async def test_busy_request_is_rejected_and_lock_is_released(service, monkeypatch):
    from src.integrations.onec import service as module

    ready, release = asyncio.Event(), asyncio.Event()
    original = module.OneCClient.fetch

    async def delayed(self, *args, **kwargs):
        ready.set()
        await release.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(module.OneCClient, "fetch", delayed)
    task = asyncio.create_task(service.load(PROBE))
    await ready.wait()
    try:
        with pytest.raises(OneCError, match="Уже выполняется"):
            await service.load(PROBE)
    finally:
        release.set()
        await task
    assert (await service.load(PROBE)).status == "complete"
