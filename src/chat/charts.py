"""Проекции для отображения берутся из архива, без запросов к модели."""

import logging
import re
from datetime import timedelta

from src.chat.messages import Chart, Highlight, Table
from src.chat.visuals import builders
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    MonthPeriod,
    SummaryPayload,
)
from src.reports.owners.presentation import CHANNELS


def forecast_chart(projection, actual=None):
    """Максимум 30 недель. Пропущенные значения сохраняются как null."""
    cutoff = projection.cutoff
    labels = [
        cutoff + timedelta(weeks=i)
        for i in range(projection.horizon - 30, projection.horizon)
    ]
    values = {}
    parts = [("Факт", projection.history), ("Прогноз", projection.predictions)]
    if getattr(projection, "preparation", None):
        labels = (
            sorted(projection.history)[-6:]
            + sorted(projection.preparation)
            + sorted(projection.predictions)
        )
        parts.append(("Подготовка", projection.preparation))
    if actual is not None:
        parts.append(
            (
                "Закрытый факт",
                {d: q for d, q in actual.items() if d in projection.predictions},
            )
        )
    for label, series in parts:
        values[label] = {
            d.isoformat(): str(series[d]) if d in series else None for d in labels
        }
    return Chart(
        title=projection.label,
        kind="line",
        caption=(
            "По неделям. Прогноз показан пунктиром. "
            + (projection.description() if getattr(projection, "method", None) else "")
            + (
                " Пробелы факта означают отсутствие подтверждённых данных."
                if actual is not None
                else ""
            )
        ).strip(),
        unit="шт.",
        series=values,
        forecast_label="Прогноз",
    )


def revenue_trend(report):
    period = report.context.periods.current
    if isinstance(period, MonthPeriod) and period.kind != "month":
        dates = [
            period.start.replace(month=i)
            for i in range(period.start.month, period.end.month + 1)
        ]
        title = "Выручка по месяцам"
    else:
        days = (period.end - period.start).days + 1
        dates = [period.end - timedelta(days=i) for i in reversed(range(min(30, days)))]
        title = "Выручка по дням" if days <= 30 else "Выручка за последние 30 дней"
    result = {}
    for channel, series in report.revenue_trend.items():
        if channel in CHANNELS and sum(series.get(d) is not None for d in dates) > 1:
            result[CHANNELS[channel]] = {
                d.isoformat(): str(series[d]) if series.get(d) is not None else None
                for d in dates
            }
    if result:
        return Chart(
            title=title,
            unit="₽",
            kind="line",
            series=result,
            caption="Только каналы с детализацией по датам.",
        )


def margin_chart(payload):
    """Тот же приоритет показателей, что у строки маржи в PDF."""
    values = {}
    marketplaces = []
    partial = False
    for row in payload.rows:
        if row.channel not in CHANNELS:
            continue
        label = CHANNELS[row.channel]
        points = {s.current.definition_id: s.current.value for s in row.series}
        for key in (
            "margin_percent",
            "rask_margin_percent",
            "margin_percent_covered_rows",
        ):
            if points.get(key) is None:
                continue
            if key == "rask_margin_percent":
                marketplaces.append(label)
            elif key == "margin_percent_covered_rows":
                label = "* " + label
                partial = True
            values[label] = str(points[key])
            break
    if not values:
        return None
    notes = []
    if partial:
        notes.append("* Только по строкам с оценённой себестоимостью.")
    if marketplaces:
        notes.append("По базе РАСК — " + ", ".join(marketplaces) + ".")
    return Chart(
        title="Маржа по каналам",
        unit="%",
        series={"Выбранный период": values},
        caption=" ".join(notes),
    )


def channel_chart(report, metric="revenue"):
    payload = next(
        (
            s.payload
            for s in report.sections
            if isinstance(s.payload, ChannelEconomicsPayload)
        ),
        None,
    )
    if not payload:
        return None
    if metric == "margin_percent":
        return margin_chart(payload)
    earlier, current = {}, {}
    for row in payload.rows:
        if row.channel not in CHANNELS:
            continue
        s = next((s for s in row.series if s.current.definition_id == metric), None)
        if not s or s.current.value is None:
            continue
        label = CHANNELS[row.channel]
        current[label] = str(s.current.value)
        earlier[label] = (
            str(s.previous.value)
            if (
                s.previous_change
                and s.previous_change.absolute is not None
                and s.previous
                and s.previous.value is not None
            )
            else None
        )
    if not current:
        return None
    result = {}
    if any(v is not None for v in earlier.values()):
        result["Предыдущий период"] = earlier
    result["Выбранный период"] = current
    return Chart(
        title="Выручка по каналам",
        unit="₽",
        series=result,
        caption="Только каналы с известным значением за выбранный период.",
    )


def highlights(report):
    summary = next(
        (s.payload for s in report.sections if isinstance(s.payload, SummaryPayload)),
        None,
    )
    if not summary:
        return
    points = {s.current.definition_id: s.current.value for s in summary.series}
    if points.get("revenue") is not None:
        yield Highlight(label="Выручка", value=str(points["revenue"]), unit="₽")
    elif points.get("covered_revenue") is not None:
        yield Highlight(
            label="Выручка доступных каналов",
            value=str(points["covered_revenue"]),
            unit="₽",
        )
    else:
        return
    for role, label in (("previous", "К прошлому периоду"), ("year_ago", "Год к году")):
        # Процент рядом с итогом допустим только при том же составе каналов.
        if set(getattr(summary, role + "_channels")) != set(summary.total_channels):
            continue
        for series in getattr(summary, "comparable_" + role):
            change = getattr(series, role + "_change")
            if (
                series.current.definition_id == "revenue"
                and change
                and change.percent is not None
            ):
                yield Highlight(
                    label=label, value=str(change.percent), unit="%", signed=True
                )
                break


def add_summary(message, report):
    try:
        message.highlights = list(highlights(report))
        for chart in (
            channel_chart(report),
            revenue_trend(report),
            channel_chart(report, "margin_percent"),
        ):
            if chart:
                message.plots.append(chart)
    except Exception:
        # Вспомогательное представление не должно блокировать просмотр PDF.
        logging.getLogger(__name__).warning("Не удалось построить графики сводки")
        message.warnings.append("Не все графики доступны. Данные сводки сохранены.")


async def illustrate(app, message, prompt, view):
    if not message.owner_report_id or message.product_action:
        return
    if re.search(r"только текст|текстом без", prompt, re.I):
        return
    if view and view.facts and re.search("таблиц", prompt, re.I):
        message.tables.append(
            Table(
                headers=["Раздел", "Показатель"],
                rows=[[f.section, f.text] for f in view.facts[:10]],
            )
        )
        if len(view.facts) > 10:
            message.warnings.append(
                "Показаны первые десять строк. Подробности доступны в PDF."
            )
    if re.search(r"без (?:график|диаграмм|визуализац)|только таблиц", prompt, re.I):
        return
    try:
        matched = [
            build for selected, build in builders.get() or [] if selected == view
        ]
        if matched:
            message.plots.extend(build() for build in matched)
            return
        if (
            view
            and not message.forecast_ref
            and not message.attachment
            and (
                view.plan_id
                or not view.facts
                or any(
                    f.section
                    in {"Товары", "Методика", "Динамика", "Прогноз", "Прогноз спроса"}
                    for f in view.facts
                )
            )
        ):
            return
        if (
            not message.forecast_ref
            and not message.attachment
            and not re.search("выручк|марж|график|диаграмм|гистограмм", prompt, re.I)
        ):
            return
        store = hybrid_archive(
            app.resolve_path(app.owner_reports_db_path), app.owner_id
        )
        if message.forecast_ref:
            from src.tools.products import archived_projection

            projection = await archived_projection(
                store, message.owner_report_id, message.forecast_ref
            )
            if projection and projection.predictions:
                message.plots.append(forecast_chart(projection))
        elif report := await store.get(message.owner_report_id):
            if message.attachment:
                add_summary(message, report)
            elif re.search("марж", prompt, re.I):
                if chart := channel_chart(report, "margin_percent"):
                    message.plots.append(chart)
            elif re.search("выручк|канал", prompt, re.I):
                line = revenue_trend(report)
                bars = channel_chart(report)
                order = (
                    (line, bars)
                    if re.search("динамик|по дням|по месяц|график", prompt, re.I)
                    else (bars, line)
                )
                message.plots.extend(c for c in order if c)
        if not message.plots and re.search("график|диаграмм|гистограмм", prompt, re.I):
            message.warnings.append("Для этого ответа нет данных для графика.")
    except Exception:
        logging.getLogger(__name__).warning("Не удалось построить график ответа")
        message.warnings.append("График недоступен. Ответ сохранён.")
