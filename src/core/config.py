"""Настройки приложения, не зависящие от интерфейса."""

import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

MOSCOW = ZoneInfo("Europe/Moscow")
RESOURCE_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else RESOURCE_ROOT
)


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENT_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    memory_db_path: Path = PROJECT_ROOT / "data" / "agent.sqlite3"
    skills_dir: Path = RESOURCE_ROOT / "skills"
    owner_id: str = Field(default="local", min_length=1, max_length=100)
    history_turns: int = Field(default=4, ge=1, le=50)
    owner_reports_enabled: bool = False
    owner_reports_db_path: Path = PROJECT_ROOT / "data" / "owners.sqlite3"
    owner_timesheet_path: Path = Path("inputs/Табель.xlsx")
    owner_cost_book_path: Path = Path("inputs/Себестоимость.xlsx")
    owner_cost_profile_path: Path = Path("inputs/owner-cost-profile.json")
    owner_labor_reference_path: Path = Path("inputs/owner-labor-reference.json")
    demand_forecast_path: Path | None = None
    production_planning_enabled: bool = False
    production_profile_path: Path | None = None
    production_plan_db_path: Path = PROJECT_ROOT / "data" / "production-plans.sqlite3"

    def resolve_path(self, path: Path) -> Path:
        return path if path.is_absolute() else PROJECT_ROOT / path
