"""Фикстуры WB: изолированное хранилище, HTTP mock и управляемое время."""

import json
from types import SimpleNamespace

import httpx
import pytest

from src.integrations.wildberries import client as client_module
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.contracts import ASSETS
from src.integrations.wildberries.mock import WBMock
from src.integrations.wildberries.service import WBService


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    async def blocked(*args, **kwargs):
        raise AssertionError("Тест WB попытался обратиться в рабочую сеть")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


@pytest.fixture
def wb_settings(tmp_path):
    return WBSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        api_token="",
        token_type="base",
        db_path=tmp_path / "wb.sqlite3",
        account_id="test-account",
        mock_scenario="normal",
        page_size=2,
        max_pages=100,
        max_retries=2,
        max_wait_seconds=120,
    )


@pytest.fixture
def wb_service(wb_settings):
    return WBService(wb_settings, "test-owner")


@pytest.fixture
def demo():
    return json.loads((ASSETS / "demo.json").read_text(encoding="utf-8"))


@pytest.fixture
def fake_clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0, sleeps=[])

    async def sleep(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(
        client_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    monkeypatch.setattr(
        client_module,
        "asyncio",
        SimpleNamespace(sleep=sleep, to_thread=client_module.asyncio.to_thread),
    )
    return clock


@pytest.fixture
def install_transport(monkeypatch):
    """Подменить HTTP-ответы, сохранив настоящие запросы, парсеры и пагинацию."""

    def install(handler=None):
        requests = []

        def factory(scenario):
            fallback = WBMock(scenario)

            def respond(request):
                requests.append(request)
                return handler(request, fallback) if handler else fallback(request)

            return respond

        monkeypatch.setattr(client_module, "WBMock", factory)
        return requests

    return install
