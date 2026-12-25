"""Сезон планирования закупок с явным интервалом подготовки."""

from datetime import date, timedelta

from pydantic import model_validator

from src.analytics.sales_projection import WEEK, _predict, window_forecast
from src.reports.owners.base import Contract, Date


class ForecastWindow(Contract):
    cutoff: Date
    start: Date
    end: Date

    @model_validator(mode="after")
    def validate_bounds(self):
        if (
            self.cutoff.weekday()
            or self.start.weekday()
            or self.end.weekday() != 6
            or not self.cutoff <= self.start <= self.end < self.cutoff + 52 * WEEK
        ):
            raise ValueError("Некорректные границы календаря прогноза")
        return self

    @property
    def horizon(self):
        return (self.end - self.start) // WEEK + 1

    @property
    def lead(self):
        return (self.start - self.cutoff) // WEEK

    @classmethod
    def season(cls, cutoff):
        """Будущий октябрь–январь по полным ISO-неделям, включая крайние даты."""
        first = date(cutoff.year, 10, 1)
        if first - timedelta(days=first.weekday()) < cutoff:
            first = first.replace(year=first.year + 1)
        last = date(first.year + 1, 1, 31)
        return cls(
            cutoff=cutoff,
            start=first - timedelta(days=first.weekday()),
            end=last + timedelta(days=6 - last.weekday()),
        )

    def project(self, history):
        """Отдельно сохранить путь до сезона, не используя продажи после среза."""
        method, target, scores = window_forecast(
            history, self.cutoff, self.start, self.horizon
        )
        path = (
            _predict(history, self.cutoff, self.lead + self.horizon, method)
            if method
            else ()
        )
        preparation = {
            self.cutoff + i * WEEK: v for i, v in enumerate(path[: self.lead])
        }
        return method, target, scores, preparation
