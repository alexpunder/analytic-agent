"""Настройки WB; создание настроек не открывает сетевых соединений."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.config import PROJECT_ROOT


class WBSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WB_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    enabled: bool = False
    mode: Literal["mock", "live"] = "mock"
    api_token: SecretStr = SecretStr("")
    account_id: str = Field(default="default", min_length=1, max_length=100)
    token_type: Literal["base", "personal", "service", "base_with_secret"] = "base"
    db_path: Path = PROJECT_ROOT / "data" / "wb.sqlite3"
    timeout_seconds: float = Field(default=60, gt=0, le=300)
    max_retries: int = Field(default=3, ge=0, le=5)
    max_pages: int = Field(default=100, ge=1, le=10000)
    page_size: int = Field(default=10000, ge=1, le=100000)
    max_wait_seconds: float = Field(default=120, ge=0, le=3600)
    mock_scenario: Literal[
        "normal", "empty", "rate_limit_once", "forbidden", "partial"
    ] = "normal"

    @property
    def database_path(self) -> Path:
        return (
            self.db_path if self.db_path.is_absolute() else PROJECT_ROOT / self.db_path
        )
