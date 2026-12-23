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
    rask_mode: Literal["disabled", "workbook", "api_mock", "live"] = "disabled"
    rask_manifest_path: Path | None = None
    ozon_mode: Literal["mock", "live", "disabled"] = "mock"
    ozon_client_id: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")
    ozon_api_key: SecretStr = SecretStr("")
    ozon_currency: Literal["RUB"] | None = None
    yandex_mode: Literal["mock", "live", "disabled"] = "mock"
    yandex_business_id: int | None = Field(default=None, ge=1)
    yandex_campaign_id: int | None = Field(default=None, ge=1)
    yandex_api_key: SecretStr = SecretStr("")
    yandex_realization_currency: Literal["RUB"] | None = None
    yandex_download_host: str = Field(
        default="storage.yandexcloud.net",
        pattern=r"^(?:[a-z0-9-]+\.)*(?:storage\.yandexcloud\.net|market\.yandex\.net|market\.yandex\.ru)$",
    )
