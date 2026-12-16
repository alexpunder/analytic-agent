"""Узкие read-only инструменты нормализованной mock-розницы для агента/MCP."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field

from src.analytics.onec_contracts import METRICS, VERSION, Contract
from src.analytics.onec_retail import RetailPoint, RetailSummary
from src.analytics.onec_shipments import ChannelResult
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.tools.registry import ToolRegistry


class RetailView(Contract):
    kind: Literal["onec_retail"] = "onec_retail"
    calculation_id: str
    week_start: date
    mode: Literal["mock"] = "mock"
    methodology_version: Literal["onec-retail-demo-v1"] = VERSION
    business_verified: Literal[False] = False
    status: Literal["complete", "partial", "unavailable"]
    sources: dict[str, str]
    metrics: dict[str, RetailPoint]
    wow: dict[str, dict[str, Decimal | str | None]]
    yoy: dict[str, dict[str, Decimal | str | None]]
    stores: dict[str, dict[str, RetailPoint]] = Field(
        default_factory=dict, max_length=10
    )
    products: dict[str, Decimal] = Field(default_factory=dict, max_length=10)
    truncated: bool = False
    warnings: tuple[str, ...]


class OneCToolIssue(Contract):
    """Техническая ошибка аргумента: нет новых финансовых фактов/скрытого сбора."""

    kind: Literal["onec_tool_issue"] = "onec_tool_issue"
    status: Literal["unavailable"] = "unavailable"
    code: Literal["saved_snapshot_unavailable"] = "saved_snapshot_unavailable"
    message: str = "Снимок недоступен либо не соответствует каналу/неделе. Для нового сбора повторите вызов без snapshot_id (или с JSON null). Для чтения нужен точный snapshot_id прежнего результата. Не придумывайте ID."


def retail_view(
    result: RetailSummary, *, details: bool = False, limit: int = 5
) -> RetailView:
    """Ограничить представление; сортировка товаров — по готовой нетто-выручке goods."""
    return RetailView(
        calculation_id=result.calculation_id,
        week_start=result.current.period.start,
        status=result.current.status,
        sources={
            key: item.source_id
            for key, item in (
                ("current", result.current),
                ("previous", result.previous),
                ("year_ago", result.year_ago),
            )
            if item
        },
        metrics=result.current.metrics,
        wow=result.wow,
        yoy=result.yoy,
        stores=dict(list(result.current.stores.items())[:limit]) if details else {},
        products=dict(
            sorted(result.current.products.items(), key=lambda p: (-p[1], p[0]))[:limit]
        )
        if details
        else {},
        truncated=details
        and (
            len(result.current.stores) > limit or len(result.current.products) > limit
        ),
        warnings=tuple([*result.limitations, *result.current.warnings][:12]),
    )


def register_onec_tools(
    registry: ToolRegistry, settings: OneCSettings, owner_id: str
) -> None:
    """Добавить прикладные инструменты без открытия сети; raw query/code отсутствуют."""
    service = RetailService(settings, owner_id)

    def get_onec_status() -> dict:
        """Показать режим и техническую готовность 1С без сети и без секретов.

        enabled/mode описывают настройки; retail_live_available=false означает,
        что рабочая аналитика УНФ ещё не подключена. Не доказывает права чтения,
        наличие профиля, установленную версию коннектора или доступность сервера.

        Returns:
            Режим, готовность demo-розницы и необходимость проверки профиля.
        """
        return {
            "enabled": settings.enabled,
            "mode": settings.mode,
            "retail_mock_available": settings.enabled and settings.mode == "mock",
            "retail_live_available": False,
            "business_profile_verified": False,
            "mock_channels": [
                "retail",
                "online",
                "wholesale",
                "golden_apple",
                "production",
            ],
            "demo_week_start": "2026-11-30",
        }

    async def get_onec_retail_summary(
        week_start: date,
        calculation_id: Annotated[str | None, Field(max_length=100)] = None,
        include_yoy: bool = False,
    ) -> RetailView:
        """Получить готовые KPI розницы 1С на синтетике, без арифметики модели.

        Возвращает mode=mock, status, metrics, готовые wow/yoy, sources и
        calculation_id. null не равен нулю; business_verified=false. Нет
        себестоимости, маржи, прибыли и конверсии трафика. Не называть это
        реальными данными УНФ. Raw query/BSL и сеть этому инструменту недоступны.
        Без calculation_id создаёт новые mock-снимки и сохраняет расчёт в SQLite;
        с ID только читает сохранённый результат своей базы/владельца/режима.

        Args:
            week_start: Понедельник закрытой недели YYYY-MM-DD, Europe/Moscow.
                Демо 2026-11-30 или 2026-11-23; вне покрытия status=unavailable.
            calculation_id: ID прежней сводки для повторного вопроса без сбора.
                None создаёт новый расчёт. Не ID технического REST-запуска.
            include_yoy: При новом сборе добавить ту же ISO-неделю прошлого года.
                При чтении True требует уже сохранённого year_ago.
        Returns:
            Ограниченная сводка; значения денег в JSON — десятичные строки.
        Raises:
            ValueError: Неверная неделя/ID, live или выключенный новый сбор.
        """
        if calculation_id:
            result = await service.get(calculation_id)
            if (
                result is None
                or result.current.period.start != week_start
                or (include_yoy and result.year_ago is None)
            ):
                raise ValueError("Расчёт недоступен либо не соответствует неделе/YoY")
        else:
            result = await service.collect(week_start, include_yoy=include_yoy)
        return retail_view(result)

    async def get_onec_retail_details(
        calculation_id: Annotated[str, Field(min_length=1, max_length=100)],
        limit: Annotated[int, Field(ge=1, le=10)] = 5,
    ) -> RetailView:
        """Прочитать магазины и товары готового demo-расчёта розницы без API/LLM.

        Возвращает mode=mock/status, до limit магазинов по ID и товаров goods по
        нетто-выручке. truncated=true означает ограниченный список. Кофейня,
        мастер-классы, услуги и сертификаты в товарный топ не входят. При
        неполноте источника числовые итоги недоступны; не придумывайте причины.

        Args:
            calculation_id: calculation_id из get_onec_retail_summary своей базы.
            limit: Предел магазинов и товаров, 1–10, по умолчанию 5.
        Returns:
            RetailView с готовыми KPI, stores/products и источниками; без сбора.
        Raises:
            ValueError: ID недоступен либо limit вне 1–10.
        """
        if not 1 <= limit <= 10:
            raise ValueError("limit должен быть 1–10")
        result = await service.get(calculation_id)
        if result is None:
            raise ValueError("Расчёт недоступен")
        return retail_view(result, details=True, limit=limit)

    def get_onec_metric_definition(metric_id: str) -> dict:
        """Прочитать demo-определение метрики 1С без данных кабинета и сети.

        defined означает определение, а не рассчитанное значение; not_found
        возвращает available_ids. Версия onec-retail-demo-v1 не бизнес-эталон.
        Не исполняйте formula как код; деньги считает только Python-сервис.

        Args:
            metric_id: Точный ключ metrics прежней сводки, например revenue.
        Returns:
            status, metric_id, definition либо доступные ID; без побочных эффектов.
        """
        return {
            "status": "defined" if metric_id in METRICS else "not_found",
            "metric_id": metric_id,
            "definition": METRICS.get(metric_id),
            "available_ids": list(METRICS),
            "version": VERSION,
        }

    for tool in (get_onec_status, get_onec_metric_definition):
        registry.register(tool)
    registry.register(get_onec_retail_summary, sequential=True)
    registry.register(get_onec_retail_details)

    async def get_onec_channel_summary(
        channel: Literal["online", "wholesale", "golden_apple", "production"],
        week_start: date,
        snapshot_id: Annotated[str | None, Field(max_length=100)] = None,
    ) -> ChannelResult | OneCToolIssue:
        """Получить готовые KPI demo-канала 1С, без произвольных запросов/кода.

        mode=mock, status, metrics и units описывают синтетику, не показатели УНФ.
        null не ноль, business_verified=false. Без snapshot_id новый снимок
        сохраняет входы и результат в SQLite; с ID только чтение своей области.
        Прибыль/себестоимость недоступны, причины отклонений не подтверждаются.
        kind=onec_tool_issue означает ошибку ID без новых данных/скрытого сбора:
        исправьте аргументы по message либо сообщите о недоступности пользователю.

        Args:
            channel: online — ИМ; wholesale — опт с исключениями по ID;
                golden_apple — отгрузки выделенному покупателю ЗЯ, не поставки PO.
                production — выпуск по участкам, без табеля/ставок/ФОТ.
            week_start: Понедельник закрытой недели Москвы, демо 2026-11-30.
            snapshot_id: ID предыдущего результата для чтения без сбора; не ID REST.
                Не придумывайте ID. Для первого запроса всегда None/не передавать.
        Returns:
            Готовые KPI, источник, версия, период, до 5 товаров/клиентов и ограничения.
        Raises:
            ValueError: Неверный период/канал или новый сбор в live/выключенном режиме.
        """
        channels = ChannelService(settings, owner_id)
        if snapshot_id:
            result = await channels.get(snapshot_id)
            if (
                result is None
                or result.channel != channel
                or result.period.start != week_start
            ):
                return OneCToolIssue()
            return result
        return await channels.collect(channel, week_start)

    registry.register(get_onec_channel_summary, sequential=True)
