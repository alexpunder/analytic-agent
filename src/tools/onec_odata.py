"""Инструмент технического пилота доступа к реальным чекам через OData."""

from datetime import date

from src.integrations.onec.odata import (
    ODataIssue,
    ODataReceiptProbe,
    ODataSettings,
    ReceiptRead,
    read_odata_receipt_probe,
)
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
