"""Чистая сборка семи разделов из нормализованных mock-входов OR-002.

Не читает SQLite/API, не запускает LLM, не сохраняет результат. Числа stub —
явные синтетические входы; совместимость этой demo не утверждает готовность live.
"""

import json
from datetime import datetime
from decimal import Decimal, localcontext
from uuid import NAMESPACE_URL, uuid4, uuid5

from src.reports.owners.calculations import (
    Point,
    compare,
    difference,
    ratio,
    references,
    rounded,
    total,
)
from src.reports.owners.constants import (
    CALCULATION_PRECISION,
    COMMERCIAL_CHANNELS,
    COMMERCIAL_METRICS,
    DEMO_COST_BASIS,
    DEMO_CURRENCY,
    DEMO_REVENUE_SEMANTICS,
    ECONOMIC_METRICS,
    FACTS_PER_SECTION,
    MARKETPLACE_CHANNELS,
    MARKETPLACE_METRICS,
    METRIC_SPECS,
    MONETARY_UNITS,
    MVP_CHANNELS,
    PRODUCTION_METRICS,
    RATIO_PLACES,
    RETAIL_METRICS,
    SECTION_ORDER,
    SECTION_TITLES,
    SUMMARY_FACTS_LIMIT,
    TOP_PRODUCTS,
    ChannelId,
    SectionId,
)
from src.reports.owners.costing import ManualCosting
from src.reports.owners.inputs import DemoInputs
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    ChannelRow,
    CommercialChannelsPayload,
    DimensionRef,
    EntityRow,
    MarketplacesPayload,
    MethodologyPayload,
    MetricRef,
    MetricSeries,
    OwnerReport,
    ProductionProductsPayload,
    ReportFact,
    ReportMetric,
    RetailPayload,
    SectionResult,
    SummaryPayload,
)


def _id(*parts) -> str:
    return str(
        uuid5(NAMESPACE_URL, "owners-sections/" + json.dumps(parts, ensure_ascii=True))
    )


class _Builder:
    def __init__(self, inputs: DemoInputs):
        self.inputs = inputs
        self.context = inputs.context
        self.periods = {
            role: getattr(self.context.periods, role)
            for role in ("current", "previous", "year_ago")
            if getattr(self.context.periods, role) is not None
        }
        bindings = {b.key: b for b in self.context.bindings}
        self.channels = {
            (bindings[r.source.binding_key].domain, r.source.period.start): r
            for r in inputs.channels
        }
        self.costs = {r.source.period.start: r for r in inputs.costs}
        self.labor = {r.source.period.start: r for r in inputs.labor}
        self.sources = {
            r.source.id: r.source
            for r in (*inputs.channels, *inputs.costs, *inputs.labor, inputs.sku_map)
        }
        self.manual_costing = None
        if inputs.manual is not None:
            self.sources[inputs.manual.source.id] = inputs.manual.source
            self.manual_costing = ManualCosting(
                inputs.manual.data, inputs.manual.source.id
            )

    def source(self, domain, role):
        return self.channels.get((domain, self.periods[role].start))

    def input_point(self, domain, role, key, entity=None) -> Point:
        result = self.source(domain, role)
        if result is None:
            return Point(reason="source_missing")
        refs = (result.source.id,)
        if result.source.data_status != "complete" or result.data is None:
            return Point(refs=refs, reason="source_not_complete")
        data = result.data
        metrics = data.metrics
        if entity is not None:
            found = next(
                (
                    e
                    for e in data.entities
                    if e.entity.id == entity.id and e.entity.kind == entity.kind
                ),
                None,
            )
            if found is None:
                # Только явно известный работающий магазин без продаж; не любое отсутствие.
                if (
                    entity.kind == "store"
                    and data.active_store_ids is not None
                    and entity.id in data.active_store_ids
                ):
                    if key in ("revenue", "sale_checks", "units"):
                        return Point(Decimal(0), refs)
                    return Point(refs=refs, reason="zero_denominator")
                return Point(refs=refs, reason="entity_history_missing")
            metrics = found.metrics
        metric = next((m for m in metrics if m.key == key), None)
        if metric is None:
            return Point(refs=refs, reason="metric_missing")
        semantic = DEMO_REVENUE_SEMANTICS if key == "revenue" else f"demo-{key}-v1"
        if metric.semantic_id != semantic:
            return Point(refs=refs, reason="incompatible_definition")
        if metric.currency and metric.currency != DEMO_CURRENCY:
            return Point(refs=refs, reason="unsupported_currency")
        if key in (
            "average_check",
            "average_price",
            "average_shipment",
            "revenue_per_client",
            "top5_share",
        ):
            revenue = self.input_point(domain, role, "revenue", entity)
            if revenue.value is None:
                return revenue
        return Point(metric.value, refs, metric.reason)

    def channel_point(self, domain, role, key) -> Point:
        if key in ECONOMIC_METRICS:
            return self.economics(domain, role, key)
        if key == "realization_to_orders":
            realized = self.input_point(domain, role, "realized_units")
            ordered = self.input_point(domain, role, "orders_units")
            if (realized.value is not None and realized.value < 0) or (
                ordered.value is not None and ordered.value < 0
            ):
                return Point(
                    refs=references(realized, ordered), reason="negative_units"
                )
            return ratio(realized, ordered, percent=True)
        return self.input_point(domain, role, key)

    def coverage(self, domains, role) -> Point:
        """Проверить непересечение канонических событий, а не UUID отдельных API."""
        seen, versions, points = set(), set(), []
        for domain in domains:
            point = self.input_point(domain, role, "revenue")
            points.append(point)
            result = self.source(domain, role)
            if point.value is None:
                return Point(refs=references(*points), reason=point.reason)
            coverage = result.data.coverage
            if coverage is None:
                return Point(
                    refs=references(*points), reason="economic_coverage_missing"
                )
            versions.add(coverage.version)
            events = {e.canonical_id for e in coverage.events}
            if seen & events:
                return Point(refs=references(*points), reason="economic_events_overlap")
            if not events and point.value != 0:
                return Point(refs=references(*points), reason="empty_economic_coverage")
            seen.update(events)
        if len(versions) != 1:
            return Point(refs=references(*points), reason="coverage_versions_differ")
        return total(tuple(points))

    def cost(self, domain, role) -> Point:
        revenue = self.input_point(domain, role, "revenue")
        if self.manual_costing is not None and domain in self.manual_costing.domains:
            source = self.source(domain, role)
            unit_key = "realized_units" if domain in MARKETPLACE_CHANNELS else "units"
            return self.manual_costing.cost(
                domain,
                self.periods[role],
                revenue,
                source.data.coverage if source and source.data else None,
                self.input_point(domain, role, unit_key),
            )
        result = self.costs.get(self.periods[role].start)
        refs = references(revenue, Point(refs=(result.source.id,) if result else ()))
        if revenue.value is None:
            return Point(refs=refs, reason=revenue.reason)
        if (
            result is None
            or result.data is None
            or result.source.data_status != "complete"
        ):
            return Point(refs=refs, reason="cost_source_not_complete")
        row = next((r for r in result.data.rows if r.domain == domain), None)
        coverage = self.source(domain, role).data.coverage
        if row is None:
            return Point(refs=refs, reason="channel_cost_missing")
        if row.currency != DEMO_CURRENCY or row.basis_id != DEMO_COST_BASIS:
            return Point(refs=refs, reason="incompatible_cost_basis_or_currency")
        ids = row.economic_event_ids
        if (
            coverage is None
            or len(ids) != len(set(ids))
            or set(ids) != {e.canonical_id for e in coverage.events}
        ):
            return Point(refs=refs, reason="cost_event_coverage_mismatch")
        return Point(row.cost, refs)

    def economics(self, domain, role, key) -> Point:
        revenue = self.input_point(domain, role, "revenue")
        if key == "revenue":
            return revenue
        if key == "operating_profit":
            if (
                self.manual_costing is not None
                and domain in self.manual_costing.domains
            ):
                margin = difference(revenue, self.cost(domain, role))
                return self.manual_costing.profit(domain, self.periods[role], margin)
            return Point(refs=revenue.refs, reason="full_pnl_unavailable")
        cost = self.cost(domain, role)
        if key == "cost":
            return cost
        margin = difference(revenue, cost)
        return margin if key == "gross_margin" else ratio(margin, revenue, percent=True)

    def aggregate(self, domains, role, key) -> Point:
        coverage = self.coverage(domains, role)
        if coverage.value is None:
            return coverage
        if key == "revenue":
            return coverage
        cost = total(tuple(self.cost(domain, role) for domain in domains))
        if key == "cost":
            return cost
        margin = difference(coverage, cost)
        if key == "gross_margin":
            return margin
        if key == "margin_percent":
            return ratio(margin, coverage, percent=True)
        return Point(refs=coverage.refs, reason="full_pnl_unavailable")

    def series(
        self,
        section,
        key,
        getter,
        *,
        channel=None,
        dimension=None,
        tag="main",
        roles=None,
    ) -> MetricSeries:
        points = {}
        unit = METRIC_SPECS[key][1]
        for role in roles or tuple(self.periods):
            point = getter(role)
            places = (
                self.context.policy.money_places
                if unit in MONETARY_UNITS
                else RATIO_PLACES
            )
            points[role] = ReportMetric(
                id=_id(
                    section,
                    tag,
                    key,
                    channel,
                    dimension.id if dimension else "all",
                    role,
                ),
                definition_id=key,
                unit=unit,
                value=rounded(point.value, places) if point.value is not None else None,
                currency=DEMO_CURRENCY if unit in MONETARY_UNITS else None,
                period=self.periods[role],
                methodology_version=self.context.methodology_version,
                channel=channel,
                dimension=dimension,
                data_status="complete" if point.value is not None else "unavailable",
                reason=point.reason,
                source_refs=point.refs,
            )
        for role in ("previous", "year_ago"):
            if role in points:
                points[f"{role}_change"] = compare(points["current"], points[role])
        return MetricSeries(**points)

    def summary(self):
        domains = self.inputs.expected_channels
        payload = SummaryPayload(
            total_channels=domains,
            series=tuple(
                self.series(
                    SectionId.SUMMARY,
                    key,
                    lambda role, key=key: self.aggregate(domains, role, key),
                    roles=("current",),
                )
                for key in ECONOMIC_METRICS
            ),
            previous_channels=self.inputs.comparable_channels.previous,
            year_ago_channels=self.inputs.comparable_channels.year_ago or (),
        )
        changes = {}
        for role in ("previous", "year_ago"):
            if role not in self.periods:
                continue
            selected = getattr(self.inputs.comparable_channels, role) or ()
            dimension = DimensionRef(
                kind="coverage",
                id=f"comparable-{role}",
                label=f"Сопоставимый состав: {role}",
            )
            changes[f"comparable_{role}"] = tuple(
                self.series(
                    SectionId.SUMMARY,
                    key,
                    lambda period, key=key, selected=selected: self.aggregate(
                        selected, period, key
                    ),
                    dimension=dimension,
                    tag=role,
                    roles=("current", role),
                )
                for key in ("revenue", "gross_margin")
            )
        return payload.model_copy(update=changes)

    def channel_rows(self, section, domains, keys):
        return tuple(
            ChannelRow(
                channel=domain,
                series=tuple(
                    self.series(
                        section,
                        key,
                        lambda role, key=key, domain=domain: self.channel_point(
                            domain, role, key
                        ),
                        channel=domain,
                    )
                    for key in keys
                ),
            )
            for domain in domains
        )

    def retail(self):
        section = SectionId.RETAIL
        entities = {
            e.entity.id: e.entity
            for role in self.periods
            if (r := self.source(ChannelId.RETAIL, role)) and r.data
            for e in r.data.entities
            if e.entity.kind == "store"
        }
        # Активный магазин может не иметь ни одного чека.
        for role in self.periods:
            result = self.source(ChannelId.RETAIL, role)
            if result and result.data and result.data.active_store_ids is not None:
                for id_ in result.data.active_store_ids:
                    entities.setdefault(
                        id_, DimensionRef(kind="store", id=id_, label=id_)
                    )
        payload = RetailPayload(
            series=tuple(
                self.series(
                    section,
                    key,
                    lambda role, key=key: self.input_point(ChannelId.RETAIL, role, key),
                    channel=ChannelId.RETAIL,
                )
                for key in RETAIL_METRICS
            ),
            stores=tuple(
                EntityRow(
                    entity=entity,
                    series=tuple(
                        self.series(
                            section,
                            key,
                            lambda role, key=key, entity=entity: self.input_point(
                                ChannelId.RETAIL, role, key, entity
                            ),
                            channel=ChannelId.RETAIL,
                            dimension=entity,
                        )
                        for key in RETAIL_METRICS
                    ),
                )
                for entity in sorted(entities.values(), key=lambda e: e.id)
            ),
        )
        changes = {}
        for role in ("previous", "year_ago"):
            if role not in self.periods:
                continue
            current, reference = (
                self.source(ChannelId.RETAIL, "current"),
                self.source(ChannelId.RETAIL, role),
            )
            known = all(
                r
                and r.data
                and r.source.data_status == "complete"
                and r.data.active_store_ids is not None
                for r in (current, reference)
            )
            selected = (
                sorted(
                    set(current.data.active_store_ids)
                    & set(reference.data.active_store_ids)
                )
                if known
                else []
            )
            changes[
                "comparable_previous_ids"
                if role == "previous"
                else "comparable_store_ids"
            ] = tuple(selected)
            dimension = DimensionRef(
                kind="coverage",
                id=f"stores-{role}",
                label=f"Общие работающие магазины: {role}",
            )

            def value(period, key, selected=selected, known=known):
                if not known:
                    return Point(reason="active_store_composition_unknown")

                def summed(key):
                    return total(
                        tuple(
                            self.input_point(
                                ChannelId.RETAIL, period, key, entities[id_]
                            )
                            for id_ in selected
                        )
                    )

                if key == "average_check":
                    return ratio(summed("revenue"), summed("sale_checks"))
                if key == "items_per_check":
                    return ratio(summed("units"), summed("sale_checks"))
                return summed(key)

            changes[f"comparable_{role}"] = tuple(
                self.series(
                    section,
                    key,
                    lambda period, key=key: value(period, key),
                    channel=ChannelId.RETAIL,
                    dimension=dimension,
                    roles=("current", role),
                    tag=f"stores-{role}",
                )
                for key in RETAIL_METRICS
            )
        return payload.model_copy(update=changes)

    def production_point(self, role, key, area=None):
        output = self.input_point("production", role, "output_units", area)
        if key == "output_units":
            return output
        result = self.labor.get(self.periods[role].start)
        refs = references(output, Point(refs=(result.source.id,) if result else ()))
        if output.value is None:
            return Point(refs=refs, reason=output.reason)
        if (
            result is None
            or result.data is None
            or result.source.data_status != "complete"
        ):
            return Point(refs=refs, reason="labor_input_missing")
        production = self.source("production", role).data
        areas = {e.entity.id for e in production.entities if e.entity.kind == "area"}
        if {r.area_id for r in result.data.rows} != areas or any(
            r.currency != DEMO_CURRENCY for r in result.data.rows
        ):
            return Point(refs=refs, reason="labor_area_or_currency_mismatch")
        outputs = total(
            tuple(
                self.input_point("production", role, "output_units", e.entity)
                for e in production.entities
                if e.entity.kind == "area"
            )
        )
        whole = self.input_point("production", role, "output_units")
        if outputs.value != whole.value or outputs.value is None:
            return Point(refs=refs, reason="production_area_total_mismatch")
        rows = [r for r in result.data.rows if area is None or r.area_id == area.id]
        if not rows:
            return Point(refs=refs, reason="labor_area_missing")
        with localcontext() as context:
            context.prec = CALCULATION_PRECISION
            hours = Point(sum((r.hours for r in rows), Decimal(0)), refs)
            labor = Point(
                sum((r.hours * r.hourly_rate for r in rows), Decimal(0)), refs
            )
        if key == "hours":
            return hours
        if key == "estimated_labor":
            return labor
        return ratio(output, hours) if key == "productivity" else ratio(labor, output)

    def product_totals(self, role):
        mapping = self.inputs.sku_map
        refs = [mapping.source.id]
        if mapping.source.data_status != "complete" or mapping.data is None:
            return {}, tuple(refs), "sku_mapping_unavailable"
        links = {(r.domain, r.product_id): r for r in mapping.data.links}
        labels, values = {}, {}
        for row in mapping.data.links:
            if row.canonical_id in labels and labels[row.canonical_id] != row.title:
                return {}, tuple(refs), "sku_mapping_conflicting_labels"
            labels[row.canonical_id] = row.title
        coverage = self.coverage((ChannelId.RETAIL, ChannelId.ONLINE), role)
        refs.extend(coverage.refs)
        if coverage.value is None:
            return {}, tuple(dict.fromkeys(refs)), coverage.reason
        with localcontext() as context:
            context.prec = CALCULATION_PRECISION
            for domain in (ChannelId.RETAIL, ChannelId.ONLINE):
                for product in self.source(domain, role).data.products:
                    link = links.get((domain, product.product_id))
                    if link is None or product.currency != DEMO_CURRENCY:
                        return (
                            {},
                            tuple(dict.fromkeys(refs)),
                            "sku_unmapped_or_currency_mismatch",
                        )
                    values[link.canonical_id] = (
                        values.get(link.canonical_id, Decimal(0)) + product.revenue
                    )
        return (
            {id_: (value, labels[id_]) for id_, value in values.items()},
            tuple(dict.fromkeys(refs)),
            None,
        )

    def production(self):
        section = SectionId.PRODUCTION_PRODUCTS
        areas = {
            e.entity.id: e.entity
            for role in self.periods
            if (r := self.source("production", role)) and r.data
            for e in r.data.entities
            if e.entity.kind == "area"
        }
        totals = {role: self.product_totals(role) for role in self.periods}
        current, _, reason = totals["current"]
        top = sorted(current, key=lambda id_: (-current[id_][0], id_))[:TOP_PRODUCTS]
        products = []
        for id_ in top:
            entity = DimensionRef(kind="product", id=id_, label=current[id_][1])

            def value(role, id_=id_):
                values, refs, error = totals[role]
                return (
                    Point(refs=refs, reason=error)
                    if error
                    else Point(values.get(id_, (Decimal(0), ""))[0], refs)
                )

            products.append(
                EntityRow(
                    entity=entity,
                    series=(
                        self.series(
                            section,
                            "revenue",
                            value,
                            dimension=entity,
                            tag="retail-online-goods",
                        ),
                    ),
                )
            )
        payload = ProductionProductsPayload(
            series=tuple(
                self.series(
                    section, key, lambda role, key=key: self.production_point(role, key)
                )
                for key in PRODUCTION_METRICS
            ),
            areas=tuple(
                EntityRow(
                    entity=area,
                    series=tuple(
                        self.series(
                            section,
                            key,
                            lambda role, key=key, area=area: self.production_point(
                                role, key, area
                            ),
                            dimension=area,
                        )
                        for key in PRODUCTION_METRICS
                    ),
                )
                for area in sorted(areas.values(), key=lambda e: e.id)
            ),
            retail_online_top=tuple(products),
            sku_mapping_version=self.inputs.sku_map.data.version if products else None,
        )
        return (
            payload,
            reason,
            tuple(dict.fromkeys(ref for _, refs, _ in totals.values() for ref in refs)),
        )

    def section(self, id_, payload, extra_limits=(), extra_refs=()):
        temporary = SectionResult(
            id=id_,
            title=SECTION_TITLES[id_],
            payload=payload,
            limitations=("building",),
        )
        series = temporary.metric_series()
        metrics = tuple(
            m for s in series for m in (s.current, s.previous, s.year_ago) if m
        )
        refs = tuple(
            dict.fromkeys(
                (*extra_refs, *(ref for m in metrics for ref in m.source_refs))
            )
        )
        limits = list(
            dict.fromkeys((*extra_limits, *(m.reason for m in metrics if m.reason)))
        )
        if self.context.periods.year_ago_reason:
            limits.append(self.context.periods.year_ago_reason)
        facts = []
        for s in series[
            : SUMMARY_FACTS_LIMIT if id_ == SectionId.SUMMARY else FACTS_PER_SECTION
        ]:
            metric = s.current
            caption = METRIC_SPECS[metric.definition_id][0]
            if id_ == SectionId.SUMMARY and not metric.dimension:
                caption = f"Выбранные demo-каналы: {caption}"
            if metric.dimension:
                caption = f"{metric.dimension.label}: {caption}"
            if metric.channel:
                caption = f"{metric.channel}: {caption}"
            caption = caption[:200]
            change = s.previous_change or s.year_ago_change
            points = (metric,)
            title = (
                f"{caption}: {metric.value} {metric.currency or metric.unit}"
                if metric.value is not None
                else f"{caption}: недоступно ({metric.reason[:160]})"
            )
            if change and change.absolute is not None:
                points += (s.previous if s.previous_change else s.year_ago,)
                title += f"; к неделе {points[-1].period.start}"
                title += (
                    f"; изменение {change.absolute}, {change.percent}%"
                    if change.percent is not None
                    else f"; изменение {change.absolute}, процент не определён ({change.reason})"
                )
            facts.append(
                ReportFact(
                    id=_id(id_, "fact", metric.id),
                    kind="observation" if metric.value is not None else "limitation",
                    title=title,
                    metrics=tuple(MetricRef(metric_id=m.id) for m in points),
                    source_refs=tuple(
                        dict.fromkeys(ref for m in points for ref in m.source_refs)
                    ),
                )
            )
        for reason in extra_limits:
            facts.append(
                ReportFact(
                    id=_id(id_, "limitation", reason),
                    kind="limitation",
                    title=reason,
                    source_refs=refs,
                )
            )
        status = (
            "complete"
            if metrics and all(m.value is not None for m in metrics) and not limits
            else "partial"
            if any(m.value is not None for m in metrics)
            else "unavailable"
        )
        return SectionResult(
            id=id_,
            title=SECTION_TITLES[id_],
            status="ready",
            data_status=status,
            payload=payload,
            facts=tuple(facts),
            source_refs=refs,
            limitations=tuple(limits[:30])
            or (() if status == "complete" else ("no_known_metrics",)),
        )

    def build(self, created_at, report_id):
        production, top_reason, top_refs = self.production()
        sections = [
            self.section(
                SectionId.SUMMARY,
                self.summary(),
                ("selected_demo_channels_only; not verified company coverage",),
            ),
            self.section(
                SectionId.CHANNEL_ECONOMICS,
                ChannelEconomicsPayload(
                    rows=self.channel_rows(
                        SectionId.CHANNEL_ECONOMICS, MVP_CHANNELS, ECONOMIC_METRICS
                    )
                ),
            ),
            self.section(SectionId.RETAIL, self.retail()),
            self.section(
                SectionId.MARKETPLACES,
                MarketplacesPayload(
                    expense_series=self.expenses(),
                    rows=self.channel_rows(
                        SectionId.MARKETPLACES,
                        tuple(c for c in ChannelId if c in MARKETPLACE_CHANNELS),
                        MARKETPLACE_METRICS,
                    ),
                ),
                (
                    "Расходы площадок показаны справочно. Для расчёта прибыли нужен отдельный полный реестр.",
                ),
            ),
            self.section(
                SectionId.COMMERCIAL_CHANNELS,
                CommercialChannelsPayload(
                    rows=self.channel_rows(
                        SectionId.COMMERCIAL_CHANNELS,
                        tuple(c for c in ChannelId if c in COMMERCIAL_CHANNELS),
                        COMMERCIAL_METRICS,
                    )
                ),
            ),
            self.section(
                SectionId.PRODUCTION_PRODUCTS,
                production,
                (top_reason,) if top_reason else (),
                top_refs,
            ),
        ]
        definitions = tuple(
            dict.fromkeys(
                s.current.definition_id
                for section in sections
                for s in section.metric_series()
            )
        )
        exclusions = (
            "Все значения mock; computed_from_mock и synthetic_stub различаются по SourceRef.",
            "Розница: нетто возвратов, сертификаты исключены; кофейня входит в выручку, но не в товарный топ.",
            "Общий топ Розницы/ИМ строится по полным товарам и явной SKU-карте, до отбора пяти позиций.",
            "Сложение каналов требует одинаковой семантики/RUB и непересекающихся событий demo-fixture.",
            "Процент изменения: Δ/abs(база) × 100; нулевая база — null. Отношения округляются HALF_UP до 2 знаков.",
            "Ставки и табель относятся к своей неделе; прямой труд — оценка без налогов и надбавок.",
            "Прибыль площадки рассчитывается из выручки, себестоимости и полного синтетического реестра расходов.",
            "Коэффициенты Раска не применяются к demo-себестоимости.",
            "Ozon/ЯМ native-профиль partial; заказы/доставки/начисления не являются подтверждённой реализацией.",
            "Архивные/помеченные документы реальной УНФ не проверены; demo не подтверждает правила live.",
        )
        sections.append(
            SectionResult(
                id=SectionId.METHODOLOGY,
                title=SECTION_TITLES[SectionId.METHODOLOGY],
                status="ready",
                data_status="complete",
                payload=MethodologyPayload(
                    definition_ids=definitions, exclusions=exclusions
                ),
                source_refs=tuple(self.sources),
            )
        )
        assert tuple(s.id for s in sections) == SECTION_ORDER
        return OwnerReport(
            id=report_id or str(uuid4()),
            created_at=created_at,
            context=self.context,
            status="ready",
            data_status="partial",
            sources=tuple(self.sources.values()),
            sections=tuple(sections),
        )

    def expenses(self) -> tuple[MetricSeries, ...]:
        """Сохранить диагностические расходы раздельно по группе и валюте, без P&L."""
        points = []
        for domain in MVP_CHANNELS:
            if domain not in MARKETPLACE_CHANNELS:
                continue
            result = self.source(domain, "current")
            if result is None or result.data is None:
                continue
            for index, expense in enumerate(result.data.expenses):
                available = (
                    result.source.data_status == "complete"
                    and expense.status == "available"
                )
                key = f"expense_{expense.kind}"
                dimension = DimensionRef(
                    kind="coverage",
                    id=_id(domain, expense.group, index),
                    label=expense.group,
                )
                points.append(
                    MetricSeries(
                        current=ReportMetric(
                            id=_id("expense", domain, index),
                            definition_id=key,
                            value=rounded(
                                expense.value, self.context.policy.money_places
                            )
                            if available
                            else None,
                            unit=METRIC_SPECS[key][1],
                            currency=expense.currency,
                            period=self.periods["current"],
                            methodology_version=self.context.methodology_version,
                            channel=domain,
                            dimension=dimension,
                            data_status="complete" if available else "unavailable",
                            reason=None
                            if available
                            else expense.reason or "expense_source_not_complete",
                            source_refs=(result.source.id,),
                        )
                    )
                )
        return tuple(points)


def build_owner_report(
    inputs: DemoInputs, *, created_at: datetime, report_id: str | None = None
) -> OwnerReport:
    """Собрать семь разделов mock-отчёта с проверенными ссылками без I/O и LLM.

    Args:
        inputs: Нормализованные scoped-входы OR-002 с явным покрытием событий,
            SKU-картой, отдельными себестоимостью и табелем. Только mock/demo.
        created_at: Время сборки с часовым поясом; данные источников не обновляет.
        report_id: Необязательный ID нового снимка; сохранение выполняет вызывающий сервис.

    Returns:
        Ready-снимок семи разделов. Общая полнота partial: операционная прибыль,
        Live-проверки недоступны даже в full_demo. Неизвестные значения —
        null с причиной, суммы — Decimal, факты ссылаются на готовые метрики.
        ready означает окончание сборки, не бизнес-приёмку или запись в SQLite.

    Raises:
        ValueError: Входы не относятся к поддержанной mock/demo-методике или
            нарушают связи/периоды/лимиты контрактов. Live не поддерживается.
    """
    from src.reports.owners.constants import METHODOLOGY_VERSION
    from src.reports.owners.policies import load_demo_policy

    # В том числе повторная проверка связей после недоверенного model_copy.
    inputs = DemoInputs.model_validate(inputs.model_dump(mode="python"))
    if (
        inputs.context.mode != "mock"
        or inputs.context.methodology_version != METHODOLOGY_VERSION
    ):
        raise ValueError("Сборщик поддерживает только owners demo mock")
    if inputs.context.policy != load_demo_policy():
        raise ValueError("Неподдержанная политика: нужен отдельный сборщик/версия")
    return _Builder(inputs).build(created_at, report_id)
