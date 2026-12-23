"""Точная арифметика demo-сборщиков. Не выполняет загрузку, запись или вызов модели."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext

from src.reports.owners.constants import CALCULATION_PRECISION, RATIO_PLACES
from src.reports.owners.models import (
    MetricChange,
    MetricSeries,
    MonthPeriod,
    ReportMetric,
)


@dataclass(frozen=True)
class Point:
    """Внутреннее значение до округления; неизвестность сохраняет причину и источники."""

    value: Decimal | None = None
    refs: tuple[str, ...] = ()
    reason: str | None = None


def references(*points: Point) -> tuple[str, ...]:
    """Объединить происхождение без повторов, сохранив порядок."""
    return tuple(dict.fromkeys(ref for point in points for ref in point.refs))


def rounded(value: Decimal, places: int = RATIO_PLACES) -> Decimal:
    """Округлить HALF_UP в собственном контексте, без изменения настроек процесса."""
    with localcontext() as context:
        context.prec = CALCULATION_PRECISION
        return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def total(points: tuple[Point, ...]) -> Point:
    """Суммировать только полностью известный непустой набор; неизвестное не равно нулю."""
    refs = references(*points)
    missing = next(
        (p.reason or "unknown_input" for p in points if p.value is None), None
    )
    if not points or missing:
        return Point(refs=refs, reason=missing or "empty_composition")
    with localcontext() as context:
        context.prec = CALCULATION_PRECISION
        return Point(sum((p.value for p in points), Decimal(0)), refs)


def difference(left: Point, right: Point) -> Point:
    """Вычесть себестоимость без потери происхождения и без заполнения пропусков."""
    if left.value is None or right.value is None:
        return Point(refs=references(left, right), reason=left.reason or right.reason)
    with localcontext() as context:
        context.prec = CALCULATION_PRECISION
        return Point(left.value - right.value, references(left, right))


def ratio(numerator: Point, denominator: Point, *, percent: bool = False) -> Point:
    """Разделить точные входы; нулевой знаменатель даёт null, знак сохраняется."""
    refs = references(numerator, denominator)
    if numerator.value is None or denominator.value is None:
        return Point(refs=refs, reason=numerator.reason or denominator.reason)
    if denominator.value == 0:
        return Point(refs=refs, reason="zero_denominator")
    with localcontext() as context:
        context.prec = CALCULATION_PRECISION
        return Point(
            numerator.value / denominator.value * (100 if percent else 1), refs
        )


def compare(current: ReportMetric, reference: ReportMetric) -> MetricChange:
    """Сравнить совместимые точки: Δ/abs(база) × 100; при базе 0 известна только Δ.

    Args:
        current: Готовая текущая метрика, округлённая по политике отчёта.
        reference: Точка предыдущей недели или годовой пары с тем же определением,
            валютой, каналом и разрезом. Периоды проверяет MetricSeries.

    Returns:
        Изменение со ссылками на обе точки. Неполные значения дают null и причину;
        отсутствие годовой пары представляется отсутствием сравнения в ряду.
    """
    # Повторно используем проверку совместимости DTO, не принимаем голые числа.
    previous = (
        (current.period.start - reference.period.start).days <= 31
        if isinstance(current.period, MonthPeriod)
        else (current.period.start - reference.period.start).days == 7
    )
    role = "previous" if previous else "year_ago"
    MetricSeries(current=current, **{role: reference})
    values = {"current_id": current.id, "reference_id": reference.id}
    if current.value is None or reference.value is None:
        return MetricChange(**values, reason=current.reason or reference.reason)
    with localcontext() as context:
        context.prec = CALCULATION_PRECISION
        delta = current.value - reference.value
        return MetricChange(
            **values,
            absolute=delta,
            percent=rounded(delta / abs(reference.value) * 100)
            if reference.value
            else None,
            reason="zero_base" if reference.value == 0 else None,
        )
