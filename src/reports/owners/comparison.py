"""Сопоставимая выручка двух версий с явным вкладом каждого канала."""

from decimal import Decimal
from typing import Literal

from src.chat.visuals import comparison_chart, with_chart
from src.reports.owners.calculations import Point, difference, ratio, rounded, total
from src.reports.owners.constants import METRIC_SPECS
from src.reports.owners.discussion import snapshot_ref
from src.reports.owners.labels import metric_value
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    MonthPeriod,
    OwnerReport,
    SummaryPayload,
)
from src.reports.owners.presentation import CHANNELS, change_label
from src.reports.owners.summary import OwnerReportView, ReportFactView
from src.reports.product_pdf import number

Base = Literal["previous", "year_ago", "selected"]


def _points(report, role):
    payloads = [s.payload for s in report.sections]
    summary = next(s for s in payloads if isinstance(s, SummaryPayload))
    allowed = getattr(
        summary,
        {
            "current": "total_channels",
            "previous": "previous_channels",
            "year_ago": "year_ago_channels",
        }[role],
    )
    economics = next(s for s in payloads if isinstance(s, ChannelEconomicsPayload))
    sources = {s.id: s for s in report.sources}
    result = {}
    for row in economics.rows:
        if row.channel not in allowed:
            continue
        for series in row.series:
            point = getattr(series, role)
            if (
                not point
                or point.definition_id != "revenue"
                or point.currency != "RUB"
                or point.value is None
                or point.data_status != "complete"
            ):
                continue
            origin = [sources[k] for k in point.source_refs]
            if not origin or any(s.mode != "live" for s in origin):
                continue
            key = (
                point.methodology_version,
                sorted(
                    (s.binding_key, s.scope_id, s.methodology_version) for s in origin
                ),
            )
            result[row.channel] = (key, Point(Decimal(point.value), point.source_refs))
    return result


def _delta(left, right):
    delta = difference(left, right)
    rate = ratio(delta, Point(abs(right.value)), percent=True)
    label = (
        f"{number(rounded(rate.value))} %"
        if rate.value is not None
        else "процент не определён при нулевой базе"
    )
    return f"{number(right.value)} → {number(left.value)} ₽, изменение {number(delta.value)} ₽ ({label})"


def compare_revenue_facts(
    report: OwnerReport,
    baseline: Base,
    reference: OwnerReport | None = None,
    *,
    direction=None,
    highlight=False,
) -> OwnerReportView:
    """Сравнить рабочие рублёвые показатели. Использовать пересечение проверенных источников."""
    current = report.context.periods.current
    if baseline == "selected":
        if (
            reference is None
            or report.context.owner_id != reference.context.owner_id
            or report.context.methodology_version
            != reference.context.methodology_version
            or report.context.mode != reference.context.mode
        ):
            return OwnerReportView(
                notice="Для сравнения нужны два совместимых отчёта одного профиля."
            )
        earlier = reference.context.periods.current
        role = "current"
    else:
        earlier = getattr(report.context.periods, baseline)
        reference = report
        role = baseline
    if (
        not earlier
        or current == earlier
        or type(current) is not type(earlier)
        or (
            isinstance(current, MonthPeriod)
            and (
                earlier.kind != current.kind
                or earlier.partial != current.partial
                or (
                    current.partial
                    and (current.end.month - current.start.month, current.end.day)
                    != (earlier.end.month - earlier.start.month, earlier.end.day)
                )
            )
        )
    ):
        return OwnerReportView(
            notice="Нет сопоставимых календарных периодов. Проверьте даты и полноту интервалов."
        )
    now = _points(report, "current")
    old = _points(reference, role)
    matched = [c for c in CHANNELS if c in now and c in old and now[c][0] == old[c][0]]
    if not matched:
        return OwnerReportView(
            notice="Нет общих каналов с сопоставимой выручкой за оба периода."
        )

    def summed(points):
        return total(tuple(points[c][1] for c in matched))

    a, b = summed(now), summed(old)
    excluded = ", ".join(CHANNELS[c] for c in CHANNELS if c not in matched)
    scope = ", ".join(CHANNELS[c] for c in matched)
    refs = tuple(dict.fromkeys([report.id, reference.id]))

    def fact(key, text):
        return ReportFactView(
            id=key, section="Сравнение выручки", text=text, source_refs=refs
        )

    facts = [
        fact(
            "total",
            f"Выручка за {earlier.start:%d.%m.%Y}–{earlier.end:%d.%m.%Y} → {current.start:%d.%m.%Y}–{current.end:%d.%m.%Y}. {_delta(a, b)}. Учтены {scope}."
            + (f" Исключены {excluded}." if excluded else ""),
        )
    ]
    changes = {c: difference(now[c][1], old[c][1]).value for c in matched}
    ordered = sorted(matched, key=lambda c: abs(changes[c]), reverse=True)
    if direction:
        ordered = [c for c in ordered if directed(changes[c], direction)]
        if not ordered:
            facts.append(fact("no-change", no_match("каналов", direction)))
            return OwnerReportView(
                run=snapshot_ref(report), facts=tuple(facts), show_all=True
            )
    if highlight:
        largest = abs(changes[ordered[0]])
        if largest:
            leaders = ", ".join(
                f"{CHANNELS[c]} ({'+' if changes[c] > 0 else ''}{number(changes[c])} ₽)"
                for c in ordered
                if abs(changes[c]) == largest
            )
            conclusion = f"Наибольший вклад в изменение выручки — {leaders}."
        else:
            conclusion = "Выручка сопоставимых каналов не изменилась."
        facts.insert(0, fact("leaders", conclusion))
    for c in ordered:
        facts.append(
            fact(f"change-{c}", f"{CHANNELS[c]} · {_delta(now[c][1], old[c][1])}")
        )
    view = OwnerReportView(run=snapshot_ref(report), facts=tuple(facts), show_all=True)
    return with_chart(
        view, lambda: comparison_chart(ordered, old, now, earlier, current)
    )


Detail = Literal["channels", "drivers", "stores", "products"]


def directed(change, direction):
    """Отбор идёт по знаку изменения, до ограничения длины списка."""
    return (
        change > 0 if direction == "up" else change < 0 if direction == "down" else True
    )


def no_match(group, direction):
    label = "роста" if direction == "up" else "снижения"
    return f"Среди сопоставимых {group} {label} выручки нет."


def deviation_facts(
    report: OwnerReport,
    baseline: Base,
    detail: Detail,
    channel: str | None = None,
    *,
    direction=None,
) -> OwnerReportView:
    """Раскрыть только рассчитанные изменения снимка, без утверждений о причинах."""
    if baseline == "selected":
        return OwnerReportView(
            notice="Для детализации выберите сравнение с предыдущим периодом или годом."
        )
    if detail == "drivers" and channel not in CHANNELS:
        return OwnerReportView(notice="Для детализации укажите канал продаж.")
    facts = []
    seen = set()
    ranked = []
    for block in report.sections:
        payload = block.payload
        common = getattr(
            payload,
            "comparable_previous_ids"
            if baseline == "previous"
            else "comparable_store_ids",
            (),
        )
        for series in block.metric_series():
            point = series.current
            change = getattr(series, baseline + "_change")
            key = point.definition_id
            dim = point.dimension
            if change is None or change.absolute is None:
                continue
            if detail == "drivers":
                if (
                    dim
                    or point.channel != channel
                    or key in seen
                    or not (
                        key
                        in {
                            "revenue",
                            "units",
                            "realized_units",
                            "average_price",
                            "average_check",
                            "sale_checks",
                            "orders_units",
                            "returns",
                            "shipment_documents",
                            "clients",
                            "average_shipment",
                        }
                        or key.startswith("expense_")
                    )
                ):
                    continue
                seen.add(key)
                ranked.append(
                    (
                        int(key != "revenue"),
                        f"{CHANNELS[channel]} · {METRIC_SPECS[key][0]}",
                        series,
                    )
                )
            elif dim and key == "revenue":
                if detail == "stores" and dim.kind == "store" and dim.id in common:
                    # В чат модели попадает только порядковый номер, название остаётся в PDF.
                    name = f"Магазин №{next(i for i, row in enumerate(payload.stores, 1) if row.entity.id == dim.id)}"
                elif (
                    detail == "products"
                    and dim.kind == "product"
                    and payload.kind == "production_products"
                ):
                    name = "Топ розницы и ИМ · " + dim.label[:100]
                else:
                    continue
                ranked.append((change.absolute, name, series))
    if not ranked:
        return OwnerReportView(
            notice="В этой версии нет сопоставимой детализации. Причина изменения не установлена."
        )
    if direction and detail != "drivers":
        ranked = [row for row in ranked if directed(row[0], direction)]
        if not ranked:
            label = "магазинов" if detail == "stores" else "товаров"
            return OwnerReportView(
                run=snapshot_ref(report),
                facts=(
                    ReportFactView(
                        id="no-change",
                        section="Динамика",
                        text=no_match(label, direction),
                        source_refs=(report.id,),
                    ),
                ),
                show_all=True,
            )
    for _, name, series in sorted(
        ranked,
        key=lambda row: row[0],
        reverse=direction == "up" and detail != "drivers",
    )[:10]:
        change = getattr(series, baseline + "_change")
        prior = getattr(series, baseline)
        values = (
            f"{metric_value(prior)} → {metric_value(series.current)}"
            if prior
            else metric_value(series.current)
        )
        facts.append(
            ReportFactView(
                id=f"detail-{len(facts)}",
                section="Динамика",
                text=f"{name} · {values}. Изменение к {'прошлому году' if baseline == 'year_ago' else 'предыдущему периоду'} — {change_label(change)}.",
                source_refs=tuple(
                    dict.fromkeys(
                        series.current.source_refs
                        + getattr(series, baseline).source_refs
                    )
                ),
            )
        )
    return OwnerReportView(
        run=snapshot_ref(report),
        facts=tuple(facts),
        show_all=True,
        notice="Показаны только сопоставимые изменения. Причина по этим данным не установлена.",
    )
