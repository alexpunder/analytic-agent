"""Планирование ограниченных запросов без ключей, сети и неутверждённых формул."""

import calendar
from datetime import date, timedelta

from src.analytics.wb_weekly import iso_week_period, year_ago_start
from src.integrations.marketplaces.constants import OZON_METHODS
from src.integrations.marketplaces.contracts import (
    ozon_snapshot,
    validate_ozon,
    validate_yandex,
    yandex_contracts,
)
from src.integrations.marketplaces.models import (
    MarketplacePlan,
    MarketplaceScope,
    OzonAccrualDayRequest,
    OzonAnalyticsRequest,
    OzonRealizationListRequest,
    PlannedRequest,
    Role,
    Window,
    YandexMonthlyRequest,
    YandexPeriodRequest,
    YandexShowsRequest,
)


def build_marketplace_plan(
    week_start: date, scope: MarketplaceScope, *, as_of: date, include_yoy: bool = True
) -> MarketplacePlan:
    """Подготовить минимальные запросы недель и месячных сверок, не выполняя их.

    Args:
        week_start: Понедельник закрытой недели в отчётном поясе Europe/Moscow.
        scope: ID кабинета Ozon и разрешённых магазинов одного кабинета ЯМ из runtime.
        as_of: Явная московская дата проверки закрытия недели.
        include_yoy: Добавить ту же ISO-неделю прошлого года; без пары 53 — пропуск.

    Returns:
        План с дедупликацией месячных/дневных запросов и перечислением зависимых
        недель. blocked_schema — выбор метода подтверждён, тело запроса не выдумано
        и не готово к отправке. CSV — ZIP с листами, не обычный JSON-ответ метода.
        Доступ к истории/подписка/готовность документов не подтверждаются.
    """
    iso_week_period(week_start, as_of=as_of)
    periods: list[tuple[Role, date]] = [
        ("current", week_start),
        ("previous", week_start - timedelta(days=7)),
    ]
    old = year_ago_start(week_start)
    if include_yoy and old:
        periods.append(("year_ago", old))
    requests = []
    for role, start in periods:
        week = Window(start=start, end=start + timedelta(days=6))
        requests.append(
            PlannedRequest(
                kind="analytics",
                marketplace="ozon",
                path=OZON_METHODS["analytics"],
                window=week,
                used_by=(role,),
                schema_status="provided_snapshot",
                body=OzonAnalyticsRequest(date_from=week.start, date_to=week.end),
                note="revenue — сумма заказов; это не реализация. Пагинация offset, ограничение частоты/истории.",
            )
        )
        for day in range(7):
            current = start + timedelta(days=day)
            requests.append(
                PlannedRequest(
                    kind="accrual_day",
                    marketplace="ozon",
                    path=OZON_METHODS["accrual_day"],
                    window=Window(start=current, end=current),
                    used_by=(role,),
                    schema_status="provided_snapshot",
                    body=OzonAccrualDayRequest.model_validate(
                        {"date": current, "last_id": ""}
                    ),
                    note="История начислений с 01.01.2022; повторять date с last_id, курсор живёт 15 минут. Соответствие схеме не доказывает доступность периода или бизнес-классификацию type_id.",
                )
            )
        requests.append(
            PlannedRequest(
                kind="accrual_types",
                marketplace="ozon",
                path=OZON_METHODS["accrual_types"],
                window=week,
                used_by=(role,),
                schema_status="provided_snapshot",
                body=None,
                note="Справочник начислений; запросить и сохранить его версию до финансовой нормализации.",
            )
        )
        common = {"dateFrom": week.start, "dateTo": week.end}
        for campaign in scope.yandex_campaign_ids:
            body = YandexShowsRequest(campaignId=campaign, **common)
            validate_yandex("shows_sales", body.model_dump(mode="json"))
            requests.append(
                PlannedRequest(
                    kind="shows_sales",
                    marketplace="yandex",
                    path=yandex_contracts()["shows_sales"]["path"],
                    window=week,
                    used_by=(role,),
                    schema_status="official_snapshot",
                    body=body,
                    format="CSV",
                    note="Раздельные даты заказа/доставки/возврата и когортные колонки; не суммировать разные базы.",
                )
            )
        for kind in ("orders", "returns", "services"):
            body = YandexPeriodRequest(
                businessId=scope.yandex_business_id,
                campaignIds=scope.yandex_campaign_ids,
                **common,
            )
            validate_yandex(kind, body.model_dump(mode="json"))
            requests.append(
                PlannedRequest(
                    kind=kind,
                    marketplace="yandex",
                    path=yandex_contracts()[kind]["path"],
                    window=week,
                    used_by=(role,),
                    schema_status="official_snapshot",
                    body=body,
                    format="CSV",
                    note="Генерация → info до DONE → ZIP. Фильтр campaignIds обязателен для выбранных магазинов; без двойного счёта с другими отчётами.",
                )
            )
        months = {(day.year, day.month) for day in (week.start, week.end)}
        for year, month in sorted(months):
            whole = Window(
                start=date(year, month, 1),
                end=date(year, month, calendar.monthrange(year, month)[1]),
            )
            requests.append(
                PlannedRequest(
                    kind="realization_list",
                    marketplace="ozon",
                    path=OZON_METHODS["realization_list"],
                    window=whole,
                    used_by=(role,),
                    schema_status="provided_snapshot",
                    body=OzonRealizationListRequest.model_validate(
                        {"from": whole.start, "to": whole.end}
                    ),
                    note="Все номера документов месяца → number/create или number/posting/create → report/info. Схема подтверждена предоставленным файлом; опубликованность документов неизвестна.",
                )
            )
            for campaign in scope.yandex_campaign_ids:
                body = YandexMonthlyRequest(campaignId=campaign, year=year, month=month)
                validate_yandex("realization", body.model_dump(mode="json"))
                requests.append(
                    PlannedRequest(
                        kind="realization",
                        marketplace="yandex",
                        path=yandex_contracts()["realization"]["path"],
                        window=whole,
                        used_by=(role,),
                        schema_status="official_snapshot",
                        body=body,
                        format="CSV",
                        note="Месячный финансовый документ для сверки. Готовность неизвестна; неделю выделять по подходящим датам строк, не делить месяц пропорционально.",
                    )
                )
    # Повторный месячный документ ноября нужен и текущей, и предыдущей неделе.
    unique = {}
    for request in requests:
        if request.marketplace == "ozon":
            validate_ozon(
                request.kind,
                request.body.model_dump(mode="json") if request.body else None,
            )
        key = (
            request.marketplace,
            request.kind,
            request.body.model_dump_json() if request.body else str(request.window),
        )
        if request.kind == "accrual_types":
            key = ("ozon", "accrual_types", "reference_snapshot")
        if key in unique:
            previous = unique[key]
            unique[key] = PlannedRequest.model_validate(
                previous.model_dump()
                | {
                    "used_by": tuple(
                        dict.fromkeys((*previous.used_by, *request.used_by))
                    )
                }
            )
        else:
            unique[key] = request
    return MarketplacePlan(
        scope=scope,
        ozon_contract_sha256=ozon_snapshot()["source_sha256"],
        requests=tuple(unique.values()),
        limitations=(
            "План не выполняет запросы и не доказывает права/тариф/охват моделей поставки.",
            "Временная зона дневных аналитических бакетов требует сверки с отчётной Москвой.",
            "Оперативные суммы заказов/доставок и выплата не заменяют реализацию до скидок площадки.",
            "Ozon: используется предоставленный Swagger с журналом исправлений vendor-схемы; live и финансовая методика не подтверждены.",
        ),
    )
