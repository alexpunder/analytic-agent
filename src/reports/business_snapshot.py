"""Сбор единой базы исследования из отчёта, истории продаж и остатков на одну дату."""

from collections import Counter, defaultdict
from datetime import datetime
from uuid import UUID, uuid4

from src.analytics.business_state import BusinessSnapshot, SalesLine
from src.analytics.capacity import capacity_from_reports
from src.analytics.demand_history import WEEK
from src.analytics.linked import adjusted
from src.analytics.sales_projection import Projection, select_forecast
from src.analytics.season import ForecastWindow
from src.core.config import MOSCOW
from src.integrations.marketplaces.rask_live import MARKET_IDS
from src.integrations.onec.odata_planning import (
    CATALOG,
    ODataSettings,
    PlanningProfile,
    _planning_client,
    _Reader,
    odata_report_scope_key,
)
from src.integrations.onec.odata_production import production_area
from src.reports.assortment import latest, save_version
from src.reports.owners.base import ID, Contract
from src.reports.owners.calculations import rounded
from src.reports.portfolio import capture_portfolio, portfolio_history
from src.reports.product_forecast import next_week, selection, store_owner
from src.reports.product_links import ProductLink, link_for, scope
from src.reports.product_planning import merge_demand
from src.tools.calendar import PeriodIssue


class BusinessData(Contract):
    id: ID
    snapshot: BusinessSnapshot
    projections: tuple[Projection, ...]
    excluded: dict[str, int]
    groups: tuple[str, ...] = ()
    articles: tuple[str, ...] = ()

    def volume(self):
        """Суммировать тот же целочисленный план по группам и каналам, только целевые недели."""
        s = self.snapshot
        groups = self.groups or ("Без группы",) * len(s.lines)
        totals = defaultdict(int)
        for row, group in zip(s.lines, groups, strict=True):
            totals[row.channel, group or "Без группы"] += sum(
                int(adjusted(x, 0)) for x in row.units[s.target_offset :]
            )
        return dict(totals)

    def histories(self):
        if len(self.projections) != len(self.snapshot.lines):
            raise ValueError("Отсутствует часть истории")
        return {
            r.key: p.history
            for r, p in zip(self.snapshot.lines, self.projections, strict=True)
        }


async def direct_links(rows, settings, profile):
    """Идентичный GUID 1С допускается только при отключённых характеристиках."""
    keys = {UUID(r.key) for r in rows if r.channel not in MARKET_IDS}
    async with _planning_client(settings, None) as client:
        records = await _Reader(settings.endpoint(), client, profile).rows(
            CATALOG, "Ref_Key", keys
        )
    return {r["Ref_Key"] for r in records if not r["ИспользоватьХарактеристики"]}


async def linked_rows(store, report, catalog, settings, profile, excluded):
    """Подтвердить раздельные источники по кабинету и идентификаторам, исключить неоднозначные пары."""
    eligible = [
        r
        for r in catalog.rows
        if r.channel not in catalog.incomplete
        and not r.coverage
        and r.units is not None
    ]
    excluded["неполные строки"] = len(catalog.rows) - len(eligible)
    simple = await direct_links(eligible, settings, profile)
    pairs = []
    for row in eligible:
        if row.channel not in MARKET_IDS and row.key in simple:
            link = ProductLink(
                id=row.uid,
                item=UUID(row.key),
                label=row.label,
                evidence="Прямой GUID 1С без характеристик",
            )
        else:
            link = await link_for(store, report, row) if row.article else None
        if not link:
            excluded["нет связи с 1С"] += 1
            continue
        pairs.append((row, link))
    counts = Counter((k.item, k.characteristic, r.channel) for r, k in pairs)
    for r, k in pairs:
        if counts[k.item, k.characteristic, r.channel] > 1:
            excluded["неоднозначная связь"] += 1
        else:
            yield r, k


def projections(report, catalog, pairs, history, origin, window, excluded):
    """Сохранить полную траекторию до цели. Итог сезона начинается после подготовки."""
    horizon = window.horizon + window.lead if window else 4
    entries = []
    for row, link in pairs:
        points = history[row.channel, row.key]
        if window:
            method, values, scores, prep = window.project(points)
            values = {**prep, **values}
        else:
            method, values, scores = select_forecast(points, origin, horizon)
        if not method:
            excluded["нет окончания ряда"] += 1
            continue
        verified = None
        if not window and row.channel not in catalog.incomplete:
            from src.reports.historical_evidence import apply_verified, lookup

            score = lookup(
                report, row.channel, selection(row, "product", horizon), origin, horizon
            )
            method, values, verified = apply_verified(
                points, origin, horizon, method, values, score
            )
        projection = Projection(
            validation=verified,
            id=str(uuid4()),
            report_id=report.id,
            catalog_id=catalog.id,
            key=selection(row, "product", horizon),
            label=row.label,
            level="product",
            channel=row.channel,
            captured=datetime.now(MOSCOW),
            cutoff=origin,
            horizon=horizon,
            method=method,
            history=points,
            predictions=values,
            scores=scores,
        )
        entries.append((row, link, projection))
    return entries


def assemble(report, catalog, entries, inputs, previous, excluded, offset=0):
    """Использовать оценку цены и затрат за единицу только по положительному объёму."""
    lines = []
    areas = {}
    notes = [
        "План по продажам нетто. Потерянный спрос и возврат на склад не измерены.",
        "Цены и себестоимость положительных продаж сохранены на уровне исходного отчёта.",
        "Распределение до отгрузки. Сроки доставки в каналы без данных условно нулевые.",
    ]
    if not inputs.target:
        notes.append("Общий складской пул без подтверждения перемещений.")
    if not inputs.control or inputs.control.state != "matched":
        notes.append("Нужна сверка движений и состава выпуска.")
    for row, link, pr in entries:
        sku = f"{link.item}:{link.characteristic}"
        item = inputs.items[sku]
        areas[sku] = production_area(item.label, None)
        units = tuple(pr.predictions[k] for k in sorted(pr.predictions))

        def rate(value, q=row.units):
            return (
                rounded(value / q, 8)
                if q and q > 0 and value is not None and value >= 0
                else None
            )

        lines.append(
            SalesLine(
                sku=sku,
                channel=row.channel,
                units=units,
                price=rate(row.revenue),
                cost=rate(row.cost),
                fee=rate(row.expenses),
            )
        )
    if not lines:
        raise PeriodIssue("Нет подтверждённых товаров с актуальной историей.")
    if any(s.issues or s.excluded_receipts for s in inputs.stock.values()):
        notes.append(
            "Часть сроков или ожидаемых поступлений не подтверждена. Проверяйте доступность по складу."
        )
    invalid = sum(
        issue.startswith("Не подтверждён пересчёт единиц состава")
        for issue in inputs.issues
    )
    if invalid:
        notes.append(
            f"По {invalid} составам нет подтверждённого пересчёта единиц. По ним новый выпуск исключён."
        )
    if any(r.sku not in inputs.recipes for r in lines):
        notes.append("Для позиций без состава учтён только доступный запас.")
    if any(r.channel in MARKET_IDS for r in lines):
        notes.append(
            "Остатки площадок не прибавлены к запасу 1С без подтверждения раздельного хранения."
        )
    if any(excluded.values()):
        notes.append(
            "Частичный ассортимент. Результат ограничен подтверждёнными строками."
        )
    capacity = capacity_from_reports(
        previous, areas, inputs.stock_at, len(lines[0].units)
    )
    ident = str(uuid4())
    series = tuple(pr for _, _, pr in entries)
    snapshot = BusinessSnapshot(
        id=ident,
        report_id=report.id,
        catalog_id=catalog.id,
        forecast_ids=tuple(p.id for p in series),
        inputs=inputs,
        lines=tuple(lines),
        target_offset=offset,
        assumptions=tuple(notes),
        capacity=capacity,
    )
    return BusinessData(
        id=ident,
        snapshot=snapshot,
        projections=series,
        excluded=dict(excluded),
        groups=tuple(r.group for r, _, _ in entries),
        articles=tuple(r.article for r, _, _ in entries),
    )


async def prepare(app, store, report, catalog, season, notify, *, refresh=False):
    """Получить или восстановить из локального архива входы для связанного расчёта."""
    if catalog.report_id != report.id or report.context.owner_id != store_owner(store):
        raise PeriodIssue("Сводка и каталог принадлежат разным версиям.")
    key = catalog.id + ("/season" if season else "/four")
    if not refresh:
        saved = await latest(store, report.id, "business", key, BusinessData)
        if (
            saved
            and saved.snapshot.report_id == report.id
            and saved.snapshot.catalog_id == catalog.id
        ):
            return saved
    origin = next_week(report)
    today = datetime.now(MOSCOW).date()
    if origin != today.fromordinal(today.toordinal() - today.weekday()):
        raise PeriodIssue(
            "Для этой даты нет сохранённых остатков и норм. Откройте сводку за последнюю закрытую неделю."
        )
    if not app.production_planning_enabled or not app.production_profile_path:
        raise PeriodIssue(
            "Для совместного расчёта нужен локальный профиль планирования 1С."
        )
    settings = ODataSettings()
    profile = PlanningProfile.model_validate_json(
        app.resolve_path(app.production_profile_path).read_bytes()
    )
    if (
        not settings.enabled
        or profile.publication_scope != scope(report)
        or scope(report) != odata_report_scope_key(settings)
    ):
        raise PeriodIssue("Для расчёта нужен тот же профиль 1С, что и у сводки.")
    try:
        window = ForecastWindow.season(origin) if season else None
    except ValueError as exc:
        raise PeriodIssue(
            "До конца следующего сезона больше 52 недель. Для сравнения откройте сохранённое июньское исследование или выберите четыре недели."
        ) from exc
    notify("Сверяю состав ассортимента и характеристики 1С…")
    excluded = Counter()
    pairs = [
        p
        async for p in linked_rows(store, report, catalog, settings, profile, excluded)
    ]
    if not pairs:
        raise PeriodIssue("Нет подтверждённых связей товаров с 1С.")
    data, issues = await portfolio_history(
        store,
        report,
        [r for r, _ in pairs],
        origin - 104 * WEEK,
        origin,
        refresh=refresh,
        progress=notify,
    )
    notify("Рассчитываю прогнозы по связанным товарам…")
    import asyncio

    entries = await asyncio.to_thread(
        projections, report, catalog, pairs, data, origin, window, excluded
    )
    if not entries:
        raise PeriodIssue("Нет данных продаж на дату отсечения.")
    if issues:
        excluded["неполные недели РАСК"] = len(issues)
    forecast = merge_demand(entries, datetime.now(MOSCOW))
    notify(f"Сверяю остатки и состав для {len(forecast.series)} изделий…")
    rejected = {}
    inputs = await capture_portfolio(
        settings,
        forecast,
        profile,
        rejected=rejected,
        notify=notify,
        store=store,
        report_id=report.id,
        refresh=refresh,
    )
    if rejected:
        accepted = [
            (row, link, p)
            for row, link, p in entries
            if f"{link.item}:{link.characteristic}" not in rejected
        ]
        excluded["не подтверждены единицы, состав или карточка 1С"] = len(
            entries
        ) - len(accepted)
        entries = accepted
    previous = []
    for ref in await store.recent_ready(all_versions=True):
        if ref.period.end >= origin or (origin - ref.period.end).days > 91:
            continue
        r = await store.get(ref.id)
        if r and r.context.bindings == report.context.bindings:
            previous.append(r)
    bundle = assemble(
        report,
        catalog,
        entries,
        inputs,
        previous,
        excluded,
        window.lead if window else 0,
    )
    await save_version(store, report.id, "business", key, bundle)
    return bundle
