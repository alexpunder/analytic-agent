"""Настройки 1С без соединений; mock и live никогда не выбираются по наличию ключа."""

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.config import PROJECT_ROOT


class OneCSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ONEC_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        validate_assignment=True,
    )
    enabled: bool = False
    mode: Literal["mock", "live"] = "mock"
    base_url: str = "http://127.0.0.1:6003"
    access_token: SecretStr = SecretStr("")
    database_id: str = Field(default="synthetic", min_length=1, max_length=100)
    db_path: Path = PROJECT_ROOT / "data" / "onec.sqlite3"
    live_profile_confirmed: bool = False
    page_size: int = Field(default=100, ge=1, le=999)
    max_pages: int = Field(default=10, ge=1, le=100)
    max_rows: int = Field(default=2000, ge=1, le=10000)
    max_response_bytes: int = Field(default=1_000_000, ge=256, le=5_000_000)
    max_total_bytes: int = Field(default=4_000_000, ge=256, le=20_000_000)
    timeout_seconds: float = Field(default=15, gt=0, le=120)
    total_timeout_seconds: float = Field(default=60, gt=0, le=300)
    mock_scenario: Literal[
        "normal",
        "empty",
        "forbidden",
        "source_error",
        "truncated",
        "partial",
        "timeout",
        "malformed",
    ] = "normal"

    @field_validator("base_url")
    @classmethod
    def safe_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Нужен HTTP(S) URL без учётных данных, query и fragment")
        if parts.scheme != "https" and parts.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise ValueError(
                "Вне localhost требуется HTTPS либо локальный защищённый туннель"
            )
        _ = parts.port
        return value.rstrip("/")

    @property
    def database_path(self) -> Path:
        return (
            self.db_path if self.db_path.is_absolute() else PROJECT_ROOT / self.db_path
        )
