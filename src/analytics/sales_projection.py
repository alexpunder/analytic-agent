"""Воспроизводимый выбор прогноза по скользящим срезам недельной реализации."""

from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import AwareDatetime, Field

from src.reports.owners.base import ID, Contract, Exact
from src.reports.owners.calculations import rounded

WEEK = timedelta(days=7)
HORIZONS = (1, 4, 8, 13, 26)
NAMES = {
    "mean_4": "Среднее четырёх недель",
    "last_week": "Последняя неделя",
    "seasonal_naive": "Та же ISO-неделя прошлого года",
    "ses": "Экспоненциальное сглаживание",
    "holt_winters": "Холт — Винтерс, сезон 52 недели",
}
Level = Literal["product", "group", "channel"]


class Score(Contract):
    method: str
    mae: Exact
    wape: Exact | None
    bias: Exact
    folds: int
    count: int


LABELS = {
    **NAMES,
    "median": "Медиана доступных методов",
    "ses0.1": "Сглаживание с коэффициентом 0,1",
    "ses0.6": "Сглаживание с коэффициентом 0,6",
    "sba": "Croston-SBA",
}


class HistoricalScore(Score):
    start: date
    through: date
    run_digest: str = Field(pattern="^[a-f0-9]{64}$")
    algorithm: Literal["hv1"] = "hv1"
    method: Literal["current", "median", "ses0.1", "ses0.6", "sba"]
    count: int = Field(gt=0)
    folds: int = Field(gt=0)

    def label(self):
        wape = (
            f"{self.wape:.2f}%"
            if self.wape is not None
            else "не определена при нулевом факте"
        )
        warning = (
            " Высокая ошибка относительно объёма продаж."
            if self.wape is not None and self.wape >= 100
            else ""
        )
        return f"Ретроспектива {self.start:%d.%m.%Y}–{self.through:%d.%m.%Y}, окон {self.folds}, наблюдений {self.count}. MAE {self.mae:.2f} шт., WAPE {wape}, смещение {self.bias:+.2f} шт.{warning}"


class Projection(Contract):
    id: ID
    report_id: ID
    catalog_id: ID
    key: ID
    label: str
    level: Level
    channel: str
    captured: AwareDatetime
    cutoff: date
    history: dict[date, Exact]
    horizon: int
    method: str | None
    predictions: dict[date, Exact]
    scores: tuple[Score, ...]
    issues: tuple[str, ...] = ()
    validation: HistoricalScore | None = None
    history_cutoff: date | None = None
    preparation: dict[date, Exact] = Field(default_factory=dict)

    def description(self):
        if not self.method:
            return "Недостаточно подтверждённых недель для расчёта."
        line = LABELS[self.method]
        if self.validation:
            label = (
                "Автовыбор, текущий метод"
                if self.validation.method == "current"
                else "Метод"
            )
            return f"{label} «{line}». {self.validation.label()}"
        if self.scores:
            first = self.scores[0]
            line += f" · MAE {first.mae} шт. · WAPE {str(first.wape) + '%' if first.wape is not None else '—'} · смещение {first.bias:+} шт. · окон {first.folds}, наблюдений {first.count}"
        else:
            line += " · базовая оценка без достаточной ретропроверки"
        return line


def _predict(history, start, horizon, method):
    # Всегда отсекаем будущий факт, в том числе для сезонного метода.
    def get(day):
        return history.get(day) if day < start else None

    recent = []
    for i in range(1, 105):
        v = get(start - i * WEEK)
        if v is None:
            break
        recent.append(Decimal(v))
    if not recent:
        return None
    if method == "last_week":
        values = [recent[0]] * horizon
    elif method == "mean_4" and len(recent) >= 4:
        values = [sum(recent[:4]) / 4] * horizon
    elif method == "seasonal_naive":
        values = []
        for i in range(horizon):
            y, w, _ = (start + i * WEEK).isocalendar()
            try:
                prior = get(date.fromisocalendar(y - 1, w, 1))
            except ValueError:
                return None
            if prior is None:
                return None
            values.append(Decimal(prior))
    elif method == "ses" and len(recent) >= 8:
        level = recent[-1]
        for x in reversed(recent[:-1]):
            level += Decimal(".3") * (x - level)
        values = [level] * horizon
    elif method == "holt_winters" and len(recent) >= 78:
        ordered = recent[::-1]
        level = sum(ordered[:52]) / 52
        slope = Decimal(0)
        season = [x - level for x in ordered[:52]]
        for t, x in enumerate(ordered[52:], 52):
            old = level
            idx = t % 52
            level = Decimal(".25") * (x - season[idx]) + Decimal(".75") * (
                level + slope
            )
            slope = Decimal(".05") * (level - old) + Decimal(".95") * slope
            season[idx] = Decimal(".2") * (x - level) + Decimal(".8") * season[idx]
        values = [
            level + (i + 1) * slope + season[(len(ordered) + i) % 52]
            for i in range(horizon)
        ]
    else:
        return None
    return tuple(rounded(max(Decimal(0), v)) for v in values)


def select_forecast(history, start, horizon):
    """Сравнить методы на одних и тех же последних полных контрольных окнах."""
    if start.weekday() or horizon not in HORIZONS or any(d.weekday() for d in history):
        raise ValueError("Проверьте начало недели и горизонт")
    return window_forecast(history, start, start, horizon)


def window_forecast(history, cutoff, start, horizon):
    """Выбрать метод по целевым неделям с одинаковым упреждением во всех окнах."""
    if (
        cutoff.weekday()
        or start.weekday()
        or start < cutoff
        or any(d.weekday() for d in history)
    ):
        raise ValueError("Нужны понедельники без пересечения с историей")
    lead = (start - cutoff) // WEEK
    if not 1 <= horizon <= 52 - lead:
        raise ValueError("Подготовка и цель должны укладываться в 52 недели")
    history = {d: v for d, v in history.items() if d < cutoff}

    def values(origin, method):
        path = _predict(history, origin, lead + horizon, method)
        return path[lead:] if path else None

    with localcontext() as ctx:
        ctx.prec = 48
        available = {m: v for m in NAMES if (v := values(cutoff, m))}
        if not available:
            return None, {}, ()
        folds = []
        for n in range(1, 5):
            origin = cutoff - WEEK * (n * horizon)
            actual = [history.get(origin + i * WEEK) for i in range(horizon)]
            if None in actual:
                continue
            methods = {
                m: v for m in available if (v := values(origin - lead * WEEK, m))
            }
            if len(methods) >= 2:
                folds.append((actual, methods))
        scores = []
        if folds:
            common = [m for m in available if m in folds[0][1]]
            paired = [(a, b) for a, b in folds if all(m in b for m in common)]
            for method in common:
                errors = [
                    v - a
                    for actual, methods in paired
                    for v, a in zip(methods[method], actual, strict=True)
                ]
                total = sum(abs(v) for actual, _ in paired for v in actual)
                absolute = sum(map(abs, errors))
                scores.append(
                    Score(
                        method=method,
                        mae=rounded(absolute / len(errors)),
                        wape=rounded(absolute * 100 / total) if total else None,
                        bias=rounded(sum(errors) / len(errors)),
                        folds=len(paired),
                        count=len(errors),
                    )
                )
            scores.sort(key=lambda s: (s.mae, abs(s.bias)))
        method = scores[0].method if scores else next(iter(available))
        return (
            method,
            {start + i * WEEK: v for i, v in enumerate(available[method])},
            tuple(scores),
        )
