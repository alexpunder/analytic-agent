"""Проверка прогноза по прошлым закрытым неделям вне окна обучения."""

from collections import defaultdict
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from typing import Literal

from src.analytics.demand_forecast import DemandForecast, Method, _forecast_series
from src.analytics.demand_history import (
    MOSCOW,
    WEEK,
    DemandHistoryInput,
    build_demand_history,
)
from src.reports.owners.base import ID, Contract, Date, Exact

QUALITY_VERSION = "production-rolling-p95-v1"
MIN_CALIBRATION = 19
MIN_HOLDOUT = 8


class ForecastCheck(Contract):
    sku: ID
    week: Date
    history_id: ID
    lead_weeks: int
    calibration_weeks: int
    holdout_weeks: int
    covered_weeks: int | None = None
    lower: Exact | None = None
    upper: Exact | None = None
    coverage: Exact | None = None
    wilson_lower: Exact | None = None
    wilson_upper: Exact | None = None
    status: Literal["insufficient_history", "coverage_below_target", "evaluated"]


def _rounded(value):
    return value.quantize(Decimal("0.00000001"))


def _wilson(hits, n):
    z = Decimal("1.959963984540054")
    proportion = Decimal(hits) / n
    weight = 1 + z * z / n
    middle = (proportion + z * z / (2 * n)) / weight
    radius = (
        z * (proportion * (1 - proportion) / n + z * z / (4 * n * n)).sqrt() / weight
    )
    return _rounded(max(Decimal(0), middle - radius)), _rounded(
        min(Decimal(1), middle + radius)
    )


def evaluate_forecast(
    forecast: DemandForecast, method: Method, history: DemandHistoryInput
) -> tuple[ForecastCheck, ...]:
    """Хронологическая калибровка и holdout для каждого SKU и горизонта отдельно."""
    if (history.mode, history.channel) != (forecast.mode, forecast.channel):
        raise ValueError(
            "История проверки и прогноз относятся к разным источникам или каналам"
        )
    records = build_demand_history(history)
    cutoff = forecast.cutoff.decision_at.astimezone(MOSCOW).date()
    origin = cutoff.fromordinal(cutoff.toordinal() - cutoff.weekday())
    lookup = defaultdict(dict)
    for row in records.weeks:
        if row.week_start < origin and row.net_units is not None:
            lookup[row.sku][row.week_start] = row.net_units
    results = []
    with localcontext() as precision:
        precision.prec = 48
        for series in (s for s in forecast.series if s.method == method):
            actual = lookup[series.sku]
            for point in series.points:
                lead = (point.week_start - origin) // WEEK
                if lead < 0:
                    raise ValueError("Прогнозная неделя предшествует отсечению")
                errors = []
                for week, units in sorted(actual.items()):
                    decision = week - WEEK * lead
                    estimate = (
                        _forecast_series(
                            series.sku,
                            method,
                            {d: q for d, q in actual.items() if d < decision},
                            {},
                            (week,),
                            decision,
                        )
                        .points[0]
                        .predicted_units
                    )
                    if estimate is not None:
                        errors.append(abs(max(Decimal(0), units) - estimate))
                # Последние окна только проверяют интервал. Радиус от них не зависит.
                holdout = errors[-MIN_HOLDOUT:]
                calibration = errors[:-MIN_HOLDOUT]
                params = {
                    "sku": series.sku,
                    "week": point.week_start,
                    "history_id": records.history_id,
                    "lead_weeks": lead + 1,
                    "calibration_weeks": len(calibration),
                    "holdout_weeks": len(holdout),
                }
                if (
                    len(calibration) < MIN_CALIBRATION
                    or len(holdout) < MIN_HOLDOUT
                    or point.predicted_units is None
                ):
                    results.append(
                        ForecastCheck(**params, status="insufficient_history")
                    )
                    continue
                rank = (95 * (len(calibration) + 1) + 99) // 100
                radius = sorted(calibration)[rank - 1]
                hits = sum(error <= radius for error in holdout)
                coverage = Decimal(hits) / len(holdout)
                low, high = _wilson(hits, len(holdout))
                results.append(
                    ForecastCheck(
                        **params,
                        status="evaluated"
                        if coverage >= Decimal("0.95")
                        else "coverage_below_target",
                        covered_weeks=hits,
                        coverage=_rounded(coverage),
                        wilson_lower=low,
                        wilson_upper=high,
                        lower=max(Decimal(0), point.predicted_units - radius).quantize(
                            Decimal("0.00000001"), rounding=ROUND_FLOOR
                        ),
                        upper=(point.predicted_units + radius).quantize(
                            Decimal("0.00000001"), rounding=ROUND_CEILING
                        ),
                    )
                )
    return tuple(results)
