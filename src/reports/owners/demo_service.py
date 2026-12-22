"""Подключение локального синтетического профиля отчётов для CLI."""

from pathlib import Path
from typing import Literal

from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners.service import OwnerReportService


def demo_report_service(
    path: Path,
    *,
    owner: str = "local",
    wb_account: str = "owners-demo-wb",
    onec_database: str = "owners-demo-onec",
    marketplace_profile: Literal[
        "normalized_stub", "native_analytics_mock"
    ] = "normalized_stub",
) -> OwnerReportService:
    """Открыть локальную базу отчётов с mock-адаптерами без загрузки .env."""
    wb = WBSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        api_token="",
        account_id=wb_account,
        db_path=path,
        mock_scenario="normal",
    )
    onec = OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        access_token="",
        database_id=onec_database,
        db_path=path,
        mock_scenario="normal",
        base_url="http://127.0.0.1:6003",
    )
    return OwnerReportService(
        path,
        wb=WBWeeklySummaryService(WBService(wb, owner)),
        retail=RetailService(onec, owner),
        channels=ChannelService(onec, owner),
        marketplace_profile=marketplace_profile,
    )
