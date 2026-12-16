"""Закрытый каталог задач и типы параметров; UI и исполнитель добавляются отдельно."""

from typing import Annotated, Literal

from pydantic import Field, StrictInt, TypeAdapter, model_validator

from src.reports.owners.base import ID, Contract, Date, Text
from src.reports.owners.constants import SCENARIO_VERSION, ScenarioId
from src.reports.owners.models import OwnerReportRequest


class ScenarioDefinition(Contract):
    id: ScenarioId
    version: Literal[SCENARIO_VERSION] = SCENARIO_VERSION
    title: Text
    description: Text
    request_kind: Literal["owner_report", "wb_summary", "retail_comparison"]
    required_tools: tuple[ID, ...] = ()

    @model_validator(mode="after")
    def request_matches(self):
        expected = {
            ScenarioId.OWNERS_WEEKLY: "owner_report",
            ScenarioId.WB_WEEKLY: "wb_summary",
            ScenarioId.RETAIL_STORES: "retail_comparison",
        }
        if self.request_kind != expected[self.id]:
            raise ValueError("Сценарий связан с другим типом запроса")
        return self


class WeeklyParameters(Contract):
    week_start: Date = Field(description="Понедельник завершённой недели YYYY-MM-DD")
    include_yoy: Annotated[bool, Field(strict=True)] = True

    @model_validator(mode="after")
    def monday(self):
        if self.week_start.weekday() != 0:
            raise ValueError("week_start должен быть понедельником")
        return self


class RetailParameters(WeeklyParameters):
    limit: StrictInt = Field(default=10, ge=1, le=10)


class InvocationBase(Contract):
    catalog_version: Literal[SCENARIO_VERSION] = SCENARIO_VERSION
    origin: Literal["chat", "task_card", "cli"]


class OwnerReportInvocation(InvocationBase):
    scenario_id: Literal["owners_weekly"] = "owners_weekly"
    parameters: OwnerReportRequest


class WBInvocation(InvocationBase):
    scenario_id: Literal["wb_weekly"] = "wb_weekly"
    parameters: WeeklyParameters


class RetailInvocation(InvocationBase):
    scenario_id: Literal["retail_stores"] = "retail_stores"
    parameters: RetailParameters


ScenarioInvocation = Annotated[
    OwnerReportInvocation | WBInvocation | RetailInvocation,
    Field(discriminator="scenario_id"),
]
INVOCATION_ADAPTER = TypeAdapter(ScenarioInvocation)

SCENARIOS = (
    ScenarioDefinition(
        id=ScenarioId.OWNERS_WEEKLY,
        title="Еженедельный отчёт руководителю",
        description="Семь разделов: сводка, каналы, магазины, производство и источники",
        request_kind="owner_report",
        required_tools=("create_owner_report",),
    ),
    ScenarioDefinition(
        id=ScenarioId.WB_WEEKLY,
        title="Сводка Wildberries за неделю",
        description="Показатели WB с доступными недельными и годовыми сравнениями",
        request_kind="wb_summary",
        required_tools=("get_wb_summary",),
    ),
    ScenarioDefinition(
        id=ScenarioId.RETAIL_STORES,
        title="Сравнение магазинов",
        description="Выручка, чеки и средний чек по магазинам за выбранную неделю",
        request_kind="retail_comparison",
        required_tools=("get_onec_retail_summary", "get_onec_retail_details"),
    ),
)


def available_scenarios(
    registered_tools: frozenset[str],
) -> tuple[ScenarioDefinition, ...]:
    """Отобрать задачи с зарегистрированными entrypoints, не выполняя их.

    Args:
        registered_tools: Имена фактически доступных tools текущего runtime.

    Returns:
        Разрешённые описания из фиксированного каталога. Наличие токена/полнота
        источников здесь не проверяются; каталог не предоставляет новых прав.
        Пока create_owner_report не реализован, его карточка должна быть отключена.
    """
    return tuple(s for s in SCENARIOS if set(s.required_tools) <= registered_tools)
