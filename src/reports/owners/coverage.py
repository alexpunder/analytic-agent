"""Покрытие обязательных показателей, независимо от даты и наличия базы сравнения."""

from src.reports.owners.constants import METRIC_SPECS
from src.reports.owners.constants import SectionId as S
from src.reports.owners.workbooks import COST_PILOT_VERSION

CORE = {
    S.SUMMARY: {"revenue", "physical_stock"},
    S.CHANNEL_ECONOMICS: {
        "revenue",
        "cost",
        "margin_percent",
        "rask_cost",
        "rask_margin_percent",
        "rask_operating_profit",
    },
    S.RETAIL: {"revenue", "sale_checks", "average_check", "items_per_check"},
    S.MARKETPLACES: {
        "orders_value",
        "orders_units",
        "realized_units",
        "revenue",
        "average_price",
    },
    S.COMMERCIAL_CHANNELS: {"revenue", "clients", "shipment_documents"},
    S.PRODUCTION_PRODUCTS: {"output_units", "hours", "productivity", "estimated_labor"},
}
SOURCES = {
    "onec-inventory": "остатки 1С",
    "owner-calculator": "калькулятор себестоимости",
    "production-timesheet": "табель",
    "production-labor-rate": "ставка труда",
    "retail-odata": "розница 1С",
    "onec-product-lines": "товары 1С",
    "onec-assemblies": "выпуск 1С",
    "onec-online": "ИМ 1С",
    "onec-wholesale": "опт 1С",
    "onec-golden_apple": "ЗЯ 1С",
    "rask-wb": "РАСК WB",
    "rask-ozon": "РАСК Ozon",
    "rask-yandex": "РАСК Яндекс Маркет",
}


def gaps(block):
    points = [m.current for m in block.metric_series()]
    missing = CORE[block.id] - {p.definition_id for p in points}
    return sorted(
        missing
        | {
            p.definition_id
            for p in points
            if p.definition_id in CORE[block.id] and p.data_status != "complete"
        }
    )


def section_status(block):
    if block.id == S.METHODOLOGY:
        return "complete"
    if not any(m.current.value is not None for m in block.metric_series()):
        return "unavailable"
    if block.id == S.SUMMARY and block.payload.missing_revenue_channels:
        return "partial"
    return "partial" if gaps(block) else "complete"


def coverage(report):
    summary = report.sections[0].payload
    n = len(summary.total_channels)
    total = n + len(summary.missing_revenue_channels)
    dates = report.context.periods.current
    items = [
        f"Выручка за {dates.start:%d.%m.%Y}–{dates.end:%d.%m.%Y} по {n} из {total} каналов.",
        f"Сопоставимо с прошлым периодом {len(summary.previous_channels)}, год назад {len(summary.year_ago_channels)}.",
    ]
    if any(
        m.current.reason == "cost_sku_unpriced"
        for m in report.sections[1].metric_series()
    ):
        items.append("У части SKU нет цены для расчёта полной маржи.")
    if any(s.methodology_version == COST_PILOT_VERSION for s in report.sources):
        items.append("Цены калькулятора применены за пределами срока действия.")
    unknown = []
    for s in report.sources:
        if s.data_status != "complete":
            period = (
                f" за {s.period.start:%d.%m.%y}–{s.period.end:%d.%m.%y}"
                if s.period
                else ""
            )
            unknown.append(SOURCES.get(s.binding_key, "источник") + period)
    if unknown:
        items.append("Ограничены " + ", ".join(dict.fromkeys(unknown)) + ".")
    for section in report.sections[:-1]:
        missing = ", ".join(METRIC_SPECS[key][0] for key in gaps(section))
        if missing:
            items.append(f"{section.title} · неполные показатели — {missing}.")
    return items


def explain_gaps(report, channels=(), metrics=()):
    """Показать причины по версии, каналу и каждой дате, не раскрывая сырые сообщения источника."""
    from src.reports.owners.presentation import CHANNELS, missing_reason

    lines = {}
    for section in report.sections:
        for series in section.metric_series():
            if series.current.definition_id not in (
                metrics or CORE.get(section.id, ())
            ):
                continue
            for point in (series.current, series.previous, series.year_ago):
                if (
                    point is None
                    or point.data_status == "complete"
                    or (channels and point.channel not in channels)
                ):
                    continue
                label = CHANNELS[point.channel] if point.channel else section.title
                period = point.period
                cause = missing_reason(point) or "Частичное покрытие источника"
                key = (label, period.start, period.end, cause)
                lines.setdefault(key, set()).add(METRIC_SPECS[point.definition_id][0])
    return [
        f"{label} · {a:%d.%m.%Y}–{b:%d.%m.%Y} · {', '.join(sorted(names))}. {reason.rstrip('.')}."
        for (label, a, b, reason), names in lines.items()
    ]


def coverage_notice(report):
    if report.context.mode != "hybrid":
        return None
    text = " ".join(i for i in coverage(report) if "· неполные" not in i)
    return (
        text
        if len(text) <= 500
        else text[:470].rsplit(" ", 1)[0] + "… Спросите о пропусках."
    )
