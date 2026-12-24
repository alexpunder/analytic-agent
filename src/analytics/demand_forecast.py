"""Локальные базовые прогнозы и проверка по недельным продажам нетто."""

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, localcontext
from itertools import pairwise
from typing import Literal

from src.analytics.demand_history import (
    WEEK,
    DemandCutoff,
    DemandHistoryInput,
    build_demand_history,
    build_demand_history_as_of,
)
from src.reports.owners.base import ID, Contract, Date

FORECAST_VERSION = "demand-forecast-v1"
Method = Literal["last_week", "mean_4", "seasonal_naive"]
METHODS: tuple[Method, ...] = ("last_week", "mean_4", "seasonal_naive")


class ForecastPoint(Contract):
    week_start: Date
    predicted_units: Decimal | None
    actual_units: Decimal | None


class ForecastSeries(Contract):
    sku: ID
    method: Method | Literal["selected"]
    status: Literal["complete", "partial", "insufficient_history"]
    points: tuple[ForecastPoint, ...]
    paired_weeks: int
    mae_units: Decimal | None
    volume_bias_units: Decimal | None
    limitation: Literal["missing_recent_weeks", "missing_previous_season"] | None = None


class DemandForecast(Contract):
    version: Literal["demand-forecast-v1"] = FORECAST_VERSION
    forecast_id: ID
    training_history_id: ID
    actual_history_id: ID | None
    mode: Literal["synthetic", "observed"]
    channel: ID
    cutoff: DemandCutoff
    target_start: Date
    horizon_weeks: int
    series: tuple[ForecastSeries, ...]
    source_versions: tuple[ID, ...] = ()


class BacktestScore(Contract):
    sku: ID
    method: Method
    paired_weeks: int
    mae_units: Decimal | None
    volume_bias_units: Decimal | None


class DemandBacktest(Contract):
    version: Literal["demand-backtest-v1"] = "demand-backtest-v1"
    runs: tuple[DemandForecast, ...]
    scores: tuple[BacktestScore, ...]


def _forecast_series(
    sku: str,
    method: Method,
    training: dict[date, Decimal],
    actual: dict[date, Decimal],
    targets: tuple[date, ...],
    decision_week: date,
) -> ForecastSeries:
    points = []
    errors = []
    width = 4 if method == "mean_4" else 1
    recent = [training.get(decision_week - WEEK * step) for step in range(1, width + 1)]
    with localcontext() as context:
        context.prec = 48
        level = (
            sum(recent, Decimal(0)) / width
            if all(value is not None for value in recent)
            else None
        )
        for week in targets:
            estimate = level
            if method == "seasonal_naive":
                year, number, _ = week.isocalendar()
                try:
                    prior = date.fromisocalendar(year - 1, number, 1)
                except ValueError:
                    estimate = None
                else:
                    estimate = training.get(prior)
            prediction = max(Decimal(0), estimate) if estimate is not None else None
            fact = actual.get(week)
            points.append(
                ForecastPoint(
                    week_start=week, predicted_units=prediction, actual_units=fact
                )
            )
            if prediction is not None and fact is not None:
                errors.append(prediction - fact)
        mae = sum(map(abs, errors), Decimal(0)) / len(errors) if errors else None
        bias = sum(errors, Decimal(0)) if errors else None
    count = sum(point.predicted_units is not None for point in points)
    if count == len(targets):
        status = "complete"
    elif count:
        status = "partial"
    else:
        status = "insufficient_history"
    return ForecastSeries(
        sku=sku,
        method=method,
        status=status,
        points=tuple(points),
        paired_weeks=len(errors),
        mae_units=mae,
        volume_bias_units=bias,
        limitation=None
        if status == "complete"
        else (
            "missing_previous_season"
            if method == "seasonal_naive"
            else "missing_recent_weeks"
        ),
    )


def build_demand_forecast(
    data: DemandHistoryInput,
    cutoff: date | datetime,
    horizon_weeks: int,
    *,
    target_start: date | None = None,
    actuals: DemandHistoryInput | None = None,
    require_snapshot: bool = False,
) -> DemandForecast:
    """Рассчитать недельные прогнозы из закрытой истории и отдельно сопоставить факт."""
    history = build_demand_history_as_of(
        data, cutoff, require_snapshot=require_snapshot
    )
    assert history.cutoff is not None
    day = history.cutoff.decision_at.date()
    decision_week = day.fromordinal(day.toordinal() - day.weekday())
    target_start = decision_week if target_start is None else target_start
    if (
        target_start.weekday()
        or target_start < decision_week
        or not 1 <= horizon_weeks <= (date.max - target_start) // WEEK + 1
    ):
        raise ValueError(
            "Нужен положительный горизонт с понедельника не раньше недели решения"
        )
    if actuals is not None and (data.mode, data.channel) != (
        actuals.mode,
        actuals.channel,
    ):
        raise ValueError("Факт и история должны относиться к одному режиму и каналу")
    actual_history = build_demand_history(actuals) if actuals is not None else None
    targets = tuple(target_start + WEEK * offset for offset in range(horizon_weeks))
    training = defaultdict(dict)
    fact = defaultdict(dict)
    for row in history.weeks:
        if row.net_units is not None:
            training[row.sku][row.week_start] = row.net_units
    if actual_history is not None:
        for row in actual_history.weeks:
            if row.net_units is not None:
                fact[row.sku][row.week_start] = row.net_units
    series = tuple(
        _forecast_series(sku, method, values, fact[sku], targets, decision_week)
        for sku, values in sorted(training.items())
        for method in METHODS
    )
    actual_id = actual_history.history_id if actual_history is not None else None
    digest_input = json.dumps(
        [
            FORECAST_VERSION,
            history.history_id,
            actual_id,
            history.cutoff.model_dump(mode="json"),
            target_start.isoformat(),
            horizon_weeks,
        ]
    )
    return DemandForecast(
        forecast_id=hashlib.sha256(digest_input.encode()).hexdigest(),
        training_history_id=history.history_id,
        actual_history_id=actual_id,
        mode=data.mode,
        channel=data.channel,
        cutoff=history.cutoff,
        target_start=target_start,
        horizon_weeks=horizon_weeks,
        series=series,
    )


def build_demand_backtest(
    data: DemandHistoryInput,
    actuals: DemandHistoryInput,
    cutoffs: list[date | datetime],
    horizon_weeks: int,
    *,
    require_snapshot: bool = False,
) -> DemandBacktest:
    """Суммировать ошибки непересекающихся окон по методу и SKU."""
    if not cutoffs:
        raise ValueError("Для ретропроверки нужна хотя бы одна дата решения")
    runs = tuple(
        sorted(
            (
                build_demand_forecast(
                    data,
                    cutoff,
                    horizon_weeks,
                    actuals=actuals,
                    require_snapshot=require_snapshot,
                )
                for cutoff in cutoffs
            ),
            key=lambda run: run.target_start,
        )
    )
    if any(
        (right.target_start - left.target_start) // WEEK < horizon_weeks
        for left, right in pairwise(runs)
    ):
        raise ValueError("Контрольные окна ретропроверки пересекаются")

    errors: defaultdict[tuple[str, Method], list[Decimal]] = defaultdict(list)
    with localcontext() as context:
        context.prec = 48
        for run in runs:
            for series in run.series:
                errors[series.sku, series.method].extend(
                    point.predicted_units - point.actual_units
                    for point in series.points
                    if point.predicted_units is not None
                    and point.actual_units is not None
                )
        scores = tuple(
            BacktestScore(
                sku=sku,
                method=method,
                paired_weeks=len(values),
                mae_units=sum(map(abs, values), Decimal(0)) / len(values)
                if values
                else None,
                volume_bias_units=sum(values, Decimal(0)) if values else None,
            )
            for (sku, method), values in sorted(errors.items())
        )
    return DemandBacktest(runs=runs, scores=scores)
