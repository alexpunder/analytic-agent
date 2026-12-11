"""Изоляция 1С: только mock HTTP, временная SQLite и один asyncio backend."""

import httpx
import pytest

from src.integrations.onec import service as service_module
from src.integrations.onec.client import OneCClient
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.mock import OneCMock
from src.integrations.onec.service import OneCService


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    async def blocked(*args, **kwargs):
        raise AssertionError("Тест 1С попытался обратиться в рабочую сеть")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


@pytest.fixture
def settings(tmp_path):
    return OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        database_id="test-database",
        db_path=tmp_path / "onec.sqlite3",
        page_size=1,
    )


@pytest.fixture
def service(settings):
    return OneCService(settings, "test-owner")


@pytest.fixture
def install_transport(monkeypatch):
    """Подменить только транспорт; парсеры, HTTP, бюджеты и запись настоящие."""

    def install(handler=None):
        requests = []
        fallback = OneCMock()

        def respond(request):
            requests.append(request)
            return handler(request, fallback) if handler else fallback(request)

        monkeypatch.setattr(
            service_module,
            "OneCClient",
            lambda settings: OneCClient(
                settings, transport=httpx.MockTransport(respond)
            ),
        )
        return requests

    return install
