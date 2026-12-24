"""Экран товаров по сохранённой сводке."""

import asyncio
import sqlite3
from uuid import UUID

import streamlit as st

from src.integrations.marketplaces.rask_api import MARKET_IDS
from src.integrations.marketplaces.rask_data import RaskError
from src.integrations.onec.odata import ODataSettings
from src.integrations.onec.odata_products import barcode_matches
from src.reports.assortment import (
    abc,
    collect_catalog,
    historical_article,
    latest,
    seller_scope,
)
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.html import period_label
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.pdf_exports import weasyprint_executable
from src.reports.owners.presentation import CHANNELS
from src.reports.product_links import confirm, link_for, scope, suggestions
from src.reports.product_pdf import number, product_pdf
from src.ui.charts import render_timeline

PAGE = "Товары"


def open_catalog(report_id):
    st.session_state["catalog_report"] = report_id
    st.session_state["requested_section"] = PAGE


def table(rows, classes):
    return [
        {
            "Канал": CHANNELS[r.channel],
            "Товар": r.label,
            "Артикул": r.article,
            "Группа": r.group,
            "ABC": classes[r.uid],
            "Реализация, шт.": r.units,
            "Выручка, ₽": r.revenue,
            "Заказы": r.orders,
            "Возвраты": r.returned,
            "Цена, ₽": r.price,
            "Себестоимость, ₽": r.cost,
            "Маржа, ₽": r.margin,
            "Маржа, %": r.margin_percent,
            "Услуги, ₽": r.expenses,
            "Опер. прибыль, ₽": r.profit,
            "Остаток, шт.": r.stock,
        }
        for r in rows
    ]


def render_catalog(settings):
    st.title(PAGE)
    store = hybrid_archive(
        settings.resolve_path(settings.owner_reports_db_path), settings.owner_id
    )
    reports = {r.id: r for r in asyncio.run(store.recent_ready())}
    if not reports:
        st.info("Сначала соберите сводку в разделе «Отчёты руководителя».")
        return
    selected = st.session_state.pop("catalog_report", None)
    if selected:
        if (
            selected not in reports
            and (run := asyncio.run(store.status(selected)))
            and run.status == "ready"
        ):
            reports[selected] = run
        if selected in reports:
            st.session_state["assortment_id"] = selected
    report_id = st.selectbox(
        "Период и версия сводки",
        list(reports),
        format_func=lambda id_: (
            f"{period_label(reports[id_].period)} · версия {reports[id_].revision} · {id_[:8]}"
        ),
        key="assortment_id",
    )
    report = asyncio.run(store.get(report_id))
    catalog = asyncio.run(latest(store, report_id))
    if st.button(
        "Обновить товары" if catalog else "Собрать товарный отчёт", type="primary"
    ):
        progress = st.empty()
        try:
            catalog = asyncio.run(
                collect_catalog(store, report_id, progress=progress.caption)
            )
        except (ValueError, sqlite3.Error, OSError) as exc:
            st.warning(
                str(exc)
                if isinstance(exc, RaskError)
                else "Не удалось собрать товары. Проверьте подключения."
            )
        finally:
            progress.empty()
    markets = list(seller_scope(report))
    historical = markets and st.checkbox(
        "Найти артикул РАСК в истории по неделям", key=f"history-{report_id}"
    )
    if historical:
        st.caption(
            "Используйте этот поиск, когда в общем списке нет старых продаж. Карточка сохраняется отдельно от ассортимента."
        )
        channel = st.selectbox("Площадка", markets, format_func=CHANNELS.get)
        key = f"history-{report_id}-{channel}"
        article_card = asyncio.run(latest(store, report_id, "article", channel))
        try:
            if st.button("Загрузить справочник артикулов"):
                st.session_state[key] = asyncio.run(
                    historical_article(store, report, channel)
                )
            if key in st.session_state:
                choice = st.selectbox(
                    "Артикул из справочника", st.session_state[key], index=None
                )
                if choice and st.button("Получить историю артикула"):
                    article_card = asyncio.run(
                        historical_article(store, report, channel, choice)
                    )
        except (OSError, ValueError, sqlite3.Error) as exc:
            st.warning(
                str(exc) if isinstance(exc, RaskError) else "История недоступна."
            )
            return
        if not article_card:
            return
        catalog = article_card
        st.caption(f"Сохранённая карточка · {catalog.rows[0].article}")
    if not catalog:
        st.caption(
            "Строки 1С берутся из сводки. Детализация РАСК загружается по кнопке."
        )
        return
    for note in catalog.warnings:
        st.warning(note)
    if not catalog.rows:
        return
    st.caption(
        f"Снимок {catalog.captured:%d.%m.%Y %H:%M} UTC · {len(catalog.rows)} позиций по каналам. Себестоимость площадок по РАСК, прямых продаж по калькулятору."
    )
    query = st.text_input("Поиск по названию или артикулу").casefold().strip()
    channels = st.multiselect(
        "Каналы", sorted({r.channel for r in catalog.rows}), format_func=CHANNELS.get
    )
    groups = st.multiselect(
        "Товарные группы", sorted({r.group for r in catalog.rows if r.group})
    )
    rows = [
        r
        for r in catalog.rows
        if (not channels or r.channel in channels)
        and (not groups or r.group in groups)
        and query in (r.label + " " + r.article).casefold()
    ]
    classes = abc(rows) if not historical else {r.uid: "—" for r in rows}
    days = (
        report.context.periods.current.end - report.context.periods.current.start
    ).days + 1
    slow = st.checkbox("Запас более чем на 90 дней или нет продаж при наличии остатка")
    if slow:
        rows = [
            r
            for r in rows
            if r.channel not in catalog.incomplete
            and r.stock
            and r.stock > 0
            and r.units is not None
            and (r.units <= 0 or r.stock * days > 90 * r.units)
        ]
    selected_classes = st.multiselect("Класс ABC", ["A", "B", "C", "—"])
    if selected_classes:
        rows = [r for r in rows if classes[r.uid] in selected_classes]
    rows.sort(key=lambda r: -r.revenue)
    if not rows:
        st.info("Нет товаров по выбранным условиям.")
        return
    st.caption(
        "ABC по положительной выручке отфильтрованного ассортимента · A до 80%, B до 95%, C остальные. Оценка запаса по средним продажам за выбранный период."
    )
    st.dataframe(table(rows, classes), hide_index=True)
    by_id = {r.uid: r for r in rows}
    uid = st.selectbox(
        "Карточка товара",
        list(by_id),
        format_func=lambda key: (
            f"{by_id[key].label} · {by_id[key].article} · {CHANNELS[by_id[key].channel]}"
        ),
    )
    row = by_id[uid]
    cols = st.columns(3)
    for col, name, value in zip(
        cols,
        ("Выручка, ₽", "Продажи, шт.", "Валовая маржа, ₽"),
        (row.revenue, row.units, row.margin),
        strict=True,
    ):
        col.metric(name, number(value))
    st.caption(f"{CHANNELS[row.channel]} · {row.group} · {row.article or row.key}")
    if row.intervals:
        st.dataframe(
            [
                {
                    "Период": f"{a:%d.%m.%Y} – {b:%d.%m.%Y}",
                    "Выручка, ₽": number(rev),
                    "Продажи, шт.": number(qty),
                }
                for a, (b, rev, qty) in sorted(row.intervals.items())
            ],
            hide_index=True,
        )
    if row.daily:
        st.caption("Динамика выручки по доступным датам, ₽")
        render_timeline({"Выручка": row.daily}, key=f"item-{row.uid}", unit="₽")
    if row.channel not in MARKET_IDS or row.article:
        with st.expander("Сопоставление с 1С"):
            render_link(
                store,
                report,
                (asyncio.run(latest(store, report_id)) or catalog)
                if historical
                else catalog,
                row,
            )
    forecast = render_forecast(store, report, catalog, row)
    if (
        settings.production_planning_enabled
        and forecast
        and forecast.level == "product"
        and forecast.predictions
    ):
        render_planning(settings, store, report, catalog, row, forecast)
    if weasyprint_executable():
        st.download_button(
            "Карточка PDF",
            data=lambda: product_pdf(
                report,
                catalog,
                [row],
                forecast if forecast and forecast.level == "product" else None,
                classes=classes,
            ),
            file_name="product.pdf",
            mime="application/pdf",
            on_click="ignore",
        )
        st.download_button(
            "Выборка PDF",
            data=lambda: product_pdf(report, catalog, rows, classes=classes),
            file_name="products.pdf",
            mime="application/pdf",
            on_click="ignore",
        )
    else:
        st.info("Для PDF укажите AGENT_WEASYPRINT_EXE или используйте Windows-сборку.")


def render_link(store, report, catalog, row, *, prefix=""):
    link = asyncio.run(link_for(store, report, row))
    if link:
        st.caption(f"Подтверждено · {link.label} · {link.evidence}")
    items = {
        r.key: r
        for r in catalog.rows
        if r.channel not in MARKET_IDS
        and (row.channel in MARKET_IDS or r.key == row.key)
    }
    if not items:
        st.info("В сводке нет доступной номенклатуры 1С.")
        return
    key = f"{prefix}barcode_{catalog.id}_{row.uid}"
    barcode = st.text_input("Штрихкод упаковки", max_chars=14, key=key)
    if barcode and st.button("Найти по штрихкоду", key=key + "-lookup"):
        try:
            settings = ODataSettings()
            if odata_report_scope_key(settings) != scope(report):
                raise ValueError
            st.session_state["barcode_matches"] = (
                key,
                barcode,
                asyncio.run(barcode_matches(settings, barcode)),
            )
        except (ValueError, KeyError, TypeError):
            st.session_state.pop("barcode_matches", None)
            st.warning("Не удалось проверить штрихкод в 1С.")
    data = st.session_state.get("barcode_matches")
    found = data[2] if data and data[:2] == (key, barcode) else []
    matches = suggestions(catalog, row, {item for item, _ in found})
    if data and data[:2] == (key, barcode):
        st.caption(f"Совпадений штрихкода в 1С · {len(found)}")
    if len(matches) > 1:
        st.warning("Несколько совпадений. Выберите номенклатуру вручную.")
    options = sorted(items, key=lambda k: (k not in matches, items[k].label))
    chosen = st.selectbox(
        "Номенклатура 1С",
        options,
        index=None,
        format_func=lambda k: (
            f"{matches.get(k, '')} · {items[k].label} · {items[k].article} · {k[:8]}"
        ),
        key=f"{prefix}item_{catalog.id}_{row.uid}",
    )
    if chosen:
        variants = {v for item, v in found if item == chosen}
        variant = st.text_input(
            "ID характеристики 1С, если она используется",
            value=str(next(iter(variants))) if len(variants) == 1 else "",
            key=f"{prefix}variant_{row.uid}_{chosen}_{barcode}",
        )
        st.caption(
            "Подтверждайте только совпадение товара, характеристики и единицы 1 шт. Упаковки с иной кратностью исключаются."
        )
        if st.button("Подтвердить соответствие 1 к 1", key=key + "-confirm"):
            try:
                asyncio.run(
                    confirm(
                        store,
                        report,
                        row,
                        items[chosen],
                        UUID(variant) if variant else UUID(int=0),
                        matches.get(chosen, "ручная проверка"),
                    )
                )
                st.success("Соответствие сохранено локально.")
            except ValueError:
                st.warning("Проверьте ID характеристики и товар.")


def render_forecast(store, report, catalog, row):

    from src.analytics.sales_projection import HORIZONS, NAMES
    from src.reports.product_forecast import (
        compare_actuals,
        create_projection,
        get_projection,
    )

    st.subheader("Прогноз продаж")
    levels = {"product": "Товар", "group": "Группа", "channel": "Канал"}
    if not row.group:
        levels.pop("group")
    if row.channel in MARKET_IDS and not row.article:
        levels.pop("product")
    level = st.radio(
        "Детализация", list(levels), format_func=levels.get, horizontal=True
    )
    horizon = st.selectbox("Горизонт в неделях", HORIZONS, index=1)
    projection = asyncio.run(get_projection(store, catalog, row, level, horizon))
    progress = st.empty()
    try:
        if st.button(
            "Обновить прогноз и историю" if projection else "Рассчитать прогноз"
        ):
            progress.caption("Собираем закрытые недели до конца выбранного периода…")
            projection = asyncio.run(
                create_projection(
                    store,
                    report,
                    catalog,
                    row,
                    level,
                    horizon,
                    progress=progress.caption,
                    refresh=bool(projection),
                )
            )
        if not projection:
            st.caption(
                "Используем до 104 полных недель. Спрос при отсутствии товара неизвестен."
            )
            return None
        st.write(projection.label)
        st.caption(
            f"С {projection.cutoff:%d.%m.%Y} · {len(projection.history)} недель истории · реализация за вычетом возвратов, шт."
        )
        st.write(projection.description())
        for issue in projection.issues:
            st.caption(issue)
        if projection.predictions and st.button("Сверить с фактическими продажами"):
            st.session_state["actual_" + projection.id] = asyncio.run(
                compare_actuals(store, report, row, projection, progress.caption)
            )
        actual = st.session_state.get("actual_" + projection.id)
        if actual == {}:
            st.info("Нет подтверждённых фактических продаж за прогнозные недели.")
        if projection.history:
            render_timeline(
                {
                    "Продажи": projection.history,
                    "Прогноз": projection.predictions,
                    "Факт": actual or {},
                },
                key=f"projection-{projection.id}",
                unit="шт.",
                step=7,
            )
        if projection.predictions:
            st.dataframe(
                [
                    {
                        "Начало недели": d,
                        "Прогноз, шт.": v,
                        "Факт": (actual or {}).get(d),
                        "Ошибка, шт.": v - actual[d]
                        if actual and d in actual
                        else None,
                    }
                    for d, v in sorted(projection.predictions.items())
                ],
                hide_index=True,
            )
        if projection.scores:
            with st.expander("Сравнение методов на прошедших неделях"):
                st.dataframe(
                    [
                        {
                            "Метод": NAMES[s.method],
                            "MAE, шт.": s.mae,
                            "WAPE, %": s.wape,
                            "Смещение, шт.": s.bias,
                            "Окон": s.folds,
                            "Недель": s.count,
                        }
                        for s in projection.scores
                    ],
                    hide_index=True,
                )
        st.caption(
            "Ретроспектива по датам продаж. Пропуски не считаются нулями. Факт при дефиците может занижать спрос."
        )
        return projection
    except (ValueError, OSError, sqlite3.Error) as exc:
        st.warning(
            str(exc)
            if isinstance(exc, RaskError)
            else "Не удалось проверить историю продаж."
        )
        return None
    finally:
        progress.empty()


def render_planning(settings, store, report, catalog, row, forecast):
    from src.reports.product_planning import create_product_plan
    from src.ui.production_plan import PAGE as PLAN_PAGE

    if row.channel in catalog.incomplete or (
        row.channel in MARKET_IDS and not row.article
    ):
        st.caption("План недоступен до сверки товарного отчёта.")
        return
    if not asyncio.run(link_for(store, report, row)):
        st.caption(
            "Для проекта выпуска подтвердите товар в блоке «Сопоставление с 1С»."
        )
        return
    key = f"bundle_{catalog.id}_{forecast.horizon}"
    options = {x.uid: x for x in catalog.rows}
    if st.button("Добавить прогноз в расчёт выпуска"):
        st.session_state[key] = list(
            dict.fromkeys([*st.session_state.get(key, []), row.uid])
        )
    if not st.session_state.get(key):
        return
    chosen = st.multiselect(
        "План по выбранным каналам и товарам",
        st.session_state[key],
        default=st.session_state[key],
        format_func=lambda x: f"{CHANNELS[options[x].channel]} · {options[x].label}",
    )
    if chosen and st.button("Пересчитать выпуск и сырьё"):
        try:
            with st.spinner("Сверяем спецификации, остатки и поступления 1С…"):
                saved = asyncio.run(
                    create_product_plan(
                        settings,
                        store,
                        report,
                        catalog,
                        [options[k] for k in chosen],
                        forecast.horizon,
                    )
                )
        except (ValueError, OSError, sqlite3.Error) as exc:
            st.warning(
                str(exc)
                if type(exc) is ValueError
                else "Проверьте источник 1С и профиль выпуска."
            )
        else:
            st.session_state["open_production_plan"] = saved.plan.id
            st.session_state["requested_section"] = PLAN_PAGE
            st.rerun()


def render_product_action(settings, report_id, action, key):
    from src.tools.products import selected_products

    store = hybrid_archive(
        settings.resolve_path(settings.owner_reports_db_path), settings.owner_id
    )
    try:
        report, catalog, rows = asyncio.run(selected_products(store, report_id, action))
        if action["kind"] == "match":
            with st.expander("Сопоставить с номенклатурой 1С"):
                render_link(store, report, catalog, rows[0], prefix=key)
        elif weasyprint_executable():
            st.download_button(
                "Товарный PDF",
                data=lambda: product_pdf(report, catalog, rows),
                file_name="products.pdf",
                mime="application/pdf",
                on_click="ignore",
                key=key,
            )
        else:
            st.warning("Для товарного PDF нужен установленный компонент WeasyPrint.")
    except (ValueError, OSError, sqlite3.Error):
        st.warning("Не удалось открыть выбранную версию каталога.")
