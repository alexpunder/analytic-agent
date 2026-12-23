"""Экран сохранённого отчёта руководителя и управление его ревизиями."""

import asyncio
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import streamlit as st

from src.agent.runtime import AgentRuntime
from src.agent.yandex import YandexSettings
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.marketplaces.rask_live import LiveRask, RaskError
from src.integrations.onec.odata import ODataSettings, read_odata_receipt_probe
from src.reports.onec_odata import ODataReportStore, ODataWeekReport, ODataWeekReports
from src.reports.owners.constants import METRIC_SPECS, TIMEZONE, SectionId
from src.reports.owners.hybrid import (
    HybridWeekService,
    hybrid_archive,
    working_report_service,
)
from src.reports.owners.hybrid_sections import TIMESHEET_COMPARISON_METRICS
from src.reports.owners.inputs import MANUAL_BINDING
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    MarketplacesPayload,
    MethodologyPayload,
    MetricSeries,
    MonthlyOwnerReportRequest,
    MonthPeriod,
    OwnerReport,
    OwnerReportRequest,
    ProductionProductsPayload,
    ReportMetric,
    RetailPayload,
    SourceRef,
    SummaryPayload,
    calendar_start,
)
from src.reports.owners.pdf import report_pdf_filename
from src.reports.owners.pdf_exports import available_pdf_renderers, export_report_pdf
from src.reports.owners.presentation import (
    CHANNELS,
    DATA_STATES,
    ORIGINS,
    REPORT_QUERY_KEY,
    change_label,
    limitation_label,
    missing_reason,
)
from src.reports.owners.rask_source import rask_source_label
from src.reports.owners.smtp import SmtpSettings, deliver_working_report
from src.reports.owners.store import OwnerReportBusy, OwnerReportStore
from src.reports.wb import ChartPoint, ReportChart
from src.ui.charts import (
    exact_label,
    render_chart,
    render_metric,
    render_timeline,
    unit_label,
)
from src.ui.demand_forecast import open_report_forecast

PAGE = "Отчёты руководителя"
QUERY_KEY = REPORT_QUERY_KEY
PERIOD_LABELS = (
    "Текущая неделя",
    "Предыдущая неделя",
    "Та же ISO-неделя прошлого года",
)
MONTH_LABELS = ("Текущий месяц", "Предыдущий месяц", "Тот же месяц прошлого года")


def _label(metric: ReportMetric) -> str:
    if metric.dimension:
        return metric.dimension.label
    return CHANNELS.get(metric.channel, "")


def _point(metric: ReportMetric | None) -> str:
    if metric is None or metric.value is None:
        return "—"
    return f"{exact_label(metric.value)} {unit_label(metric.unit, metric.currency)}"


def _table(
    series: tuple[MetricSeries, ...], sources: dict[str, SourceRef] | None = None
) -> None:
    if not series:
        st.caption("Показатели недоступны.")
        return
    rows = [
        {
            "Разрез": _label(row.current),
            "Показатель": METRIC_SPECS[row.current.definition_id][0],
            "Текущая": _point(row.current),
            **(
                {
                    "Данные": ", ".join(
                        dict.fromkeys(
                            rask_source_label(sources[id_])
                            or ORIGINS[sources[id_].origin]
                            for id_ in row.current.source_refs
                        )
                    )
                    if row.current.value is not None
                    else "—"
                }
                if sources is not None
                else {}
            ),
            "Предыдущий период": _point(row.previous),
            "Изменение к предыдущему периоду": change_label(row.previous_change),
            "Год назад": _point(row.year_ago),
            "Изменение к прошлому году": change_label(row.year_ago_change),
            "Причина пропуска": missing_reason(row.current),
        }
        for row in series
    ]
    st.dataframe(rows, hide_index=True)


def _trend(series: MetricSeries, title: str, *, key: str) -> None:
    points = [
        ChartPoint(
            label=title, period=period, value=metric.value, exact=str(metric.value)
        )
        for period, metric in zip(
            (series.current.period.title, "Предыдущий период", "Год назад")
            if isinstance(series.current.period, MonthPeriod)
            else PERIOD_LABELS,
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
            label=_label(m),
            period=m.period.title
            if isinstance(m.period, MonthPeriod)
            else PERIOD_LABELS[0],
            value=m.value,
            exact=str(m.value),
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
        ("Сравнение с предыдущим периодом", "Сравнение с прошлым годом"),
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
    payload: SummaryPayload,
    economics: ChannelEconomicsPayload,
    *,
    key: str,
    sources: dict[str, SourceRef] | None = None,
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
            "Изменение к предыдущему периоду"
            if current and isinstance(current.period, MonthPeriod)
            else "Изменение к прошлой неделе",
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
        covered = next(
            (
                row.current
                for row in payload.series
                if row.current.definition_id == "covered_revenue"
            ),
            None,
        )
        shown = (
            covered
            if current and current.value is None and covered is not None
            else current
        )
        render_metric(
            "Выручка по доступным каналам"
            if shown is covered and covered is not None
            else "Общая выручка за период"
            if covered is not None
            else "Выручка выбранных каналов",
            shown.value if shown else None,
            unit_label(shown.unit, shown.currency) if shown else "",
        )
        if payload.total_channels:
            st.caption(
                "В итоге " + ", ".join(CHANNELS[c] for c in payload.total_channels)
            )
        if payload.missing_revenue_channels:
            st.caption(
                "В общей выручке пока отсутствуют "
                + ", ".join(CHANNELS[c] for c in payload.missing_revenue_channels)
            )

    for column, (label, change, coverage) in zip(columns, comparisons, strict=True):
        with column:
            st.metric(label, change_label(change))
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
                if (
                    sources is not None
                    and metric is not None
                    and metric.value is not None
                ):
                    st.caption(ORIGINS[sources[metric.source_refs[0]].origin])
                if series is not None and series.previous is not None:
                    reference = (
                        "К предыдущему периоду"
                        if isinstance(metric.period, MonthPeriod)
                        else "К прошлой неделе"
                    )
                    st.caption(f"{reference} {change_label(series.previous_change)}")
                if series is not None and series.year_ago is not None:
                    st.caption(
                        f"К прошлому году {change_label(series.year_ago_change)}"
                    )

    channel_series = tuple(
        series for series in by_channel.values() if series is not None
    )
    if sources is None:
        _breakdown(
            channel_series, "revenue", "Выручка по направлениям", key=f"{key}-channels"
        )
    else:
        for mode, title in (
            ("live", "Рабочие источники"),
            ("mock", "Тестовые источники"),
        ):
            group = tuple(
                series
                for series in channel_series
                if series.current.value is not None
                and sources[series.current.source_refs[0]].mode == mode
            )
            _breakdown(
                group,
                "revenue",
                f"Выручка по направлениям · {title}",
                key=f"{key}-{mode}",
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
    if isinstance(period, MonthPeriod) and period.partial:
        st.caption(
            f"{period.title} · неполный период. Данные за период по {period.end:%d.%m.%Y} включительно."
        )
    st.caption(
        f"Версия {report.revision} · {DATA_STATES[report.data_status]} · "
        f"создано {report.created_at.astimezone(ZoneInfo(TIMEZONE)):%d.%m.%Y %H:%M} (Москва)"
    )
    if report.revenue_trend:
        series = {
            CHANNELS[k]: values
            for k, values in report.revenue_trend.items()
            if len(values) > 1
        }
        if series:
            monthly = isinstance(period, MonthPeriod) and period.kind != "month"
            st.caption(
                "Выручка по месяцам, ₽ · 1С по товарным строкам, РАСК по отчётным периодам"
                if monthly
                else "Выручка по дням, ₽ · 1С по товарным строкам. Данные РАСК из отчёта «Общий» могут отличаться от итогов"
            )
            render_timeline(
                series, key=f"sales-{report.id}", unit="₽", step=0 if monthly else 1
            )
    if report.context.mode == "hybrid":
        renderers = available_pdf_renderers()
        for renderer in renderers:
            suffix = {"reportlab": "ReportLab", "weasyprint": "WeasyPrint"}[renderer]
            label = (
                f"Скачать отчёт PDF · {suffix}"
                if len(renderers) > 1
                else "Скачать отчёт PDF"
            )
            st.download_button(
                label,
                data=lambda selected=renderer: export_report_pdf(
                    report, renderer=selected
                ),
                file_name=report_pdf_filename(report),
                mime="application/pdf",
                on_click="ignore",
            )
    else:
        st.warning(
            "Демонстрационные показатели. Пропуски в данных отображаются как «—»."
        )
    economics = next(
        s.payload for s in report.sections if s.id == SectionId.CHANNEL_ECONOMICS
    )
    tabs = st.tabs([section.title for section in report.sections])
    source_by_id = {source.id: source for source in report.sources}
    hybrid_sources = source_by_id if report.context.mode == "hybrid" else None
    for section, tab in zip(report.sections, tabs, strict=True):
        with tab:
            payload = section.payload
            key = f"owners-{report.id}-{section.id}"
            if isinstance(payload, MethodologyPayload):
                _sources(report, payload)
                continue
            st.caption(DATA_STATES[section.data_status])
            if report.context.mode == "hybrid":
                current = [
                    source_by_id[id_]
                    for id_ in section.source_refs
                    if (span := source_by_id[id_].period) and span.start == period.start
                ]
                if current:
                    captions = (
                        rask_source_label(source)
                        or f"{source.binding_key} · {ORIGINS[source.origin]}"
                        for source in current
                    )
                    st.caption(" · ".join(captions))
            if isinstance(payload, SummaryPayload):
                _render_summary(
                    payload,
                    economics,
                    key=key,
                    sources=hybrid_sources,
                )
                if payload.stock_at:
                    with st.expander(
                        "Физические остатки выбранных товаров", expanded=True
                    ):
                        st.caption(
                            f"На {payload.stock_at:%d.%m.%Y} 00:00 МСК, по организациям и складам профиля"
                        )
                        _table(
                            tuple(
                                series
                                for item in payload.stock_items
                                for series in item.series
                            ),
                            hybrid_sources,
                        )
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
                reconciliation = tuple(
                    series
                    for row in payload.areas
                    for series in row.series
                    if series.current.definition_id in TIMESHEET_COMPARISON_METRICS
                    and series.current.value is not None
                )
                if reconciliation:
                    with st.expander(
                        "Расхождения табеля с контрольным отчётом", expanded=True
                    ):
                        st.caption(
                            "Показатели производства рассчитаны по предоставленному табелю."
                        )
                        _table(reconciliation, hybrid_sources)
                for title, rows, metric in (
                    ("Участки производства", payload.areas, "output_units"),
                    (
                        "Топ товаров розницы и интернет-магазина",
                        payload.retail_online_top,
                        "revenue",
                    ),
                ):
                    with st.expander(title):
                        series = tuple(
                            s
                            for row in rows
                            for s in row.series
                            if s.current.definition_id
                            not in TIMESHEET_COMPARISON_METRICS
                        )
                        _table(series)
                        _breakdown(series, metric, title, key=f"{key}-{metric}")
            else:
                series = tuple(s for row in payload.rows for s in row.series)
                _table(series, hybrid_sources)
                _breakdown(series, "revenue", "Выручка по каналам", key=key)
                if isinstance(payload, ChannelEconomicsPayload):
                    _breakdown(
                        series,
                        "gross_margin",
                        "Валовая маржа по каналам",
                        key=f"{key}-margin",
                    )
                    if payload.cost_audit:
                        with st.expander("Покрытие себестоимости по SKU"):
                            st.dataframe(
                                [
                                    {
                                        "Канал": CHANNELS[audit.channel],
                                        "Выручка оценённых строк, ₽": exact_label(
                                            audit.known_revenue
                                        ),
                                        "SKU без оценки": audit.uncovered_count,
                                        "Причина": limitation_label(audit.reason or ""),
                                    }
                                    for audit in payload.cost_audit
                                ],
                                hide_index=True,
                            )
                            gaps = [
                                {
                                    "Канал": CHANNELS[audit.channel],
                                    "Позиция": gap.label,
                                    "ID SKU": gap.sku,
                                    "Себестоимость": gap.reason
                                    or "Нет данных для оценки",
                                    "Нетто-выручка, ₽": exact_label(gap.revenue),
                                }
                                for audit in payload.cost_audit
                                for gap in audit.gaps
                            ]
                            if gaps:
                                st.caption(
                                    f"Период {period.start:%d.%m.%Y}–{period.end:%d.%m.%Y}. "
                                    "До 100 позиций с наибольшей суммой по каждому каналу."
                                )
                                st.dataframe(gaps, hide_index=True)
                if isinstance(payload, MarketplacesPayload):
                    st.caption(
                        "Реализация к заказам сопоставляет два потока за один период. "
                        "Заказы могут выкупаться позже."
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
                            _table(payload.expense_series, hybrid_sources)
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


def discuss_owner_report(report_id: str) -> None:
    """Запросить новый диалог с привязкой к открытому снимку."""
    st.session_state["requested_section"] = "Чат"
    st.session_state["requested_report_discussion"] = report_id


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


def _hybrid_service(
    runtime: AgentRuntime, archive: OwnerReportStore
) -> HybridWeekService:
    return working_report_service(
        runtime.settings, archive, database=runtime.memory.database
    )


def _connections(settings):
    with st.expander("Проверить источники и настройки"):
        st.caption(
            "Параметры находятся в .env в папке приложения. Проверка не расходует токены и не отправляет писем."
        )
        if not st.button("Проверить подключения"):
            return
        try:
            markets = MarketplaceSettings()
            if markets.rask_mode == "live":

                async def check():
                    async with LiveRask(markets.rask_api_key) as api:
                        return await api.sellers()

                sellers = asyncio.run(check())
                st.success("РАСК · " + ", ".join(CHANNELS[c] for c in sellers))
            else:
                st.info(
                    f"РАСК · {markets.rask_mode}. Для API задайте RASK_MODE=live и RASK_API_KEY."
                )
        except RaskError as exc:
            st.warning(str(exc))
        except ValueError:
            st.warning("Проверьте параметры RASK_MODE и RASK_API_KEY.")
        try:
            if not settings.enabled:
                st.warning("1С выключена в ONEC_ODATA_ENABLED.")
            elif settings.pilot_day:
                probe = asyncio.run(
                    read_odata_receipt_probe(settings, settings.pilot_day)
                )
                if probe.status == "complete":
                    st.success(f"1С · проверено чтение чеков за {probe.day:%d.%m.%Y}.")
                else:
                    st.warning(
                        f"1С · неполный ответ за {probe.day:%d.%m.%Y}. Проверьте дату и права чтения."
                    )
            else:
                settings.endpoint()
                st.info(
                    "1С настроена. Для проверки чтения задайте дату ONEC_ODATA_PILOT_DAY."
                )
        except (ValueError, OSError):
            st.warning("1С · проверьте адрес OData, учётную запись и дату проверки.")
        try:
            YandexSettings().credentials()
            st.caption("Qwen4 · ключ и каталог заданы.")
        except ValueError:
            st.warning(
                "Для чата задайте YANDEX_AISTUDIO_API_KEY и YANDEX_AISTUDIO_FOLDER_ID."
            )
        try:
            SmtpSettings()
            st.caption("SMTP · параметры заполнены.")
        except ValueError:
            st.caption(
                "Отправка PDF выключена. Заполните SMTP_HOSTNAME, SMTP_LOGIN, SMTP_API_KEY и SMTP_FROM."
            )


def _mail_pdf(archive, report_id):
    with st.expander("Отправить сводку в PDF"):
        with st.form(f"working_email_{report_id}"):
            recipient = st.text_input("Получатель", max_chars=254)
            send = st.form_submit_button("Отправить PDF по почте")
        if not send:
            return
        try:
            result = asyncio.run(
                deliver_working_report(archive, report_id, SmtpSettings(), recipient)
            )
        except (ValueError, sqlite3.Error, OSError, RuntimeError):
            st.warning(
                "Проверьте настройки SMTP, адрес и доступность PDF. Для смены адресата после отправки нужна новая версия."
            )
            return
        if result.status == "sent":
            st.success(
                "Письмо принято почтовым сервером. Повторная отправка этой версии исключена."
            )
        else:
            st.warning(
                {
                    "sending": "Письмо уже отправляется.",
                    "rejected": "Почтовый сервер отклонил письмо.",
                    "retry": "Соединение прервалось до отправки. Повторите попытку.",
                    "uncertain": "Статус доставки неизвестен. Проверьте почту до повторной отправки.",
                }[result.status]
            )


def _render_hybrid_create(runtime: AgentRuntime, archive: OwnerReportStore) -> None:
    recent = asyncio.run(archive.recent_ready())
    if recent:
        choices = {run.id: run for run in recent}
        selected = st.selectbox(
            "Последние отчёты",
            list(choices),
            format_func=lambda id_: (
                f"{choices[id_].period.start:%d.%m.%Y}–{choices[id_].period.end:%d.%m.%Y} · версия {choices[id_].revision}"
            ),
        )
        st.button(
            "Открыть архивный снимок", on_click=open_owner_report, args=(selected,)
        )
    today = datetime.now(ZoneInfo(TIMEZONE)).date()
    latest = today - timedelta(days=today.weekday() + 7)
    settings = ODataSettings()
    _connections(settings)
    choice = st.radio(
        "Период отчёта", ("Неделя", "Месяц", "Полугодие", "Год"), horizontal=True
    )
    monthly = choice != "Неделя"
    kind = {"Месяц": "month", "Полугодие": "half_year", "Год": "year"}.get(choice)
    if monthly:
        cutoff = min(
            settings.report_through or today - timedelta(days=1),
            today - timedelta(days=1),
        )
        through = st.date_input(
            "Учесть дни по дату включительно",
            value=cutoff,
            max_value=today - timedelta(days=1),
            key=f"through_{kind}",
        )
        start = calendar_start(through, kind)
        st.caption(f"С {start:%d.%m.%Y} по {through:%d.%m.%Y} включительно.")
    with st.form("hybrid_week_create"):
        if not monthly:
            start = st.date_input(
                "Начало закрытой недели",
                value=latest
                if settings.report_through or settings.report_from
                else settings.pilot_week_start or latest,
            )
        yoy = kind == "year" or st.checkbox("Включить годовое сравнение", value=True)
        create = st.form_submit_button(
            {
                "Месяц": "Собрать месячный отчёт",
                "Неделя": "Собрать недельный отчёт",
            }.get(choice, "Собрать отчёт")
        )
    if create:
        try:
            with st.spinner("Читаем разрешённые источники…"):
                progress = st.empty()
                service = _hybrid_service(runtime, archive)
                service.progress = progress.caption
                run = asyncio.run(
                    service.create(
                        MonthlyOwnerReportRequest(
                            kind=kind,
                            month_start=start,
                            through=through,
                            include_yoy=yoy,
                        )
                        if monthly
                        else OwnerReportRequest(week_start=start, include_yoy=yoy)
                    )
                )
        except RaskError as exc:
            st.warning(str(exc))
        except (ValueError, sqlite3.Error, OSError):
            st.warning("Проверьте даты отчёта и настройки подключённых источников.")
        else:
            st.query_params[QUERY_KEY] = run.id
            st.rerun()


def render_owner_reports(runtime: AgentRuntime) -> None:
    """Открыть свой снимок по ID, проверить состояние или явно обновить отчёт."""
    st.title(PAGE)
    service = runtime.owner_reports
    retail = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
    archive = hybrid_archive(
        runtime.settings.resolve_path(runtime.settings.owner_reports_db_path),
        runtime.memory.owner_id,
    )
    report_id = st.query_params.get(QUERY_KEY, "")
    with st.form("owner_report_open"):
        entered = st.text_input("ID отчёта", value=report_id, max_chars=100)
        submitted = st.form_submit_button("Открыть отчёт")
    if submitted and entered.strip() != report_id:
        st.query_params[QUERY_KEY] = entered.strip()
        st.rerun()
    if not report_id:
        _render_hybrid_create(runtime, archive)
        return
    status = asyncio.run(archive.status(report_id))
    if status is not None:
        if status.status != "ready":
            st.info(
                "Снимок ещё собирается."
                if status.status == "running"
                else "Сборка остановилась. Запустите тот же отчёт повторно."
            )
            if status.status == "running":
                st.button("Проверить состояние", key="weekly_report_poll")
            return
        report = asyncio.run(archive.get(report_id))
        if report is None:
            st.error("Готовый снимок недоступен.")
            return
        st.button(
            "Задать вопрос об отчёте", on_click=discuss_owner_report, args=(report_id,)
        )
        from src.ui.assortment import open_catalog

        st.button("Открыть товары", on_click=open_catalog, args=(report_id,))
        if not isinstance(report.context.periods.current, MonthPeriod):
            st.button(
                "Открыть прогноз спроса",
                on_click=open_report_forecast,
                args=(report_id,),
            )
        from src.reports.owners.hybrid_sections import HYBRID_VERSION

        rebuild = report.context.methodology_version != HYBRID_VERSION
        if rebuild:
            st.info(
                "Доступна новая методика сравнения. Старый снимок сохранится в архиве."
            )
        if st.button(
            "Собрать с годовым сравнением" if rebuild else "Обновить отчёт",
            key="hybrid_refresh",
        ):
            try:
                with st.spinner("Собирается следующая версия…"):
                    updated = asyncio.run(
                        _hybrid_service(runtime, archive).create(
                            report.context.request.model_copy(
                                update={"include_yoy": True}
                            )
                            if rebuild
                            else report.context.request,
                            refresh_id=None if rebuild else report_id,
                        )
                    )
            except (ValueError, sqlite3.Error, OSError):
                st.warning("Обновление недоступно. Проверьте конфигурацию источников.")
            else:
                st.query_params[QUERY_KEY] = updated.id
                st.rerun()
        _mail_pdf(archive, report_id)
        render_owner_snapshot(report)
        return
    try:
        week = asyncio.run(retail.get(report_id))
        if week is not None:
            stores = asyncio.run(retail.get_store_evidence(report_id))
            st.button(
                "Задать вопрос об отчёте",
                on_click=discuss_owner_report,
                args=(report_id,),
            )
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
    st.button(
        "Задать вопрос об отчёте", on_click=discuss_owner_report, args=(report_id,)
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
