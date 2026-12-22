"""Инструмент технического пилота доступа к реальным чекам через OData."""

from datetime import date

from src.integrations.onec.odata import (
    ODataIssue,
    ODataReceiptProbe,
    ODataSettings,
    ReceiptRead,
    read_odata_receipt_probe,
)
from src.reports.onec_odata import ODataWeekReports, ODataWeekResult
from src.tools.registry import ToolRegistry


def register_onec_odata_tool(registry: ToolRegistry, settings: ODataSettings) -> None:
    """Опубликовать только ограниченную диагностическую операцию чтения."""

    async def get_onec_odata_receipt_probe(
        day: date | None = None,
    ) -> ODataReceiptProbe:
        """Проверить реальное чтение чеков продажи и возврата 1С через временный OData.

        Используйте для проверки подключения к 1С и проведённых чеков за
        разрешённую дату. Читаются только заголовки без пометки удаления.
        Количество относится к видимым учётной записи документам. Суммы
        заголовков не являются выручкой ЛПР. При неполноте, недоступности
        или неизвестной валюте не придумывайте итоги.

        Args:
            day: Утверждённая закрытая календарная дата YYYY-MM-DD. None
                использует дату, заданную оператором. Другие даты не запрашиваются.

        Returns:
            Режим live, дату, полноту, число чеков и возвратов, суммы заголовков
            в RUB при проверенной валюте, либо причину недоступности. Не более
            500 документов каждого вида за дату. Не сохраняет сырые ответы.
        """
        selected = day if day is not None else settings.pilot_day
        if selected is None:
            raise ValueError("Оператор не указал разрешённую дату пилота OData")
        try:
            return await read_odata_receipt_probe(settings, selected)
        except ODataIssue as exc:
            unavailable = ReceiptRead(status="unavailable")
            return ODataReceiptProbe(
                day=selected,
                status="unavailable",
                sales=unavailable,
                returns=unavailable,
                issue=exc.code,
            )

    registry.register(get_onec_odata_receipt_probe, sequential=True)


def register_onec_odata_week_tool(
    registry: ToolRegistry, settings: ODataSettings, reports: ODataWeekReports
) -> None:
    """Опубликовать сбор пилотного отчёта только на разрешённую неделю."""

    async def get_onec_odata_week_pilot(week_start: date) -> ODataWeekResult:
        """Собрать пилотную сводку реальной розницы через OData за закрытую неделю.

        Используйте для недельной выручки розницы и числа чеков рабочей УНФ.
        Читает строки и справочники через HTTPS GET. При успешном чтении
        сохраняет агрегаты в локальном отчёте. Бизнес-приёмка ожидается.

        Args:
            week_start: Понедельник YYYY-MM-DD. Читается ровно неделя,
                разрешённая оператором, от полуночи понедельника до начала
                следующего понедельника по календарю 1С.

        Returns:
            ID и время сохранения, признаки режима live, готовые суммы в RUB
            и количества при сверенном источнике. Если показатели неполны,
            поле candidate равно null. Ошибка сбора или сохранения даёт
            безопасный код причины и не создаёт отчёт.
        """
        return await reports.collect(settings, week_start)

    registry.register(
        get_onec_odata_week_pilot,
        sequential=True,
        creates_local_snapshot=True,
        idempotent=False,
        open_world=True,
    )
