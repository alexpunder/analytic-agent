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
    """Зарегистрировать два инструмента чтения WB с общим сервисом и владельцем.

    Args:
        registry: Явный реестр разрешённых инструментов агента и MCP.
        settings: Настройки источника, кабинета, режима и локальной базы WB.
        owner_id: Владелец запусков; чтение результатов ограничено им и кабинетом.

    Returns:
        None. Добавляет инструменты в реестр, не открывая сеть или базу данных.
    """
    service = WBService(settings, owner_id)

    async def get_wb_dataset(
        kind: DatasetKind,
        start: date,
        end: date,
        report_id: Annotated[int | None, Field(gt=0)] = None,
    ) -> WBDataset:
        """Загрузить данные WB, сохранить страницы и вернуть ограниченные агрегаты.

        Вызывайте для новых данных за период; готовый запуск читайте через
        get_wb_saved_run. Каждый вызов создаёт новый снимок без кеша. Сеть
        используется только в live; mock возвращает синтетический набор.
        Заказы без отмены не означают выполненные, доставленные или выкупленные:
        инструмент не подтверждает эти статусы. Денежные суммы — исходные поля
        по операциям без унификации знаков, не выручка до СПП и не прибыль.

        Результат WBDataset содержит run_id/dataset_id сохранённого снимка,
        mode, period, timezone, retrieved_at (начало загрузки), версию методики,
        status, rows/pages, aggregates и warnings. Complete — завершение выбранной
        загрузки, включая пустую, partial — неполнота, unavailable — ошибка до
        страниц. Проверяйте mode/status/warnings: пустой mock не означает отсутствие
        реальных продаж. Rows — все загруженные строки; selected_rows — уникальные
        внутри периода. В orders считаются единицы товара, не корзины; суммы —
        десятичные строки в единицах поля источника. Лимиты: 100000 строк,
        50 групп, 20 отчётов в report_index; усечение реестра помечено отдельно.
        Ошибки источника отражаются в результате; при занятости загрузки повторите
        позже. В live статистика ограничена доступной историей до 90 дней,
        ожидание лимита API ограничено настройкой max_wait_seconds.

        Args:
            kind: finance — финансы за период; reports — реестр; report_details —
                детализация по ID; orders — заказы (общий счётчик включает отмены,
                отдельно возвращается число отмен); sales — продажи/возвраты.
            start: Начало периода включительно, YYYY-MM-DD, Europe/Moscow.
                Финансы отбираются по rrDate, заказы/продажи — по date, загрузка
                статистики идёт по lastChangeDate. Mock: 2026-11-23 — 2026-12-06.
            end: Конец периода включительно, YYYY-MM-DD, не раньше start;
                максимум 31 календарный день. Финансовые отчёты — weekly.
            report_id: Положительный ID из report_index результата kind=reports.
                Обязателен для report_details; для остальных видов не используется,
                по умолчанию None. Для детализации также применяется период.

        Returns:
            WBDataset: run_id/dataset_id сохранённого снимка, mode, period,
            timezone, retrieved_at (время начала загрузки), methodology_version,
            status, rows/pages, aggregates и warnings. Rows — загруженные строки,
            selected_rows — уникальные строки внутри периода. В orders есть
            счётчики заказанных единиц, включая отмены, а не корзин; денежные
            суммы — десятичные строки в единицах поля источника. Complete означает
            окончание выбранной загрузки, включая пустую; partial — неполноту,
            unavailable — ошибку до получения страниц. Проверяйте mode/status
            и warnings до выводов: пустой mock не доказывает отсутствие продаж.
            Реестр ограничен 20 отчётами, группы — 50; загрузка — 100000 строк.
            Ошибки источника, лимитов и контракта отражаются в статусе/предупреждениях.

        Raises:
            ValueError: Неверный период или параметры; исправьте аргументы.
            WBError: Уже идёт другая загрузка WB; повторите после её завершения.
            sqlite3.Error: Ошибка локальной SQLite; снимок может не сохраниться.
        """
        return await service.load(
            WBRequest(kind=kind, start=start, end=end, report_id=report_id)
        )

    async def get_wb_saved_run(
        run_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")],
    ) -> dict | None:
        """Прочитать свой сохранённый запуск WB без обновления и запросов API.

        Используйте для повторного просмотра результата get_wb_dataset.
        Читает локальную SQLite текущего владельца и кабинета; данные не освежает.
        Возвращает parameters, created_at, status, result, mode и note; result —
        исходный WBDataset. None означает, что запуск не найден или недоступен
        владельцу/кабинету, а не нулевые продажи. У незавершённого запуска result
        может быть None; running после перезапуска не подтверждает готовность.
        Проверяйте mode/status/warnings исходного результата.

        Args:
            run_id: Строковый UUID из run_id результата get_wb_dataset;
                не ID финансового отчёта WB. Не выдумывайте идентификатор.

        Returns:
            Словарь parameters, created_at, status, result, mode и note либо
            None, если запуск не найден или принадлежит другому владельцу/кабинету.
            Result содержит WBDataset с агрегатами и ограничениями либо None
            для незавершённого запуска. Running после перезапуска может означать
            прерывание; не трактуйте его как готовый отчёт. При result проверяйте
            исходные mode/status/warnings. None не означает нулевые продажи.

        Raises:
            sqlite3.Error: Ошибка чтения локальной SQLite.
        """
        return await service.store.get(run_id)

    registry.register(get_wb_dataset, sequential=True)
    registry.register(get_wb_saved_run)
