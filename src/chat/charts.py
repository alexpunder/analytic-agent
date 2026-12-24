"""Проекции для отображения берутся из архива, без запросов к модели."""

import re
from datetime import timedelta

from src.chat.messages import Chart, Table
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.models import ChannelEconomicsPayload, MonthPeriod
from src.reports.owners.presentation import CHANNELS
from src.tools.products import archived_projection


def forecast_chart(projection):
    """Максимум 30 недель. Пропущенные значения сохраняются как null."""
    cutoff = projection.cutoff
    labels = [
        cutoff + timedelta(weeks=i)
        for i in range(projection.horizon - 30, projection.horizon)
    ]
    values = {}
    for label, series in (
        ("Факт", projection.history),
        ("Прогноз", projection.predictions),
    ):
        values[label] = {
            d.isoformat(): str(series[d]) if d in series else None for d in labels
        }
    return Chart(
        title=projection.label, unit="шт.", series=values, forecast_label="Прогноз"
    )


def revenue_chart(report):
    period = report.context.periods.current
    if isinstance(period, MonthPeriod) and period.kind != "month":
        dates = [
            period.start.replace(month=i)
            for i in range(period.start.month, period.end.month + 1)
        ]
    else:
        dates = [
            period.end - timedelta(days=i)
            for i in reversed(range(min(30, (period.end - period.start).days + 1)))
        ]
    result = {}
    for channel, series in report.revenue_trend.items():
        if channel in CHANNELS and len(series) > 1:
            result[CHANNELS[channel]] = {
                d.isoformat(): str(series[d]) if d in series else None for d in dates
            }
    if result:
        return Chart(
            title="Выручка по датам с доступной детализацией", unit="₽", series=result
        )
    payload = next(
        s.payload
        for s in report.sections
        if isinstance(s.payload, ChannelEconomicsPayload)
    )
    for role, label in (
        ("previous", "Предыдущий период"),
        ("current", "Выбранный период"),
    ):
        result[label] = {}
        for row in payload.rows:
            if row.channel not in CHANNELS:
                continue
            series = next(
                (s for s in row.series if s.current.definition_id == "revenue"), None
            )
            point = getattr(series, role, None)
            result[label][CHANNELS[row.channel]] = (
                str(point.value) if point and point.value is not None else None
            )
    if any(v is not None for items in result.values() for v in items.values()):
        return Chart(title="Выручка по каналам", unit="₽", series=result)
    return None


async def illustrate(app, message, prompt, view):
    if not message.owner_report_id:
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
    store = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    if message.forecast_ref:
        projection = await archived_projection(
            store, message.owner_report_id, message.forecast_ref
        )
        if projection and projection.predictions:
            message.plots.append(forecast_chart(projection))
    elif (
        re.search("график|диаграмм|динамик", prompt, re.I)
        and re.search("выручк|канал", prompt, re.I)
        and not message.product_action
    ):
        report = await store.get(message.owner_report_id)
        if report and (chart := revenue_chart(report)):
            message.plots.append(chart)
        else:
            message.warnings.append("В выбранной версии нет точек для графика.")
