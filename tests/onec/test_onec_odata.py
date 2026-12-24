"""Автономные проверки защиты чтения OData 1С."""

from datetime import date
from decimal import Decimal
from functools import partial
from urllib.parse import quote

import httpx
import pytest

from src.integrations.onec.odata import (
    DATA_FIELDS,
    MAX_DOCUMENTS,
    RECEIPTS,
    ODataIssue,
    ODataSettings,
    open_odata_client,
    require_read_only,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def settings():
    return ODataSettings(
        _env_file=None,
        enabled=True,
        web_url="https://onec.example.test/base/ru_RU/index.html",
        username="read-only",
        password="demo-secret",
    )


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

    base = settings.endpoint()
    async with open_odata_client(
        settings, base, httpx.MockTransport(endpoint)
    ) as client:
        response = await client.get(
            f"{base}/{RECEIPTS[0]}", params={"$select": ",".join(DATA_FIELDS)}
        )
    assert response.status_code == 307
    assert len(paths) == 1
