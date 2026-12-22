from datetime import date
from decimal import Decimal

import pytest
from pydantic_ai.messages import ModelRequest, ToolReturnPart

from src.analytics.demand_forecast import build_demand_backtest, build_demand_forecast
from src.analytics.demand_history import WEEK, DemandHistoryInput
from src.reports.demand_forecast import (
    TOOL_NAME,
    build_forecast_answer,
    forecast_summary,
)


def weekly_data(start, values):
    observed = [
        (start + WEEK * n, value) for n, value in enumerate(values) if value is not None
    ]
    return DemandHistoryInput.model_validate(
        {
            "source_revision": "example",
            "mode": "synthetic",
            "channel": "retail",
            "skus": ["A"],
            "start": start,
            "end_exclusive": start + WEEK * len(values),
            "movements": [
                {
                    "row_id": f"line-{day}",
                    "sku": "A",
                    "day": day,
                    "kind": "sale",
                    "units": value,
                }
                for day, value in observed
            ],
            "complete_weeks": [{"sku": "A", "week_start": day} for day, _ in observed],
        }
    )


def test_backtest_excludes_future_training_and_pairs_only_available_facts():
    start = date(2026, 9, 7)
    data = weekly_data(start, [1, 3, 5, 7, 9, None])
    cutoff = start + WEEK * 4
    forecast = build_demand_forecast(data, cutoff, 2, actuals=data)
    last, mean, seasonal = forecast.series

    assert last.method == "last_week"
    assert [point.predicted_units for point in last.points] == [Decimal(7), Decimal(7)]
    assert mean.mae_units == Decimal(5)
    assert mean.volume_bias_units == Decimal(-5)
    assert mean.paired_weeks == 1
    assert seasonal.status == "insufficient_history"
    assert seasonal.mae_units is None


def test_missing_recent_week_is_not_filled_and_zero_is_a_real_observation():
    start = date(2026, 9, 7)
    data = weekly_data(start, [1, None, 2, 0])
    last, mean, _ = build_demand_forecast(data, start + WEEK * 4, 1).series
    assert last.points[0].predicted_units == Decimal(0)
    assert mean.points[0].predicted_units is None
    assert mean.limitation == "missing_recent_weeks"


def test_preseason_forecast_uses_prior_iso_period_and_keeps_week_53_missing():
    prior = date.fromisocalendar(2025, 52, 1)
    decision = date(2026, 6, 1)
    target = date.fromisocalendar(2026, 52, 1)
    data = weekly_data(prior, [22])

    seasonal = build_demand_forecast(data, decision, 2, target_start=target).series[2]
    assert [point.predicted_units for point in seasonal.points] == [Decimal(22), None]
    assert seasonal.status == "partial"
    assert seasonal.limitation == "missing_previous_season"


def test_mixed_channel_actuals_are_rejected():
    start = date(2026, 9, 7)
    data = weekly_data(start, [1, 2])
    with pytest.raises(ValueError, match="каналу"):
        build_demand_forecast(
            data, start + WEEK, 1, actuals=data.model_copy(update={"channel": "online"})
        )


def test_backtest_sums_errors_using_each_week_once():
    start = date(2026, 9, 7)
    data = weekly_data(start, [1, 3, 5, 7, 9, None, 2, 4])
    cutoffs = [start + WEEK * 6, start + WEEK * 4]
    check = build_demand_backtest(data, data, cutoffs, 2)
    scores = {score.method: score for score in check.scores}

    assert [run.target_start for run in check.runs] == sorted(cutoffs)
    assert scores["last_week"].paired_weeks == 1
    assert scores["last_week"].mae_units == Decimal(2)
    assert scores["mean_4"].volume_bias_units == Decimal(-5)
    assert scores["seasonal_naive"].paired_weeks == 0
    with pytest.raises(ValueError, match="пересекаются"):
        build_demand_backtest(data, data, [start + WEEK * 4, start + WEEK * 5], 2)


def test_saved_forecast_grounding_uses_only_tool_result():
    start = date(2026, 9, 7)
    data = weekly_data(start, [8, 10])
    snapshot = build_demand_forecast(data, start + WEEK, 1, actuals=data)
    result = forecast_summary(snapshot, sku="A")
    messages = [
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name=TOOL_NAME, content=result, tool_call_id="forecast"
                ),
            ]
        )
    ]
    answer = build_forecast_answer(messages)
    assert answer.fact_count == 1
    assert "Прогноз за период 8 шт." in answer.text
    assert "Нет сопоставимых недель прошлого года" in answer.text
