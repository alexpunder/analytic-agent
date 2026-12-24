"""Ограниченный инструмент товаров и прогноза по архиву владельца."""

import sqlite3
from typing import Literal

from src.analytics.sales_projection import Level
from src.integrations.marketplaces.rask_data import RaskError
from src.reports.assortment import collect_catalog, historical_article, latest
from src.reports.owners.base import ID
from src.reports.owners.discussion import TextFilter
from src.reports.owners.presentation import CHANNELS
from src.reports.owners.summary import OwnerReportView, ReportFactView, report_view
from src.reports.product_forecast import create_projection, get_projection
from src.reports.product_pdf import number

Channel = Literal[
    "retail", "online", "wholesale", "golden_apple", "wb", "ozon", "yandex"
]
Horizon = Literal[1, 4, 8, 13, 26]


async def product_facts(store, report_id, query, channel, level, horizon, action):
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
    if action == "history":
        if channel not in {"wb", "ozon", "yandex"} or not query or not query.strip():
            return OwnerReportView(
                notice="Для истории РАСК укажите точный артикул и одну площадку."
            )
        catalog = await historical_article(store, report, channel, query.strip())
    else:
        catalog = await latest(store, report.id)
    if action == "collect" or (not catalog and action == "predict"):
        catalog = await collect_catalog(store, report.id)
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
            notice="Товарный отчёт ещё не собран. Откройте раздел «Товары»."
        )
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
    if not rows:
        return OwnerReportView(notice="В товарном отчёте нет подходящих позиций.")
    facts = []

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
                notice="Уточните один канал и точный артикул или группу для прогноза."
            )
        row = rows[0]
        projection = await get_projection(store, catalog, row, level, horizon)
        if not projection and action == "predict":
            projection = await create_projection(
                store, report, catalog, row, level, horizon
            )
        if not projection:
            return OwnerReportView(
                notice="Нет сохранённого прогноза на указанный горизонт."
            )
        total = (
            number(sum(projection.predictions.values()))
            if projection.predictions
            else "—"
        )
        add(
            f"{projection.label[:100]} · прогноз с {projection.cutoff:%d.%m.%Y} на {horizon} нед. — {total} шт. История {len(projection.history)} недель. {projection.description()} {('Частичный товарный отчёт.' if row.channel in catalog.incomplete else '')}"
        )
        for day, value in sorted(projection.predictions.items())[:12]:
            add(
                f"{projection.label[:100]} · прогноз на неделю с {day:%d.%m.%Y} — {number(value)} шт."
            )
    else:
        for r in sorted(rows, key=lambda x: -x.revenue)[:10]:
            warning = (
                r.coverage + " "
                if r.coverage
                else "Неполная сверка. "
                if r.channel in catalog.incomplete
                else ""
            )
            add(
                f"{warning}{CHANNELS[r.channel]} · {r.label[:110]} · {r.article[:60]} · реализация {number(r.units)} шт., выручка {number(r.revenue)} ₽, возвраты {number(r.returned)} шт., себестоимость {number(r.cost)} ₽, маржа {number(r.margin)} ₽, операционная прибыль {number(r.profit)} ₽, остаток {number(r.stock)} шт."
            )
    return OwnerReportView(run=report_view(run, None).run, facts=tuple(facts))


def register_products(registry, store, *, active_report=None):
    """Зарегистрировать общий для MCP и чата инструмент чтения и сбора по запросу."""

    async def analyze_products(
        action: Literal["read", "collect", "forecast", "predict", "history"] = "read",
        report_id: ID | None = None,
        query: TextFilter | None = None,
        channel: Channel | None = None,
        level: Level = "product",
        horizon: Horizon = 4,
    ) -> OwnerReportView:
        """Показать товары, продажи и прогноз к рабочей сводке. Без ID используется сводка этого диалога.

        read читает до 10 товаров по выручке, forecast читает готовый прогноз без сети.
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
            horizon: 1, 4 (по умолчанию), 8, 13 или 26 недель с понедельника после последней полной недели отчёта по Москве.
            action: read (по умолчанию), collect, history, forecast или predict. Загрузка может занять несколько минут.

        Returns:
            run с ID и датами, facts с выручкой в ₽, продажами в штуках и ссылкой
            на снимок. При неполной сверке укажи это ограничение. При отсутствии
            сопоставления или данных верни пояснение из notice.
        """
        try:
            if not (report_id or active_report):
                return OwnerReportView(notice="Уточните период для анализа товаров.")
            return await product_facts(
                store,
                report_id or active_report,
                query,
                channel,
                level,
                horizon,
                action,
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
