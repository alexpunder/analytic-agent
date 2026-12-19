"""Ограниченные инструменты запуска и чтения сохранённого mock-отчёта."""

from src.reports.owners.base import ID, Date
from src.reports.owners.entrypoint import (
    PeriodChoice,
    invoke_owner_report,
    weekly_request,
)
from src.reports.owners.scenarios import OwnerReportInvocation
from src.reports.owners.service import OwnerReportService
from src.reports.owners.store import OwnerReportBusy
from src.reports.owners.summary import OwnerReportView, report_view
from src.tools.registry import ToolRegistry

OWNER_TOOLS = frozenset({"create_owner_report", "get_owner_report"})


def register_owner_tools(
    registry: ToolRegistry, service: OwnerReportService, *, allow_create: bool
) -> None:
    """Зарегистрировать операции отчёта с привязкой к runtime scope."""

    async def create_owner_report(
        week_start: Date | None = None,
        period: PeriodChoice | None = None,
        include_yoy: bool = True,
    ) -> OwnerReportView:
        """Собрать недельный отчёт руководителя на демонстрационных данных.

        Вызови только по запросу создания отчёта. Если период отсутствует, уточни
        его у пользователя. Рабочие данные и внешние правки недоступны.
        Для резюме передай только JSON {"fact_ids": [...]} с максимум тремя ID
        из возвращённых facts. Подписи и числа приложение выводит из снимка.

        Args:
            week_start: Понедельник завершённой недели YYYY-MM-DD. Поддержана
                демонстрационная неделя 2026-11-30. Взаимоисключаем с period.
            period: demo для демонстрационной недели по запросу пользователя
                или last_closed для предыдущей завершённой ISO-недели по Москве.
                Нужен period либо week_start. Включены понедельник и воскресенье.
            include_yoy: Включить ту же ISO-неделю предыдущего года, по умолчанию да.

        Returns:
            ID, статус запуска и ограниченный список фактов для ready. Running
            можно проверить через get_owner_report. Повтор возвращает ту же
            версию для прежних параметров. На другой неделе возвращается причина.
        """
        try:
            request = weekly_request(
                week_start=week_start, period=period, include_yoy=include_yoy
            )
            run = await invoke_owner_report(
                service,
                OwnerReportInvocation(origin="tool", parameters=request),
                wait_seconds=8,
            )
        except OwnerReportBusy:
            return OwnerReportView(
                notice="Уже выполняется сборка другого отчёта. Повторите запрос после её завершения."
            )
        except ValueError:
            return OwnerReportView(
                notice="Укажите один период. Демонстрационный отчёт доступен за неделю с 30.11.2026."
            )
        return report_view(
            run, await service.get(run.id) if run.status == "ready" else None
        )

    async def get_owner_report(report_id: ID) -> OwnerReportView:
        """Проверить состояние уже запрошенного отчёта и прочитать его готовые факты.

        Args:
            report_id: Идентификатор из create_owner_report или сохранённого снимка.

        Returns:
            Состояние и факты для ready, без расчёта или обновления источников.
            Чужой или отсутствующий ID даёт одинаковое сообщение о недоступности.
            Для резюме передай только JSON {"fact_ids": [...]} с максимум тремя ID.
        """
        run = await service.status(report_id)
        if run is None:
            return OwnerReportView(notice="Отчёт с этим ID недоступен.")
        return report_view(
            run, await service.get(run.id) if run.status == "ready" else None
        )

    if allow_create:
        registry.register(
            create_owner_report, sequential=True, creates_local_snapshot=True
        )
    registry.register(get_owner_report)
