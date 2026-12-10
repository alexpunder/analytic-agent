"""Изоляция тестов от настроек кабинета и рабочих баз пользователя."""

from pathlib import Path

import pytest
from pydantic_ai import models


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_MEMORY_DB_PATH", str(tmp_path / "memory.sqlite3"))
    monkeypatch.setenv("AGENT_OWNER_ID", "test-owner")
    monkeypatch.setenv("WB_ENABLED", "false")
    monkeypatch.setenv("WB_MODE", "mock")
    monkeypatch.setenv("WB_API_TOKEN", "")
    monkeypatch.setenv("WB_DB_PATH", str(tmp_path / "wb.sqlite3"))
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)
