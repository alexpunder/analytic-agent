"""Ограниченный инструмент товаров и прогноза по архиву владельца."""

import sqlite3
from typing import Annotated, Literal

from pydantic import Field

from src.analytics.sales_projection import Level
from src.chat.events import progress
from src.chat.visuals import product_ranking, product_trend, with_chart
from src.integrations.marketplaces.rask_data import RaskError
from src.reports.assortment import collect_catalog, historical_article, latest
from src.reports.owners.base import ID, Date
from src.reports.owners.discussion import TextFilter
from src.reports.owners.periods import Kind, Relative
from src.reports.owners.presentation import CHANNELS
from src.reports.owners.summary import OwnerReportView, ReportFactView, report_view
from src.reports.product_forecast import create_projection, get_projection
from src.reports.product_pdf import number

Channel = Literal[
    "retail", "online", "wholesale", "golden_apple", "wb", "ozon", "yandex"
]
Horizon = Literal[1, 4, 8, 13, 26]


Sort = Literal["revenue", "units", "margin_percent", "returned", "stock"]
Direction = Literal["asc", "desc"]
Limit = Annotated[int, Field(ge=1, le=10)]


def matching_products(catalog, query, channel, level):
    term = (query or "").casefold().strip()
    rows = [r for r in catalog.rows if (not channel or r.channel == channel)]
    if level == "group":
        rows = [r for r in rows if r.group and term in r.group.casefold()]
    elif level == "product":
        exact = [
            r
            for r in rows
            if term and term in (r.label.casefold(), r.article.casefold())
        ]
        rows = exact or [
            r for r in rows if term in (r.label + " " + r.article).casefold()
        ]
    return rows


def projection_facts(run, projection):
    from src.reports.owners.summary import ForecastRef

    if projection.report_id != run.id:
        return OwnerReportView(notice="Прогноз относится к другой версии отчёта.")
    history = projection.history
    span = (
        f"{min(history):%d.%m.%Y}–{max(history):%d.%m.%Y} (начала недель)"
        if history
        else "нет подтверждённых наблюдений"
    )
    total = (
        number(sum(projection.predictions.values())) if projection.predictions else "—"
    )
    lines = [
        f"{projection.label[:100]} · прогноз с {projection.cutoff:%d.%m.%Y} на {projection.horizon} нед. — {total} шт. История {len(history)} недель, {span}. {projection.description()}"
    ]
    lines.extend(
        f"{projection.label[:100]} · прогноз на неделю с {day:%d.%m.%Y} — {number(value)} шт."
        for day, value in sorted(projection.predictions.items())
    )
    from src.reports.forecast_review import explain

    lines.extend(explain(projection)[: max(0, 40 - len(lines))])
    return OwnerReportView(
        run=report_view(run, None).run,
        forecast_ref=ForecastRef(
            id=projection.id, catalog_id=projection.catalog_id, key=projection.key
        ),
        facts=tuple(
            ReportFactView(
                id=f"product-{i}",
                section="Прогноз",
                text=line[:500],
                source_refs=(projection.catalog_id, projection.id),
            )
            for i, line in enumerate(lines, 1)
        ),
        notice=" ".join(projection.issues)[:500] or None,
    )


async def archived_projection(store, report_id, ref):
    from src.analytics.sales_projection import Projection

    result = await latest(
        store,
        report_id,
        "forecast",
        ref.catalog_id + "/" + ref.key,
        Projection,
        version=ref.id,
    )
    if result and (result.id, result.report_id, result.catalog_id, result.key) == (
        ref.id,
        report_id,
        ref.catalog_id,
        ref.key,
    ):
        return result
    return None


async def product_facts(
    store,
    report_id,
    query,
    channel,
    level,
    horizon,
    action,
    *,
    season: bool = False,
    sort_by: Sort = "revenue",
    direction: Direction = "desc",
    limit: int = 10,
    margin_below: int | None = None,
):
    """Извлечь проверенные факты одного снимка с ограничением объёма для модели."""
    if not report_id:
        reports = await store.recent_ready()
        if not reports:
            return OwnerReportView(notice="Сначала соберите рабочую сводку.")
        report_id = reports[0].id
    run = await store.status(report_id)
    report = await store.get(report_id)
    if not run or not report:
        return OwnerReportView(notice="Сводка недоступна.")
    progress.get()("Проверяю товарные данные…")
    from src.chat.intents import current
    from src.chat.selection import remember

    task = current.get()
    if task and task.catalog_id:
        catalog = await latest(store, report.id, version=task.catalog_id)
        if not catalog or catalog.report_id != report.id:
            return OwnerReportView(notice="Закреплённая версия каталога недоступна.")
    elif action == "history":
        if channel not in {"wb", "ozon", "yandex"} or not query or not query.strip():
            return OwnerReportView(
                notice="Для истории РАСК укажите точный артикул и одну площадку."
            )
        catalog = await historical_article(store, report, channel, query.strip())
    else:
        catalog = await latest(store, report.id)
    if action == "collect" or (
        not catalog and action in {"read", "predict", "pdf", "match", "trend", "rank"}
    ):
        progress.get()("Собираю товарный каталог…")
        catalog = await collect_catalog(store, report.id, progress=progress.get())
    if (
        query
        and channel in {"wb", "ozon", "yandex"}
        and level == "product"
        and action in {"read", "forecast", "predict"}
    ):
        card = await latest(store, report.id, "article", channel)
        if (
            card
            and card.rows
            and card.rows[0].article.casefold() == query.strip().casefold()
            and (not catalog or channel in catalog.incomplete)
        ):
            catalog = card
    if not catalog:
        return OwnerReportView(
            notice="Товарный отчёт ещё не собран. Запросите сбор товарного отчёта."
        )
    term = (query or "").strip()
    rows = matching_products(catalog, query, channel, level)
    if task and task.uid:
        rows = [r for r in rows if r.uid == task.uid]
    if not rows:
        return OwnerReportView(notice="В товарном отчёте нет подходящих позиций.")
    if (
        action in ("trend", "match")
        or (action in ("read", "pdf") and term and level == "product")
    ) and len(rows) != 1:
        choices = ", ".join(
            f"{CHANNELS[r.channel]} · {r.article[:25]} {r.label[:32]}" for r in rows[:4]
        )
        return OwnerReportView(
            clarification_required=True,
            notice=f"Уточните один товар и канал. Варианты — {choices}",
        )
    if len(rows) == 1:
        remember(catalog, rows)
    facts = []
    notice = None
    attachment = None

    def add(text):
        facts.append(
            ReportFactView(
                id=f"product-{len(facts) + 1}",
                section="Товары",
                text=text[:500],
                source_refs=(catalog.id,),
            )
        )

    if action in ("predict", "forecast"):
        if (
            len({r.channel for r in rows}) != 1
            or (level == "product" and len(rows) != 1)
            or (level == "group" and len({r.group for r in rows}) != 1)
        ):
            return OwnerReportView(
                clarification_required=True,
                notice="Уточните один канал и точный артикул или группу для прогноза.",
            )
        row = rows[0]
        progress.get()("Ищу готовый прогноз…")
        if season:
            from src.analytics.season import ForecastWindow
            from src.reports.product_forecast import next_week

            horizon = ForecastWindow.season(next_week(report)).horizon
        projection = await get_projection(store, catalog, row, level, horizon)
        if not projection and action == "predict":
            progress.get()("Загружаю историю продаж и рассчитываю прогноз…")
            projection = await create_projection(
                store,
                report,
                catalog,
                row,
                level,
                horizon,
                progress=progress.get(),
                season=season,
            )
        if not projection:
            return OwnerReportView(
                notice="Нет сохранённого прогноза на указанный горизонт."
            )
        return projection_facts(run, projection)
    elif action == "trend":
        row = rows[0]
        if not row.daily:
            return OwnerReportView(
                notice="Для этого товара нет дневных значений выручки."
            )
        for day, value in sorted(row.daily.items())[-10:]:
            add(f"{row.label[:100]} · {day:%d.%m.%Y} — {number(value)} ₽")
        notice = (
            "Последние доступные даты. Пропущенные дни не считаются нулевыми продажами."
        )
    elif action in ("match", "pdf"):
        from src.reports.owners.summary import ProductAction

        attachment = ProductAction(
            kind=action,
            catalog_id=catalog.id,
            channel=channel,
            level=level,
            query=query or "",
        )
        if action == "match":
            add(
                f"Подтвердите соответствие с 1С для {rows[0].label[:100]} · {rows[0].article[:60]} ({CHANNELS[rows[0].channel]})."
            )
        else:
            add(f"Для товарного PDF отобрано позиций — {len(rows)}.")
    else:
        if margin_below is not None:
            rows = [
                r
                for r in rows
                if r.margin_percent is not None and r.margin_percent < margin_below
            ]
            notice = (
                f"Маржа ниже {margin_below} %. Позиции без себестоимости исключены."
            )
            if not rows:
                return OwnerReportView(notice=notice + " Нет подходящих позиций.")
        known = [r for r in rows if getattr(r, sort_by) is not None]
        if not known:
            return OwnerReportView(notice="Для сортировки нет подтверждённых значений.")
        if len(known) != len(rows):
            notice = f"Исключено позиций без показателя — {len(rows) - len(known)}."
        selected = sorted(
            known, key=lambda x: getattr(x, sort_by), reverse=direction == "desc"
        )[:limit]
        remember(catalog, selected)
        for r in selected:
            warning = (
                r.coverage + " "
                if r.coverage
                else "Неполная сверка. "
                if r.channel in catalog.incomplete
                else ""
            )
            add(
                f"{warning}{CHANNELS[r.channel]} · {r.label[:110]} · {r.article[:60]} · реализация {number(r.units)} шт., выручка {number(r.revenue)} ₽, возвраты {number(r.returned)} шт., себестоимость {number(r.cost)} ₽, маржа {number(r.margin)} ₽ ({number(r.margin_percent)} %), операционная прибыль {number(r.profit)} ₽, остаток {number(r.stock)} шт."
            )
    if action == "rank":
        notice = (notice or "") + " Рейтинг по доступным данным."
    view = OwnerReportView(
        run=report_view(run, None).run,
        facts=tuple(facts),
        notice=notice,
        product_action=attachment,
        show_all=margin_below is not None or action in {"trend", "rank", "read"},
    )
    if action == "trend":
        return with_chart(view, lambda: product_trend(row))
    if action == "rank" or (action == "read" and margin_below is not None):
        return with_chart(view, lambda: product_ranking(selected, sort_by))
    return view


def register_products(
    registry, store, *, active_report=None, active_forecast=None, resolve=None
):
    """Зарегистрировать инструмент чата чтения и сбора по запросу."""

    async def analyze_products(
        action: Literal[
            "read",
            "collect",
            "forecast",
            "predict",
            "history",
            "trend",
            "rank",
            "pdf",
            "match",
        ] = "read",
        report_id: ID | None = None,
        query: TextFilter | None = None,
        channel: Channel | None = None,
        level: Level = "product",
        horizon: Horizon = 4,
        sort_by: Sort = "revenue",
        direction: Direction = "desc",
        limit: Limit = 10,
        margin_below: int | None = None,
        start: Date | None = None,
        kind: Kind = "week",
        period: Relative | None = None,
    ) -> OwnerReportView:
        """Показать товары, продажи и прогноз к рабочей сводке. Без ID используется сводка этого диалога.

        read читает до 10 товаров по выручке, forecast читает готовый прогноз без сети, включая до 26 недель в штуках. Для объяснения последнего прогноза вызови forecast без фильтров.
        По просьбе собрать историю отдельного артикула РАСК используй history и точный query.
        Только по просьбе собрать данные используй collect (все страницы РАСК) или
        predict (до 104 недель 1С или РАСК). Они сохраняют локальные версии.
        Прогноз — оценка продаж нетто в штуках, пропуски не нули. Нет данных — notice.
        Не возвращай собственные расчёты. Выбери до трёх fact_ids.

        Args:
            report_id: ID из create_owner_report или get_owner_report. Без ID нужна активная сводка.
            query: Артикул, название товара или группа. Для всего канала оставь пустым.
            channel: Код одного канала, например wb, ozon, yandex или retail.
            level: product, group или channel для прогноза.
            horizon: 1, 4 (по умолчанию), 8, 13 или 26 недель с понедельника после последней полной недели отчёта по Москве. Явная цель октябрь–январь задаётся вопросом и охватывает полные недели сезона, подготовка не входит в итог.
            action: read, collect, history, forecast, predict, rank для рейтинга, trend для динамики, pdf для вложения или match для локального выбора связи с 1С. При отсутствии каталога возможен сбор из API.
            sort_by: Для rank выбери units (штуки), revenue (рубли), margin_percent, returned или stock.
            direction: asc для наименьших, desc для наибольших значений.
            margin_below: Оставь только товары с маржой строго ниже указанного процента.
            limit: От 1 до 10 строк рейтинга.
            start: Начало отчётного периода вместо report_id.
            kind: Тип периода для start или period.
            period: last_closed или current вместо start. Для нового прогноза без контекста используется прошлая неделя.

        Returns:
            run с ID и датами, facts с выручкой в ₽, продажами в штуках и ссылкой
            на снимок. При неполной сверке укажи это ограничение. При отсутствии
            сопоставления или данных верни пояснение из notice.
        """
        try:
            from src.chat.intents import current

            if intent := current.get():
                if (
                    action == "predict"
                    and "forecast" not in intent.actions
                    or action == "collect"
                    and "refresh" not in intent.actions
                ):
                    return OwnerReportView(
                        notice="Подтвердите новый сбор данных или прогноз."
                    )
                if (
                    report_id
                    and report_id != active_report
                    and report_id not in intent.prompt
                ):
                    return OwnerReportView(notice="Уточните версию для анализа.")
                if intent.channel:
                    channel = intent.channel
                if intent.article:
                    query = intent.article
                    level = "product"
                import re

                if match := re.search(r"топ[ -]?(\d+)", intent.prompt, re.I):
                    limit = int(match[1])
                    if not 1 <= limit <= 10:
                        return OwnerReportView(
                            clarification_required=True,
                            notice="В чате доступны от одной до десяти позиций рейтинга.",
                        )
                    action = "rank"
                    if "units" in intent.metrics:
                        sort_by = "units"
                if action == "predict":
                    s = intent.prompt.lower()
                    if "групп" in s or "категори" in s:
                        level = "group"
                    elif "товар" in s or intent.article:
                        level = "product"
                        if not query or query.casefold() not in s and not intent.uid:
                            return OwnerReportView(
                                clarification_required=True,
                                notice="Уточните один товар и канал для прогноза.",
                            )
                    elif level == "group" or (
                        level == "channel" and not intent.channel
                    ):
                        return OwnerReportView(
                            clarification_required=True,
                            notice="Уточните товар, группу или весь канал.",
                        )
                    span = re.search(r"на (\d+) недел", s)
                    if span and int(span[1]) != horizon:
                        return OwnerReportView(
                            clarification_required=True,
                            notice="Уточните горизонт. Доступны 1, 4, 8, 13 и 26 недель.",
                        )
                if intent.uid and action == "rank":
                    action = "read"
                if active_report and not intent.period:
                    start, period = None, None
                if intent.period:
                    start, period, kind, report_id = (
                        intent.period.start,
                        None,
                        intent.period.kind,
                        None,
                    )
            if (start or period) and report_id:
                return OwnerReportView(
                    notice="Для выбора укажите один период или одну версию."
                )
            if resolve and (
                start
                or period
                or (action == "predict" and not report_id and not active_report)
            ):
                view = await resolve(
                    period=period or (None if start else "last_closed"),
                    calendar_kind=kind,
                    week_start=start if kind == "week" else None,
                    month_start=start if kind != "week" else None,
                )
                if not view.run or view.run.status != "ready":
                    return view
                report_id = view.run.id
            if not (report_id or active_report):
                return OwnerReportView(notice="Уточните период для анализа товаров.")
            if (
                action == "forecast"
                and active_forecast
                and not query
                and not channel
                and active_report
                and report_id in (None, active_report)
            ):
                projection = await archived_projection(
                    store, active_report, active_forecast
                )
                run = await store.status(active_report)
                if not projection or not run:
                    return OwnerReportView(
                        notice="Выбранная версия прогноза недоступна."
                    )
                return projection_facts(run, projection)
            return await product_facts(
                store,
                report_id or active_report,
                query,
                channel,
                level,
                horizon,
                action,
                season=bool(intent and intent.season and action == "predict"),
                sort_by=sort_by,
                direction=direction,
                limit=limit,
                margin_below=margin_below,
            )
        except (ValueError, sqlite3.Error, OSError) as exc:
            return OwnerReportView(
                notice=str(exc)
                if isinstance(exc, RaskError)
                else "Проверьте товар, канал и доступ к источнику."
            )

    registry.register(
        analyze_products,
        sequential=True,
        creates_local_snapshot=True,
        idempotent=False,
        open_world=True,
    )


async def selected_products(store, report_id, action):
    """Восстановить именно ту версию каталога, с которой работал инструмент."""
    from src.reports.owners.summary import ProductAction

    selected = ProductAction.model_validate(action)
    report = await store.get(report_id)
    catalog = await latest(store, report_id, version=selected.catalog_id)
    if not report or not catalog or catalog.report_id != report_id:
        raise ValueError("Исходный каталог недоступен.")
    rows = matching_products(catalog, selected.query, selected.channel, selected.level)
    if not rows or (selected.kind == "match" and len(rows) != 1):
        raise ValueError("Уточните выбор товара.")
    return report, catalog, rows
