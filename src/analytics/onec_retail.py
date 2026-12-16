"""Воспроизводимые расчёты нормализованной розницы без LLM, BSL и сети."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext

from pydantic import Field

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_contracts import (
    METRICS,
    VERSION,
    Contract,
    RetailDataset,
    RetailPolicy,
)
from src.analytics.wb_weekly import MOSCOW, iso_week_period


class RetailPoint(Contract):
    value: Decimal | None
    unit: str
    title: str
    reason: str | None = None
    exact_value: Decimal | None = Field(default=None, exclude=True, repr=False)


class RetailWeek(Contract):
    period: AnalysisPeriod
    source_id: str
    status: str
    metrics: dict[str, RetailPoint]
    stores: dict[str, dict[str, RetailPoint]]
    products: dict[str, Decimal]
    active_store_ids: tuple[str, ...] | None
    warnings: tuple[str, ...]
    methodology_version: str = VERSION
    policy: RetailPolicy


class RetailSummary(Contract):
    calculation_id: str
    owner_id: str
    database_id: str
    mode: str = "mock"
    methodology_version: str = VERSION
    timezone: str = "Europe/Moscow"
    business_verified: bool = False
    current: RetailWeek
    previous: RetailWeek | None = None
    year_ago: RetailWeek | None = None
    wow: dict[str, dict[str, Decimal | str | None]]
    yoy: dict[str, dict[str, Decimal | str | None]]
    comparable_store_ids: tuple[str, ...] | None = None
    comparable_yoy: dict[str, dict[str, Decimal | str | None]] = Field(
        default_factory=dict
    )
    limitations: tuple[str, ...] = (
        "Синтетика, не данные УНФ. Бизнес-правила не приняты.",
        "Нет себестоимости, маржи, прибыли и данных трафика.",
    )


def _round(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _points(revenue, checks, units):
    values = {
        "revenue": revenue,
        "sale_checks": checks,
        "units": units,
        "average_check": revenue / checks if checks else None,
        "items_per_check": units / checks if checks else None,
        "cost": None,
        "profit": None,
    }
    return {
        key: RetailPoint(
            value=_round(value) if value is not None else None,
            exact_value=value,
            unit=METRICS[key]["unit"],
            title=METRICS[key]["title"],
            reason=(
                "requires_external_inputs"
                if key in {"cost", "profit"}
                else "zero_checks"
            )
            if value is None
            else None,
        )
        for key, value in values.items()
    }


def calculate_retail(
    dataset: RetailDataset,
    week: date,
    *,
    as_of: date,
    policy: RetailPolicy | None = None,
) -> RetailWeek:
    """Посчитать неделю нормализованной синтетики, без чтения источника.

    Args:
        dataset: Типизированный снимок с положительными суммами строк и явным
            знаком операции. Это не raw REST; пропуски не интерпретируются как ноль.
        week: Понедельник закрытой недели Europe/Moscow.
        as_of: Сегодня в Москве для проверки закрытия недели.
        policy: Явные demo-правила количества и пометки удаления.

    Returns:
        Точные KPI, магазины и товары по ID. Неизвестные/противоречивые данные
        дают null, partial/unavailable и причины; полная пустота даёт нули
        сумм/чеков, но неопределённые отношения. Возврат не уменьшает чеки продажи.
        Себестоимость/прибыль всегда недоступны. Ограничения результата не
        подтверждают бизнес-маппинг УНФ; mode остаётся mock.
    """
    policy = policy or RetailPolicy()
    period = iso_week_period(week, as_of=as_of)
    issues = list(dataset.warnings)
    if dataset.status != "complete":
        issues.append("source_incomplete")
    if dataset.period.start > period.start or dataset.period.end < period.end:
        issues.append("period_not_covered")
    lines, headers = {}, {}
    for row in dataset.lines:
        day = row.occurred_at.astimezone(MOSCOW).date()
        if not period.start <= day <= period.end:
            continue
        if row.line_id in lines and lines[row.line_id] != row:
            issues.append("conflicting_line_id")
        lines[row.line_id] = row
        header = (
            row.store_id,
            row.organization_id,
            row.operation,
            day,
            row.posted,
            row.deletion_mark,
        )
        if row.document_id in headers and headers[row.document_id] != header:
            issues.append("conflicting_document")
        headers[row.document_id] = header
    totals, products = {}, {}
    with localcontext() as context:
        context.prec = 64
        for row in lines.values():
            if not row.posted:
                continue
            if row.deletion_mark:
                if policy.include_deleted is None:
                    issues.append("deletion_rule_unknown")
                    continue
                if not policy.include_deleted:
                    continue
            if row.operation == "unknown" or row.category == "unknown":
                issues.append("unknown_operation_or_category")
                continue
            if row.category == "gift_certificate":
                continue
            group = totals.setdefault(row.store_id, [Decimal(0), set(), Decimal(0)])
            sign = 1 if row.operation == "sale" else -1
            group[0] += sign * row.amount_after_discount
            if row.operation == "sale":
                group[1].add(row.document_id)
            if row.category == "goods":
                if sign > 0 or policy.units_basis == "net_goods":
                    group[2] += sign * row.quantity
                products[row.product_id] = (
                    products.get(row.product_id, Decimal(0))
                    + sign * row.amount_after_discount
                )
        stores = {
            s: _points(v[0], Decimal(len(v[1])), v[2])
            for s, v in sorted(totals.items())
        }
        metrics = _points(
            sum((v[0] for v in totals.values()), Decimal(0)),
            Decimal(sum(len(v[1]) for v in totals.values())),
            sum((v[2] for v in totals.values()), Decimal(0)),
        )
    if issues:
        metrics = {
            k: v.model_copy(
                update={
                    "value": None,
                    "exact_value": None,
                    "reason": "source_incomplete",
                }
            )
            for k, v in metrics.items()
        }
        stores, products = {}, {}
    return RetailWeek(
        period=period,
        source_id=dataset.dataset_id,
        status="unavailable"
        if dataset.status == "unavailable"
        else "partial"
        if issues
        else "complete",
        metrics=metrics,
        stores=stores,
        products=products,
        active_store_ids=dataset.active_store_ids,
        warnings=tuple(dict.fromkeys(issues)),
        policy=policy,
    )


def retail_changes(
    current: dict[str, RetailPoint], reference: dict[str, RetailPoint] | None
):
    """Вернуть готовые абсолютные/процентные изменения; нулевая база даёт null %."""
    changes = {}
    with localcontext() as context:
        context.prec = 64
        for key, point in current.items():
            base = reference.get(key) if reference else None
            if point.value is None or base is None or base.value is None:
                changes[key] = {
                    "absolute": None,
                    "percent": None,
                    "reason": "comparison_unavailable",
                }
            else:
                value = (
                    point.exact_value if point.exact_value is not None else point.value
                )
                before = (
                    base.exact_value if base.exact_value is not None else base.value
                )
                changes[key] = {
                    "absolute": _round(value - before),
                    "percent": _round((value - before) / abs(before) * 100)
                    if before
                    else None,
                    "reason": "zero_base" if not before else None,
                }
    return changes


def comparable_metrics(week: RetailWeek, stores: set[str]):
    """Пересчитать отношения по явно сопоставимому составу, включая магазины без продаж."""
    if week.status != "complete":
        return None
    with localcontext() as context:
        context.prec = 64

        def total(key):
            return sum(
                (
                    (
                        week.stores[s][key].exact_value
                        if week.stores[s][key].exact_value is not None
                        else week.stores[s][key].value
                    )
                    for s in stores
                    if s in week.stores
                ),
                Decimal(0),
            )

        return _points(total("revenue"), total("sale_checks"), total("units"))
