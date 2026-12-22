from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.analytics.demand_history import (
    DemandHistoryInput,
    build_demand_history,
    build_demand_history_as_of,
)


def history_input():
    return {
        "source_revision": "check-01",
        "mode": "synthetic",
        "channel": "retail",
        "skus": ["A"],
        "start": "2025-12-29",
        "end_exclusive": "2026-01-26",
        "complete_weeks": [
            {"sku": "A", "week_start": day}
            for day in ("2025-12-29", "2026-01-05", "2026-01-12")
        ],
        "movements": [
            {
                "row_id": "1",
                "sku": "A",
                "day": "2025-12-29",
                "kind": "sale",
                "units": "100",
            },
            {
                "row_id": "2",
                "sku": "A",
                "day": "2026-01-04",
                "kind": "return",
                "units": "3",
            },
            {
                "row_id": "3",
                "sku": "A",
                "day": "2026-01-05",
                "kind": "return",
                "units": "2",
            },
            {
                "row_id": "4",
                "sku": "A",
                "day": "2026-01-19",
                "kind": "sale",
                "units": "8",
            },
        ],
    }


def test_closed_weeks_preserve_negative_zero_and_unknown():
    history = build_demand_history(DemandHistoryInput.model_validate(history_input()))

    assert [week.net_units for week in history.weeks] == [
        Decimal(97),
        Decimal(-2),
        Decimal(0),
        None,
    ]
    assert history.weeks[0].returned_units == Decimal(3)
    assert history.weeks[-1].sold_units is None


def test_history_version_is_invariant_to_input_order():
    payload = history_input()
    baseline = build_demand_history(DemandHistoryInput.model_validate(payload))
    payload["movements"].reverse()
    payload["complete_weeks"].reverse()
    assert build_demand_history(DemandHistoryInput.model_validate(payload)) == baseline


def test_history_can_span_two_years_without_inventing_coverage():
    payload = history_input()
    payload["start"] = "2024-01-01"
    payload["end_exclusive"] = "2026-01-26"
    history = build_demand_history(DemandHistoryInput.model_validate(payload))

    assert len(history.weeks) == 108
    assert history.weeks[0].net_units is None
    assert history.weeks[-4].net_units == Decimal(97)


def test_as_of_excludes_unfinished_week_and_future_movements():
    payload = history_input()
    cutoff = date(2026, 1, 7)
    history = build_demand_history_as_of(
        DemandHistoryInput.model_validate(payload), cutoff
    )
    payload["movements"][2]["units"] = "999"

    assert history.end_exclusive == date(2026, 1, 5)
    assert [week.net_units for week in history.weeks] == [Decimal(97)]
    assert (
        build_demand_history_as_of(DemandHistoryInput.model_validate(payload), cutoff)
        == history
    )


@pytest.mark.parametrize(
    "changes", [{"day": "2026-01-26"}, {"sku": "B"}, {"row_id": "2"}]
)
def test_duplicate_or_out_of_scope_movement_fails(changes):
    payload = history_input()
    payload["movements"][0].update(changes)
    with pytest.raises(ValidationError):
        DemandHistoryInput.model_validate(payload)
