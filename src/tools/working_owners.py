"""Рабочий выпуск и чтение агрегатов отчёта для агента AI Studio."""

import calendar
import sqlite3
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from src.agent.runtime import AgentRuntime
from src.reports.owners.base import ID, Date
from src.reports.owners.constants import TIMEZONE, SectionId
from src.reports.owners.discussion import TextFilter, snapshot_facts
from src.reports.owners.entrypoint import weekly_request
from src.reports.owners.hybrid import hybrid_archive, working_report_service
from src.reports.owners.models import MonthlyOwnerReportRequest
from src.reports.owners.store import OwnerReportBusy
from src.reports.owners.summary import OwnerReportView, report_view
from src.tools.owners import OWNER_TOOLS
from src.tools.registry import ToolRegistry


def working_chat_tools(runtime: AgentRuntime) -> ToolRegistry:
    """Подключить рабочие снимки, оставив произвольные записи памяти локальными."""
    registry = ToolRegistry()
    for tool in runtime.tools.definitions:
        if tool.name in OWNER_TOOLS | {"search_memory", "get_capabilities"}:
            continue
        registry.register(
            tool.function,
            sequential=tool.sequential,
            creates_local_snapshot=tool.creates_local_snapshot,
            idempotent=tool.idempotent,
            open_world=tool.open_world,
        )

    def get_capabilities() -> dict[str, list[str]]:
        """Показать инструменты и навыки текущего диалога."""
        return {
            "tools": registry.names,
            "skills": [item.name for item in runtime.skills.list()],
        }

    registry.register(get_capabilities)
    register_working_owner_tools(registry, runtime)
    return registry


def register_working_owner_tools(registry: ToolRegistry, runtime: AgentRuntime) -> None:
    """Использовать архив текущего владельца и тот же сборщик, что и на экране."""
    app = runtime.settings
    archive = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)

    async def create_owner_report(
        week_start: Date | None = None,
        period: Literal["last_closed"] | None = None,
        month_start: Date | None = None,
        calendar_kind: Literal["month", "half_year", "year"] = "month",
        through: Date | None = None,
        include_yoy: bool = False,
    ) -> OwnerReportView:
        """Собрать рабочий отчёт ЛПР из подключённых источников 1С и маркетплейсов.

        Вызови только по запросу создания отчёта. Уточни период, если его нет.
        В готовом отчёте факты выбираются по ID через JSON {"fact_ids":[...]}.

        Args:
            week_start: Понедельник конкретной закрытой недели.
            period: last_closed для последней закрытой недели по Москве.
            month_start: Начало календарного периода. Для полугодия 1 января или 1 июля, для года 1 января.
            calendar_kind: month, half_year или year. Для недели оставь month.
            through: Последний включаемый день календарного отчёта. По умолчанию
                последний доступный день периода.
            include_yoy: Включить сравнение с прошлым годом по явному запросу.

        Returns:
            ID, статус запуска и ограниченное резюме из готовых показателей.
        """
        if sum(
            value is not None for value in (week_start, period, month_start)
        ) != 1 or (
            (through is not None or calendar_kind != "month") and month_start is None
        ):
            return OwnerReportView(
                notice="Укажите одну неделю или начало календарного периода."
            )
        try:
            service = working_report_service(
                app, archive, database=runtime.memory.database
            )
            if not (
                service.onec.enabled
                or service.marketplace.rask_mode != "disabled"
                or service.wb.enabled
            ):
                return OwnerReportView(
                    notice="Настройте источники рабочего отчёта в .env."
                )
            if month_start is not None:
                today = datetime.now(ZoneInfo(TIMEZONE)).date()
                stop = (
                    month_start.month
                    + {"month": 0, "half_year": 5, "year": 11}[calendar_kind]
                )
                month_end = month_start.replace(
                    month=stop, day=calendar.monthrange(month_start.year, stop)[1]
                )
                cutoff = through or min(
                    month_end,
                    today - timedelta(days=1),
                    service.onec.report_through or month_end,
                )
                request = MonthlyOwnerReportRequest(
                    kind=calendar_kind,
                    month_start=month_start,
                    through=cutoff,
                    include_yoy=include_yoy and calendar_kind != "year",
                )
            else:
                request = weekly_request(
                    week_start=week_start, period=period, include_yoy=include_yoy
                )
            run = await service.create(request)
        except OwnerReportBusy:
            return OwnerReportView(
                notice="Сейчас собирается другой отчёт. Повторите запрос после завершения."
            )
        except (ValueError, sqlite3.Error, OSError):
            return OwnerReportView(
                notice="Проверьте даты отчёта и настройки источников в .env."
            )
        if run.status == "ready" and (report := await archive.get(run.id)):
            return snapshot_facts(report, SectionId.SUMMARY, "", "")
        return report_view(run, None)

    async def get_owner_report(
        report_id: ID | None = None,
        section: SectionId | None = None,
        metric: TextFilter | None = None,
        dimension: TextFilter | None = None,
    ) -> OwnerReportView:
        """Прочитать готовый снимок владельца без запросов к источникам.

        Args:
            report_id: ID отчёта. Для запроса о последнем отчёте оставь пустым.
            section: Раздел, например summary для компании или retail для розницы.
            metric: Определение показателя или часть русской подписи.
            dimension: Название конкретного канала, участка или товара.

        Returns:
            ID, состояние и проверенные факты выбранного снимка.
        """
        if report_id is None:
            latest = await archive.recent_ready()
            if not latest:
                return OwnerReportView(
                    notice="В локальном архиве ещё нет готового рабочего отчёта."
                )
            report_id = latest[0].id
        run = await archive.status(report_id)
        if run is None:
            return OwnerReportView(notice="Отчёт с этим ID недоступен.")
        if run.status == "ready" and (report := await archive.get(report_id)):
            return snapshot_facts(
                report,
                section
                or (SectionId.SUMMARY if not metric and not dimension else None),
                (metric or "").strip().casefold(),
                (dimension or "").strip().casefold(),
            )
        return report_view(run, None)

    registry.register(create_owner_report, sequential=True, creates_local_snapshot=True)
    registry.register(get_owner_report)
    from src.tools.products import register_products

    register_products(registry, archive)
