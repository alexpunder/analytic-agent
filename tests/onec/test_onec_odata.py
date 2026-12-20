"""Автономные проверки временного live-инструмента 1С."""

import json
from datetime import date
from decimal import Decimal
from functools import partial
from urllib.parse import quote

import httpx
import pytest
from fastmcp import Client
from pydantic_ai.messages import ModelRequest, ToolReturnPart

from src.agent.runtime import create_runtime
from src.analytics.onec_grounding import build_onec_answer
from src.integrations.onec.odata import (
    DATA_FIELDS,
    MAX_DOCUMENTS,
    ODATA_TOOL,
    RECEIPTS,
    ODataIssue,
    ODataSettings,
    read_odata_receipt_probe,
    require_read_only,
)
from src.llm import ChatSettings, stream_reply
from src.mcp.server import create_server

DAY = date(2025, 12, 18)
CURRENCY = "00000000-0000-0000-0000-000000000001"

pytestmark = pytest.mark.anyio


@pytest.fixture
def settings():
    return ODataSettings(
        _env_file=None,
        enabled=True,
        pilot_day=DAY,
        web_url="https://onec.example.test/base/ru_RU/index.html",
        username="read-only",
        password="demo-secret",
    )


def receipt(number=1, **values):
    return {
        "Ref_Key": f"00000000-0000-0000-0000-{number:012}",
        "Date": "2025-12-18T14:00:00",
        "Posted": True,
        "DeletionMark": False,
        "СуммаДокумента": "102.97",
        "ВалютаДокумента_Key": CURRENCY,
    } | values


async def test_exact_projected_read_and_rub_resolution(settings):
    requests = []

    def endpoint(request):
        requests.append(request)
        assert request.method == "GET" and request.url.host == "onec.example.test"
        assert request.url.path.startswith("/base/odata/standard.odata/")
        assert request.headers["authorization"].startswith("Basic ")
        if "Catalog_" in request.url.path:
            assert request.url.params["$select"] == "Code"
            return httpx.Response(200, json={"Code": "643"})
        assert b"%20" in request.url.query and b"+" not in request.url.query
        assert "2025-12-18T00:00:00" in request.url.params["$filter"]
        assert "2025-12-19T00:00:00" in request.url.params["$filter"]
        assert request.url.params["$top"] == str(MAX_DOCUMENTS + 1)
        assert "Телефон" not in request.url.params["$select"]
        rows = (
            [receipt(2, СуммаДокумента="9.01")]
            if request.url.path.endswith(RECEIPTS[1])
            else [receipt(), receipt(2, СуммаДокумента="1.03")]
        )
        return httpx.Response(200, json={"value": rows})

    result = await read_odata_receipt_probe(
        settings, DAY, transport=httpx.MockTransport(endpoint)
    )
    assert len(requests) == 3
    assert result.status == "complete" and result.currency == "RUB"
    assert result.sales.documents == 2 and result.returns.documents == 1
    assert result.sales.document_amount_sum == Decimal("104")
    assert result.returns.document_amount_sum == Decimal("9.01")
    assert "Ref_Key" not in result.model_dump_json()


async def test_read_only_request_guard_blocks_before_the_transport(settings):
    seen = []

    def endpoint(request):
        seen.append(request.method)
        return httpx.Response(200)

    base = settings.endpoint()
    collection = f"{base}/{quote(RECEIPTS[0])}"
    projection = {"$select": ",".join(DATA_FIELDS)}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(endpoint),
        event_hooks={"request": [partial(require_read_only, base=httpx.URL(base))]},
    ) as client:
        for method in ("POST", "PUT", "PATCH", "DELETE", "MERGE"):
            with pytest.raises(ODataIssue, match="read_only"):
                await client.request(method, collection, params=projection)
        for url, options in [
            (collection, {"headers": {"X-HTTP-Method-Override": "DELETE"}}),
            (collection, {"headers": {"X-HTTP-Method": "PATCH"}}),
            (collection, {"content": b'{"value":1}'}),
            (collection, {"params": projection | {"_method": "DELETE"}}),
            (collection, {"params": {"$select": "Number"}}),
            (f"{base}/$batch", {}),
            (f"{collection}/Post()", {}),
            (collection.replace("onec.example.test", "other.invalid"), {}),
        ]:
            request_options = {"params": projection} | options
            with pytest.raises(ODataIssue, match="read_only"):
                await client.request("GET", url, **request_options)
        assert not seen
        assert (await client.get(collection, params=projection)).status_code == 200
    assert seen == ["GET"]


async def test_redirect_is_not_followed_even_on_the_same_publication(settings):
    paths = []

    def endpoint(request):
        paths.append(request.url.path)
        return httpx.Response(
            307, headers={"Location": f"{settings.endpoint()}/$batch"}
        )

    result = await read_odata_receipt_probe(
        settings, DAY, transport=httpx.MockTransport(endpoint)
    )
    assert [path.rsplit("/", 1)[-1] for path in paths] == list(RECEIPTS)
    assert result.status == "unavailable"
    assert result.sales.http_status == result.returns.http_status == 307


@pytest.mark.parametrize(
    ("response", "status", "reason"),
    [
        (
            {"value": [], "odata.nextLink": "https://other.invalid/private"},
            "partial",
            "document_limit",
        ),
        ({"value": [receipt(), receipt()]}, "unavailable", "invalid_rows"),
        (
            {"value": [receipt(Date="2025-12-19T00:00:00")]},
            "unavailable",
            "invalid_rows",
        ),
        ({"value": [receipt(Телефон="redacted")]}, "unavailable", "invalid_rows"),
    ],
)
async def test_incomplete_or_unexpected_results_are_not_totals(
    settings, response, status, reason
):
    paths = []

    def endpoint(request):
        paths.append(request.url.host)
        return httpx.Response(200, json=response)

    result = await read_odata_receipt_probe(
        settings, DAY, transport=httpx.MockTransport(endpoint)
    )
    assert paths == ["onec.example.test", "onec.example.test"]
    assert result.sales.status == status and result.sales.issue == reason
    assert result.sales.documents is None and result.sales.document_amount_sum is None


async def test_401_stops_second_read_and_date_is_gated(settings):
    hits = []

    def endpoint(request):
        hits.append(request.url)
        return httpx.Response(401)

    transport = httpx.MockTransport(endpoint)
    with pytest.raises(ODataIssue, match="day_not_enabled"):
        await read_odata_receipt_probe(
            settings, date(2025, 12, 17), transport=transport
        )
    assert not hits
    result = await read_odata_receipt_probe(settings, DAY, transport=transport)
    assert result.status == "unavailable" and result.sales.http_status == 401
    assert len(hits) == 1


async def test_mcp_scope_and_grounding(settings, monkeypatch):
    async def probe(pilot, day):
        assert pilot.pilot_day == day == DAY
        return await read_odata_receipt_probe(
            pilot,
            day,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"value": []})
            ),
        )

    monkeypatch.setattr("src.tools.onec_odata.read_odata_receipt_probe", probe)
    runtime = create_runtime(odata=settings)
    assert ODATA_TOOL not in create_runtime().tools.names
    published = {entry.name: entry for entry in runtime.tools.agent_tools()}
    async with Client(create_server(runtime)) as client:
        tools = {entry.name: entry for entry in await client.list_tools()}
        assert tools[ODATA_TOOL].annotations.read_only_hint
        assert (
            tools[ODATA_TOOL].input_schema
            == published[ODATA_TOOL].function_schema.json_schema
        )
        response = await client.call_tool(ODATA_TOOL, {"day": DAY.isoformat()})
    assert response.structured_content["mode"] == "live"
    assert response.structured_content["sales"]["documents"] == 0
    messages = [
        ModelRequest(
            parts=[ToolReturnPart(ODATA_TOOL, json.dumps(response.structured_content))]
        )
    ]
    answer = build_onec_answer(messages)
    assert answer.fact_count == 2
    assert "Рабочая база" in answer.text and "документов **0**" in answer.text
    with pytest.raises(ValueError, match="локальной моделью"):
        _ = [
            part
            async for part in stream_reply(
                "Продолжи",
                messages,
                ChatSettings(_env_file=None, base_url="https://llm.example.test/v1"),
            )
        ]
