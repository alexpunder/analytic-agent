"""Экран сохранённого отчёта руководителя и управление его ревизиями."""

import asyncio
import sqlite3
from datetime import timedelta
from zoneinfo import ZoneInfo

import streamlit as st

from src.agent.runtime import AgentRuntime
from src.reports.onec_odata import ODataReportStore, ODataWeekReport, ODataWeekReports
from src.reports.owners.constants import METRIC_SPECS, TIMEZONE, ChannelId, SectionId
from src.reports.owners.inputs import MANUAL_BINDING
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    MarketplacesPayload,
    MethodologyPayload,
    MetricSeries,
    OwnerReport,
    ProductionProductsPayload,
    ReportMetric,
    RetailPayload,
    SummaryPayload,
)
from src.reports.owners.store import OwnerReportBusy
from src.reports.wb import ChartPoint, ReportChart
from src.ui.charts import exact_label, render_chart, render_metric, unit_label

PAGE = "Отчёты руководителя"
QUERY_KEY = "owner_report"
CHANNELS = {
    ChannelId.RETAIL: "Розница",
    ChannelId.ONLINE: "Интернет-магазин",
    ChannelId.WHOLESALE: "Опт",
    ChannelId.GOLDEN_APPLE: "Золотое яблоко",
    ChannelId.WB: "Wildberries",
    ChannelId.OZON: "Ozon",
    ChannelId.YANDEX: "Яндекс Маркет",
    ChannelId.LAMODA: "Ламода",
}
DATA_STATES = {
    "complete": "Данные доступны",
    "partial": "Данные частичные",
    "unavailable": "Данные недоступны",
}
ORIGINS = {
    "computed_from_mock": "Расчёт на демонстрационных данных",
    "synthetic_stub": "Синтетический вход",
    "unavailable": "Источник недоступен",
    "computed_from_live": "Расчёт по рабочим данным",
}
PERIOD_LABELS = (
    "Текущая неделя",
    "Предыдущая неделя",
    "Та же ISO-неделя прошлого года",
)


def _label(metric: ReportMetric) -> str:
    if metric.dimension:
        return metric.dimension.label
    return CHANNELS.get(metric.channel, "")


def _point(metric: ReportMetric | None) -> str:
    if metric is None or metric.value is None:
        return "—"
    return f"{exact_label(metric.value)} {unit_label(metric.unit, metric.currency)}"


def _change(change) -> str:
    if change is None or change.absolute is None:
        return "—"
    percent = (
        exact_label(change.percent) + " %"
        if change.percent is not None
        else "процент недоступен"
    )
    return f"{exact_label(change.absolute)} ({percent})"


def _table(series: tuple[MetricSeries, ...]) -> None:
    if not series:
        st.caption("Показатели недоступны.")
        return
    rows = [
        {
            "Разрез": _label(row.current),
            "Показатель": METRIC_SPECS[row.current.definition_id][0],
            "Текущая": _point(row.current),
            "Предыдущая": _point(row.previous),
            "Изменение к предыдущей": _change(row.previous_change),
            "Год назад": _point(row.year_ago),
            "Изменение к прошлому году": _change(row.year_ago_change),
            "Причина пропуска": _missing_reason(row.current),
        }
        for row in series
    ]
    st.dataframe(rows, hide_index=True)


def _missing_reason(metric: ReportMetric) -> str:
    if metric.value is not None:
        return ""
    return {
        "source_missing": "Нет источника за этот период",
        "source_not_complete": "Источник загружен частично или недоступен",
        "metric_missing": "Источник не предоставил этот показатель",
        "zero_denominator": "Нулевая база для расчёта",
        "negative_units": "Отрицательное количество после возвратов",
        "incompatible_definition": "Определение показателя не совпадает с методикой",
        "manual_realization_missing": "Нет строк реализации из ручного файла за эту неделю",
        "cost_card_missing": "Для SKU нет действующей карточки калькулятора",
        "cost_event_coverage_mismatch": "Строки себестоимости покрывают другой набор событий",
        "return_original_date_missing": "Нет даты исходной продажи для возврата",
        "manual_revenue_mismatch": "Сумма реализации в файле расходится со снимком",
        "manual_units_mismatch": "Количество в файле расходится со снимком",
        "profit_expenses_incomplete": "Нет полного реестра расходов площадки и налогов",
        "full_pnl_unavailable": "Нет согласованной базы для расчёта прибыли",
    }.get(metric.reason, "См. ограничения раздела")


def _trend(series: MetricSeries, title: str, *, key: str) -> None:
    points = [
        ChartPoint(
            label=title, period=period, value=metric.value, exact=str(metric.value)
        )
        for period, metric in zip(
            PERIOD_LABELS,
            (series.current, series.previous, series.year_ago),
            strict=True,
        )
        if metric is not None and metric.value is not None
    ]
    if points:
        metric = series.current
        render_chart(
            ReportChart(
                title=title, unit=metric.unit, currency=metric.currency, points=points
            ),
            key=key,
        )


def _breakdown(
    series: tuple[MetricSeries, ...], metric_key: str, title: str, *, key: str
) -> None:
    metrics = [
        row.current
        for row in series
        if row.current.definition_id == metric_key and row.current.value is not None
    ]
    if not metrics or len({(m.unit, m.currency) for m in metrics}) != 1:
        return
    points = [
        ChartPoint(
            label=_label(m), period=PERIOD_LABELS[0], value=m.value, exact=str(m.value)
        )
        for m in metrics[:15]
    ]
    render_chart(
        ReportChart(
            title=title,
            unit=metrics[0].unit,
            currency=metrics[0].currency,
            points=points,
        ),
        key=key,
        horizontal=True,
    )


def _coverage(payload: SummaryPayload | RetailPayload, *, key: str) -> None:
    if isinstance(payload, SummaryPayload):
        labels = (payload.previous_channels, payload.year_ago_channels)
        coverage = tuple(tuple(CHANNELS[c] for c in group) for group in labels)
    else:
        stores = {row.entity.id: row.entity.label for row in payload.stores}
        coverage = (
            tuple(stores[id_] for id_ in payload.comparable_previous_ids),
            tuple(stores[id_] for id_ in payload.comparable_store_ids),
        )
    for label, series, members in zip(
        ("Сравнение с предыдущей неделей", "Сравнение с прошлым годом"),
        (payload.comparable_previous, payload.comparable_year_ago),
        coverage,
        strict=True,
    ):
        if not series:
            continue
        with st.expander(label):
            st.text(
                "Сопоставимый состав: "
                + (", ".join(members) if members else "недоступен")
            )
            _table(series)
            revenue = next(
                (s for s in series if s.current.definition_id == "revenue"), None
            )
            if revenue:
                _trend(revenue, label, key=f"{key}-{revenue.current.id}")


def _render_summary(
    payload: SummaryPayload, economics: ChannelEconomicsPayload, *, key: str
) -> None:
    current = next(
        (
            row.current
            for row in payload.series
            if row.current.definition_id == "revenue"
        ),
        None,
    )
    comparisons = []
    for label, series, coverage, is_year in (
        (
            "Изменение к прошлой неделе",
            payload.comparable_previous,
            payload.previous_channels,
            False,
        ),
        (
            "Изменение к прошлому году",
            payload.comparable_year_ago,
            payload.year_ago_channels,
            True,
        ),
    ):
        for row in series:
            if row.current.definition_id == "revenue":
                change = row.year_ago_change if is_year else row.previous_change
                comparisons.append((label, change, coverage))
                break

    total, *columns = st.columns(1 + len(comparisons))
    with total:
        render_metric(
            "Выручка выбранных каналов",
            current.value if current else None,
            unit_label(current.unit, current.currency) if current else "",
        )
        if payload.total_channels:
            st.caption(
                "В итоге " + ", ".join(CHANNELS[c] for c in payload.total_channels)
            )

    for column, (label, change, coverage) in zip(columns, comparisons, strict=True):
        with column:
            st.metric(label, _change(change))
            if coverage:
                st.caption("Сравниваем " + ", ".join(CHANNELS[c] for c in coverage))

    by_channel = {
        row.channel: next(
            (s for s in row.series if s.current.definition_id == "revenue"), None
        )
        for row in economics.rows
    }
    channels = tuple(by_channel)
    for start in range(0, len(channels), 3):
        for column, channel in zip(
            st.columns(3), channels[start : start + 3], strict=False
        ):
            with column:
                series = by_channel[channel]
                metric = series.current if series else None
                unit = unit_label(metric.unit, metric.currency) if metric else ""
                render_metric(CHANNELS[channel], metric.value if metric else None, unit)
                if series is not None and series.previous is not None:
                    st.caption(f"К прошлой неделе {_change(series.previous_change)}")
                if series is not None and series.year_ago is not None:
                    st.caption(f"К прошлому году {_change(series.year_ago_change)}")

    _breakdown(
        tuple(series for series in by_channel.values() if series is not None),
        "revenue",
        "Выручка по направлениям",
        key=f"{key}-channels",
    )
    with st.expander("Показатели выбранных каналов"):
        _table(payload.series)
    _coverage(payload, key=key)


def _sources(report: OwnerReport, payload: MethodologyPayload) -> None:
    st.caption(
        f"Методика {report.context.methodology_version} · "
        f"шаблон {report.context.layout_version} · схема {report.context.schema_version}"
    )
    for reason in payload.exclusions:
        st.text(reason)
    st.dataframe(
        [
            {
                "Источник": s.binding_key,
                "Кабинет или база": s.scope_id,
                "Период": f"{s.period.start} — {s.period.end}"
                if s.period
                else "Справочник",
                "Получено (Москва)": s.retrieved_at.astimezone(
                    ZoneInfo(TIMEZONE)
                ).strftime("%d.%m.%Y %H:%M"),
                "Происхождение": ORIGINS[s.origin],
                "Полнота": DATA_STATES[s.data_status],
                "Версия методики": s.methodology_version,
                "Версия адаптера": s.adapter_version,
                "ID источника": s.id,
                "ID снимка": s.snapshot_id,
                "Ограничения": "; ".join(s.limitations),
            }
            for s in report.sources
        ],
        hide_index=True,
    )


def render_owner_snapshot(report: OwnerReport) -> None:
    """Показать семь типизированных разделов готового снимка без I/O и пересчёта."""
    period = report.context.periods.current
    st.subheader(f"{period.start:%d.%m.%Y} — {period.end:%d.%m.%Y}")
    st.caption(
        f"Версия {report.revision} · {DATA_STATES[report.data_status]} · "
        f"создано {report.created_at.astimezone(ZoneInfo(TIMEZONE)):%d.%m.%Y %H:%M} (Москва)"
    )
    st.warning("Демонстрационные показатели. Пропуски в данных отображаются как «—».")
    economics = next(
        s.payload for s in report.sections if s.id == SectionId.CHANNEL_ECONOMICS
    )
    tabs = st.tabs([section.title for section in report.sections])
    for section, tab in zip(report.sections, tabs, strict=True):
        with tab:
            payload = section.payload
            key = f"owners-{report.id}-{section.id}"
            if isinstance(payload, MethodologyPayload):
                _sources(report, payload)
                continue
            st.caption(DATA_STATES[section.data_status])
            if isinstance(payload, SummaryPayload):
                _render_summary(payload, economics, key=key)
            elif isinstance(payload, RetailPayload):
                _table(payload.series)
                with st.expander("Показатели магазинов"):
                    stores = tuple(s for row in payload.stores for s in row.series)
                    _table(stores)
                    _breakdown(
                        stores, "revenue", "Выручка магазинов", key=f"{key}-stores"
                    )
                _coverage(payload, key=key)
            elif isinstance(payload, ProductionProductsPayload):
                _table(payload.series)
                for title, rows, metric in (
                    ("Участки производства", payload.areas, "output_units"),
                    (
                        "Топ товаров розницы и интернет-магазина",
                        payload.retail_online_top,
                        "revenue",
                    ),
                ):
                    with st.expander(title):
                        series = tuple(s for row in rows for s in row.series)
                        _table(series)
                        _breakdown(series, metric, title, key=f"{key}-{metric}")
            else:
                series = tuple(s for row in payload.rows for s in row.series)
                _table(series)
                _breakdown(series, "revenue", "Выручка по каналам", key=key)
                if isinstance(payload, ChannelEconomicsPayload):
                    _breakdown(
                        series,
                        "gross_margin",
                        "Валовая маржа по каналам",
                        key=f"{key}-margin",
                    )
                if isinstance(payload, MarketplacesPayload):
                    st.caption(
                        "Реализация к заказам сопоставляет два потока за одну неделю. "
                        "Заказы могут выкупаться в следующих неделях."
                    )
                    _breakdown(
                        series,
                        "orders_units",
                        "Заказы по площадкам",
                        key=f"{key}-orders",
                    )
                    _breakdown(
                        series,
                        "realized_units",
                        "Реализация по площадкам",
                        key=f"{key}-realized",
                    )
                    if payload.expense_series:
                        with st.expander("Диагностические расходы площадок"):
                            _table(payload.expense_series)
            if section.facts or section.limitations:
                with st.expander("Наблюдения и ограничения"):
                    for fact in section.facts:
                        st.text(fact.title)
                    for limitation in section.limitations:
                        st.text(limitation)


def open_owner_report(report_id: str) -> None:
    """Перейти из карточки или истории чата к тому же ID."""
    st.query_params[QUERY_KEY] = report_id
    st.session_state["requested_section"] = PAGE


def _render_working_retail(
    report: ODataWeekReport, stores: tuple[ODataReportStore, ...]
) -> None:
    audit = report.audit
    end = audit.week_end_exclusive - timedelta(days=1)
    st.subheader(f"Розница 1С · {audit.week_start:%d.%m.%Y} — {end:%d.%m.%Y}")
    st.caption(
        f"Рабочая УНФ · OData · {report.methodology_version} · "
        f"сбор {report.created_at.astimezone(ZoneInfo(TIMEZONE)):%d.%m.%Y %H:%M} (Москва)"
    )
    st.warning(
        "Частичный отчёт ЛПР. Доступна розница за выбранную неделю. "
        "Итоги компании, другие каналы, прибыль и сравнение год к году недоступны."
    )
    if not (candidate := audit.candidate):
        st.info("Сверка источника завершилась без доступных показателей розницы.")
        return
    drivers = report.drivers
    points = (
        ("Нетто-выручка", candidate.net_revenue, "₽"),
        ("Чеки продажи", candidate.sale_documents_with_included_lines, "чеки"),
        ("Средний чек", drivers.average_check if drivers else None, "₽/чек"),
        (
            "Товаров и услуг в чеке",
            drivers.items_per_check if drivers else None,
            "шт./чек",
        ),
    )
    for column, point in zip(st.columns(len(points)), points, strict=True):
        with column:
            render_metric(*point)
    if stores:
        rows = [
            {
                "Торговая точка": row.label or f"Точка {index}",
                "Нетто-выручка, ₽": exact_label(
                    row.candidate.net_revenue, min_places=2
                ),
                "Чеки продажи": row.candidate.sale_documents_with_included_lines,
                "Средний чек, ₽": exact_label(row.drivers.average_check, min_places=2)
                if row.drivers and row.drivers.average_check is not None
                else "—",
                "Товаров и услуг в чеке": exact_label(
                    row.drivers.items_per_check, min_places=2
                )
                if row.drivers and row.drivers.items_per_check is not None
                else "—",
            }
            for index, row in enumerate(stores, 1)
        ]
        st.dataframe(rows, hide_index=True)
    if previous := report.previous:
        st.subheader(f"К неделе с {previous.week_start:%d.%m.%Y}")
        rows = []
        for label, change, places in (
            ("Нетто-выручка, ₽", previous.net_revenue, 2),
            ("Чеки продажи", previous.sale_checks, 0),
            ("Средний чек, ₽", previous.average_check, 2),
            ("Товаров и услуг в чеке", previous.items_per_check, 2),
        ):
            rows.append(
                {
                    "Показатель": label,
                    "Предыдущая неделя": exact_label(change.previous, min_places=places)
                    if change
                    else "—",
                    "Изменение": exact_label(change.absolute, min_places=places)
                    if change
                    else "—",
                    "Изменение, %": exact_label(change.percent, min_places=2)
                    if change and change.percent is not None
                    else "—",
                }
            )
        st.dataframe(rows, hide_index=True)
        st.caption(f"Снимок сравнения {previous.report_id}")
    else:
        st.caption(
            "Для сравнения нужна сохранённая предыдущая неделя той же учётной записи 1С."
        )
    st.caption("Подарочные сертификаты исключены. Возвраты учтены по дате документа.")
    st.caption(f"Снимок {report.report_id}")


def render_owner_reports(runtime: AgentRuntime) -> None:
    """Открыть свой снимок по ID, проверить состояние или явно обновить отчёт."""
    st.title(PAGE)
    service = runtime.owner_reports
    retail = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
    report_id = st.query_params.get(QUERY_KEY, "")
    with st.form("owner_report_open"):
        entered = st.text_input("ID отчёта", value=report_id, max_chars=100)
        submitted = st.form_submit_button("Открыть отчёт")
    if submitted and entered.strip() != report_id:
        st.query_params[QUERY_KEY] = entered.strip()
        st.rerun()
    if not report_id:
        st.info(
            "Запустите недельный отчёт в блоке «Типовые задачи» чата или введите ID."
        )
        return
    try:
        week = asyncio.run(retail.get(report_id))
        if week is not None:
            stores = asyncio.run(retail.get_store_evidence(report_id))
            _render_working_retail(week, stores or ())
            return
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        st.warning("Архив рабочих отчётов 1С недоступен.")
    if service is None:
        st.warning("Отчёт с этим ID недоступен.")
        return
    status = asyncio.run(service.status(report_id))
    if status is None:
        st.warning("Отчёт с этим ID недоступен.")
        return
    if status.status == "running":
        st.info("Отчёт ещё собирается.")
        st.button("Проверить состояние", key="owner_report_poll")
        return
    if status.status == "failed":
        st.error("Сборка отчёта завершилась с ошибкой. Повторите запуск той же задачи.")
        return
    report = asyncio.run(service.get(report_id))
    if report is None:
        st.error("Готовый снимок недоступен.")
        return
    imported = any(b.key == MANUAL_BINDING for b in report.context.bindings)
    if imported:
        st.caption(
            "Чтобы заменить ручные входы, загрузите новый файл к исходному отчёту."
        )
    if st.button(
        "Обновить отчёт",
        disabled=imported or "create_owner_report" not in runtime.tools.names,
    ):
        try:
            with st.spinner("Собирается следующая версия…"):
                updated = asyncio.run(service.refresh(report_id))
        except (ValueError, OwnerReportBusy):
            st.warning("Обновление сейчас недоступно.")
        else:
            st.query_params[QUERY_KEY] = updated.id
            st.rerun()
    render_owner_snapshot(report)
