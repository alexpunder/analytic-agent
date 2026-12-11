"""Тонкие WB-инструменты, общие для PydanticAI и FastMCP."""

from datetime import date
from typing import Annotated

from pydantic import Field

from src.analytics.wb_methodology import get_wb_methodology
from src.analytics.wb_methodology import (
    get_wb_metric_definition as read_metric_definition,
)
from src.analytics.wb_views import (
    WBMetricLookup,
    WBProductView,
    WBRunSelection,
    WBSummaryView,
    summary_view,
)
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.models import DatasetKind, WBDataset, WBRequest
from src.integrations.wildberries.products import WBProductService
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.tools.registry import ToolRegistry


def register_wb_tools(
    registry: ToolRegistry, settings: WBSettings, owner_id: str
) -> None:
    """Зарегистрировать инструменты загрузки, аналитики и определений WB.

    Args:
        registry: Явный реестр разрешённых инструментов агента и MCP.
        settings: Настройки источника, кабинета, режима и локальной базы WB.
        owner_id: Владелец запусков; чтение результатов ограничено им и кабинетом.

    Returns:
        None. Добавляет инструменты в реестр, не открывая сеть или базу данных.
    """
    service = WBService(settings, owner_id)
    weekly = WBWeeklySummaryService(service)
    products = WBProductService(weekly)

    def get_wb_metric_definition(metric_id: str) -> WBMetricLookup:
        """Прочитать смысл одной WB-метрики, её формулу и ограничения без API.

        Возвращает status=defined и definition с title/unit/source/fields/formula,
        не числовое значение кабинета. availability=requires_inputs означает,
        что для расчёта нужны отсутствующие внешние данные. При неизвестном ID
        возвращает not_found, definition=None и список available_ids; выберите
        точный ID, не угадывайте смысл по похожему названию. Не исполняйте formula
        как код и не рассчитывайте по ней новые деньги самостоятельно.

        Args:
            metric_id: ID из metrics[].id результата get_wb_summary, например
                revenue_before_spp или orders_units. Не русское название.

        Returns:
            WBMetricLookup с определением либо not_found и допустимыми ID.
            Только локальное чтение версионируемого каталога, без сети/модели.
        """
        try:
            return WBMetricLookup(
                status="defined", definition=read_metric_definition(metric_id)
            )
        except KeyError:
            return WBMetricLookup(
                status="not_found",
                definition=None,
                available_ids=[m.id for m in get_wb_methodology().metrics],
            )

    async def get_wb_summary(
        week_start: date,
        sources: WBRunSelection | None = None,
        include_yoy: bool = False,
    ) -> WBSummaryView:
        """Получить готовые недельные KPI WB и изменения, без арифметики модели.

        Основной инструмент для недельной аналитики. Возвращает metrics с
        русскими title, unit, currency, точками current/previous и готовыми wow/yoy.
        Денежные значения — десятичные строки; null с reason не равен нулю.
        Проверяйте mode, status и статус каждой точки: complete касается только
        поддержанных KPI; прибыль/себестоимость указаны как недоступные отдельно.
        Partial/unavailable не выдавайте за полный отчёт. Цена реализации — до
        СПП; заказы без отмены не подтверждают доставку или выкуп.

        Без sources выполняет три последовательные загрузки общего диапазона
        двух недель и сохраняет страницы в SQLite; сеть только при WB_MODE=live.
        С sources читает ровно эти снимки без API/LLM и обновления. Передавайте
        sources из прежнего результата целиком для повторного вопроса/детализации.
        Не подставляйте calculation_id вместо ID исходных запусков.

        Args:
            week_start: Понедельник завершённой ISO-недели, YYYY-MM-DD,
                Europe/Moscow. Для демо сравнения: 2026-11-30 (до 2026-12-06).
            sources: Снимки из sources результата get_wb_summary; None (по
                умолчанию) создаёт новую загрузку. Чужие/неполные/неподходящие
                снимки дают недоступные метрики. previous/year_ago опциональны.
            include_yoy: False по умолчанию. При sources=None запрашивает также
                ту же ISO-неделю прошлого года. При sources заданных True требует
                sources.year_ago; иначе исправьте аргументы. История вне mock
                23.11–06.12.2026 недоступна, а не равна нулю.

        Returns:
            Компактная сводка с mode/status, версией методики, period, sources,
            временем исходных загрузок и расчёта, KPI/сравнениями и ограничениями.
            До 3 валют, 10 примеров расходов и 12 предупреждений; усечение явно
            помечено. Примеры расходов не полный P&L. Расчёт выполняется Python,
            новые проценты/деньги не считайте самостоятельно. Этот инструмент
            сохраняет исходные запуски; отдельный снимок отчёта создаётся
            через страницу «Отчёты WB».

        Raises:
            ValueError: Неверная/незавершённая неделя или противоречивые параметры.
            WBError: Уже идёт другая загрузка WB; повторите позже.
            sqlite3.Error: Локальная база недоступна.
        """
        if sources is None:
            result = await weekly.collect(week_start, include_yoy=include_yoy)
        else:
            if include_yoy and sources.year_ago is None:
                raise ValueError(
                    "Для include_yoy нужны sources.year_ago или новый сбор без sources"
                )
            result = await weekly.from_saved(
                week_start,
                sources.current.model_dump(),
                previous_runs=sources.previous.model_dump()
                if sources.previous
                else None,
                year_ago_runs=sources.year_ago.model_dump()
                if sources.year_ago
                else None,
            )
        return summary_view(result)

    async def get_wb_product_breakdown(
        week_start: date,
        sources: WBRunSelection,
        limit: Annotated[int, Field(ge=1, le=10)] = 5,
        nm_id: Annotated[int | None, Field(gt=0)] = None,
        currency: Annotated[str | None, Field(min_length=1, max_length=10)] = None,
    ) -> WBProductView:
        """Показать товары WB по финансовой реализации из снимков сводки без API.

        Вызывайте после get_wb_summary, передав его sources. Возвращает не более
        limit товаров по nmId с готовыми счётчиками, реализацией до СПП, средней
        ценой и изменением к прошлой неделе. Это дополнительная детализация WB,
        а не топ-5 Розницы/ИМ. Не сопоставляет товары по названиям и не распределяет
        общие расходы: unallocated_expense_examples показывает их отдельно.
        Проверяйте mode/status и ranking_complete: при False список по ID,
        не доказанный топ. Null означает неизвестное; отсутствие строки не ноль.
        ranking_reason может потребовать currency или указать неполноту источника.

        Args:
            week_start: Понедельник той же закрытой ISO-недели, что в сводке,
                YYYY-MM-DD, Europe/Moscow; демо — 2026-11-30.
            sources: Объект sources результата get_wb_summary, с настоящими
                run ID. calculation_id и ID отчёта WB сюда не подходят.
            limit: Максимум строк 1–10, по умолчанию 5. products_truncated
                означает, что показана только часть наблюдаемых товаров.
            nm_id: Положительный nmId для одного товара либо None для списка.
                Берётся из прежней детализации/источника, не угадывается по имени.
            currency: Точная валюта из available_currencies. None выбирает
                единственную; при нескольких инструмент вернёт currency_required.

        Returns:
            Ограниченная WBProductView с mode/status, источниками и методикой,
            products, ranking_complete/reason и расходами без SKU. Только чтение
            SQLite; нет повторных запросов WB/модели. Каталог ограничен 2000 nmId
            на источник/неделю, превышение даёт неполноту. Не считает прибыль,
            когортный выкуп или YoY товаров; расходы-примеры могут быть усечены.

        Raises:
            ValueError: Неверная неделя/ограничения; исправьте параметры.
            sqlite3.Error: Локальная база недоступна.
        """
        return await products.from_saved(
            week_start, sources, limit=limit, nm_id=nm_id, currency=currency
        )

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
    registry.register(get_wb_summary, sequential=True)
    registry.register(get_wb_product_breakdown, sequential=True)
    registry.register(get_wb_metric_definition)
