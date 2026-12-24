"""Изоляция тестов от настроек кабинета и рабочих баз пользователя."""

from pathlib import Path

import pytest
from pydantic_ai import models


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_MEMORY_DB_PATH", str(tmp_path / "memory.sqlite3"))
    monkeypatch.setenv("AGENT_OWNER_ID", "test-owner")
    monkeypatch.setenv("AGENT_OWNER_REPORTS_DB_PATH", str(tmp_path / "owners.sqlite3"))
    monkeypatch.setenv("ONEC_ODATA_ENABLED", "false")
    monkeypatch.setenv("ONEC_ODATA_ARCHIVE_2025", "false")
    monkeypatch.setenv("ONEC_ODATA_REPORT_FROM", "")
    monkeypatch.setenv("ONEC_ODATA_REPORT_THROUGH", "")
    monkeypatch.setenv("RASK_MODE", "disabled")
    monkeypatch.setenv("RASK_API_KEY", "")
    monkeypatch.setenv("YANDEX_AISTUDIO_API_KEY", "")
    monkeypatch.setenv("YANDEX_AISTUDIO_FOLDER_ID", "")
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)
