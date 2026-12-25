"""Испытания на одних внешних траекториях. Размерность строк закреплена версией входов."""

import hashlib
from random import Random

from pydantic import Field

from src.analytics.business_state import BusinessSnapshot
from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
from src.reports.owners.base import ID, Contract, Exact


class Trial(Contract):
    digest: ID
    policy: DecisionPolicy
    scenario: ScenarioDefinition
    seed: int = Field(ge=0, lt=2**63)
    count: int = Field(default=100, ge=1, le=1000)
    block_size: int = Field(default=4, ge=1, le=52)
    # Строка матрицы — одна общая неделя, столбцы в порядке snapshot.lines.
    residuals: tuple[tuple[Exact, ...], ...] = ()


def fingerprint(snapshot: BusinessSnapshot):
    """Связать параметры испытания с составом, данными и порядком рядов."""
    return hashlib.sha256(snapshot.model_dump_json().encode()).hexdigest()


def trajectories(snapshot, trial):
    """Последовательно возвращать полные расчёты без накопления всей выборки в памяти."""
    if fingerprint(snapshot) != trial.digest:
        raise ValueError("Изменилась версия предприятия")
    matrix = trial.residuals
    if matrix and (
        len(matrix) < trial.block_size
        or any(len(row) != len(snapshot.lines) for row in matrix)
    ):
        raise ValueError("Несовместимая матрица ошибок")
    rng = Random(trial.seed)
    keys = [row.key for row in snapshot.lines]
    for _ in range(trial.count):
        errors = []
        while matrix and len(errors) < snapshot.horizon:
            start = rng.randrange(len(matrix) - trial.block_size + 1)
            errors.extend(
                dict(zip(keys, values, strict=True))
                for values in matrix[start : start + trial.block_size]
            )
        yield simulate(
            snapshot,
            trial.scenario,
            trial.policy,
            errors=errors[: snapshot.horizon] or None,
        )
