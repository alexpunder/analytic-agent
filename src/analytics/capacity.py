"""Доступность участков. Оценочные часы отделены от подтверждённого графика."""

from collections import defaultdict
from decimal import ROUND_CEILING
from decimal import Decimal as D
from statistics import median
from typing import Literal

from pydantic import Field, model_validator

from src.reports.owners.base import ID, Contract, Exact
from src.reports.owners.models import WeekPeriod


class ResourceCapacity(Contract):
    site: ID
    hours: tuple[Exact, ...] = Field(min_length=1, max_length=52)
    rates: dict[ID, Exact]
    source: Literal["schedule", "historical"]
    evidence: tuple[ID, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def valid(self):
        if not self.rates or min(self.hours) < 0 or min(self.rates.values()) <= 0:
            raise ValueError(
                "Для мощности нужны неотрицательные часы и положительные нормы"
            )
        if self.source == "historical" and len(set(self.evidence)) < 4:
            raise ValueError("Недостаточно независимых недель")
        return self


def capacity_from_reports(reports, areas, start, horizon, confirmed=()):
    """Оценить общую скорость участка по разным полным неделям до даты решения.

    Из дублей выбирается последняя ревизия. Если на участке задан нормативный
    график, не добавлять второй лимит на тот же ресурс.
    """
    by_week = {}
    for r in reports:
        span = r.context.periods.current
        if not isinstance(span, WeekPeriod) or span.end >= start or r.status != "ready":
            continue
        if span.start not in by_week or r.revision > by_week[span.start].revision:
            by_week[span.start] = r
    samples = defaultdict(list)
    for day in sorted(by_week, reverse=True)[:13]:
        report = by_week[day]
        metrics = defaultdict(dict)
        for block in report.sections:
            for series in block.metric_series():
                m = series.current
                if (
                    m.dimension
                    and m.dimension.kind == "area"
                    and m.data_status == "complete"
                    and m.period == report.context.periods.current
                ):
                    metrics[m.dimension.id][m.definition_id] = m.value
        for site, row in metrics.items():
            output, hours = row.get("output_units"), row.get("hours")
            if output and hours and min(output, hours) > 0:
                samples[site].append((report.id, output / hours, hours))
    result = {s.site: s for s in confirmed}
    for site, points in samples.items():
        keys = [key for key, area in areas.items() if area == site]
        if site in result or len(points) < 4 or not keys:
            continue
        rate = (D(1) / median(x[1] for x in points)).quantize(
            D("0.00000001"), rounding=ROUND_CEILING
        )
        result[site] = ResourceCapacity(
            site=site,
            hours=(median(x[2] for x in points),) * horizon,
            rates=dict.fromkeys(keys, rate),
            source="historical",
            evidence=tuple(x[0] for x in points),
        )
    return tuple(result.values())


def budgets(snapshot, week, percent=0):
    """Вернуть общий лимит часов и нормы по изделиям на одну неделю."""
    if not -100 <= percent <= 500:
        raise ValueError("Недопустимое изменение мощности")
    available = {}
    rates = defaultdict(dict)
    for area in snapshot.capacity:
        available[area.site] = area.hours[week] * (100 + D(percent)) / 100
        for sku, rate in area.rates.items():
            rates[sku][area.site] = rate
    return available, rates
