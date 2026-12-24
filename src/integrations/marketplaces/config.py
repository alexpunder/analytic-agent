"""Явный выбор режима кабинетов для недельного отчёта."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.config import PROJECT_ROOT


class MarketplaceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    rask_api_key: SecretStr = SecretStr("")
    rask_mode: Literal["disabled", "workbook", "live"] = "disabled"
    rask_manifest_path: Path | None = None
