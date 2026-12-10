"""Тонкие WB-инструменты, общие для PydanticAI и FastMCP."""

from datetime import date
from typing import Annotated

from pydantic import Field

from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.models import DatasetKind, WBDataset, WBRequest
from src.integrations.wildberries.service import WBService
from src.tools.registry import ToolRegistry


def register_wb_tools(
    registry: ToolRegistry, settings: WBSettings, owner_id: str
) -> None:
    service = WBService(settings, owner_id)

    async def get_wb_dataset(
        kind: DatasetKind,
        start: date,
        end: date,
        report_id: Annotated[int | None, Field(gt=0)] = None,
    ) -> WBDataset:
        """Загрузить данные WB, сохранить страницы и вернуть ограниченные агрегаты.

        Заказы без отмены не означают выполненные, доставленные или выкупленные:
        инструмент не подтверждает эти статусы.

        Args:
            kind: finance — финансы за период; reports — реестр; report_details —
                детализация по ID; orders — заказы (общий счётчик включает отмены,
                отдельно возвращается число отмен); sales — продажи/возвраты.
            start: Начало периода включительно. Mock: 2026-11-23 — 2026-12-06.
            end: Конец периода включительно, максимум 31 день. Часовой пояс Москва.
            report_id: Обязателен для report_details; берётся из реестра reports.
        """
        return await service.load(
            WBRequest(kind=kind, start=start, end=end, report_id=report_id)
        )

    async def get_wb_saved_run(
        run_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")],
    ) -> dict | None:
        """Прочитать сохранённый результат WB без обновления и обращения к модели/API."""
        return await service.store.get(run_id)

    registry.register(get_wb_dataset, sequential=True)
    registry.register(get_wb_saved_run)
