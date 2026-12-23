"""Версии товарных отчётов в архиве владельца. Отчёт по каналу не зависит от строк SKU."""

import hashlib
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

from pydantic import AwareDatetime, Field

from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.marketplaces.rask_api import WEEKLY_FIELDS
from src.integrations.marketplaces.rask_data import RaskError, sum_values
from src.integrations.marketplaces.rask_live import LiveRask, decode_record, parse_day
from src.reports.owners.base import ID, Contract, Exact
from src.reports.owners.calculations import rounded
from src.reports.owners.constants import ChannelId, SectionId


class Product(Contract):
    channel: ChannelId
    key: str
    label: str
    article: str = ""
    group: str = ""
    units: Exact | None = None
    revenue: Exact
    returned: Exact | None = None
    orders: Exact | None = None
    cost: Exact | None = None
    expenses: Exact | None = None
    profit: Exact | None = None
    stock: Exact | None = None
    daily: dict[date, Exact] = Field(default_factory=dict)
    daily_units: dict[date, Exact] = Field(default_factory=dict)
    intervals: dict[date, tuple[date, Exact, Exact]] = Field(default_factory=dict)
    coverage: str = ""

    @property
    def margin(self):
        return rounded(self.revenue - self.cost) if self.cost is not None else None

    @property
    def price(self):
        return rounded(self.revenue / self.units) if self.units else None

    @property
    def margin_percent(self):
        return (
            rounded(self.margin * 100 / self.revenue)
            if self.margin is not None and self.revenue
            else None
        )

    @property
    def uid(self):
        return hashlib.sha256(f"{self.channel}/{self.key}".encode()).hexdigest()[:24]


class Catalog(Contract):
    id: ID
    report_id: ID
    captured: AwareDatetime
    rows: tuple[Product, ...]
    warnings: tuple[str, ...] = ()
    incomplete: tuple[ChannelId, ...] = ()


def from_onec(sales):
    return [
        Product(
            channel=s.channel,
            key=str(s.item),
            label=s.label,
            article=s.article,
            group=s.group,
            units=s.units,
            revenue=s.revenue,
            returned=s.returned,
            cost=s.cost,
            daily=s.daily,
            daily_units=s.daily_units,
        )
        for s in sales
        if s.kind == "Запас"
        and s.units is not None
        and s.label.strip().casefold() not in {"диффузор", "свеча ароматическая"}
    ]


def market_products(channel, rows, start, end):
    grouped = defaultdict(list)
    for n, row in enumerate(rows):
        key = str(row.get("artikulPostavschika") or "").strip() or f"unassigned/{n}"
        if not key or len(key) > 250:
            raise RaskError("Нет устойчивого артикула продавца")
        grouped[key].append(row)
    result = []
    for article, group in grouped.items():
        values = sum_values(
            [decode_record(r, WEEKLY_FIELDS) for r in group], same_date=True
        )
        days = defaultdict(Decimal)
        for row in group:
            seen = set()
            for item in row.get("dynamicParams", []):
                d = parse_day(item["dateDay"])
                if d in seen:
                    raise RaskError("Дублирование даты в карточке")
                seen.add(d)
                if start <= d <= end and "realizatsiyaDoSppSum" in item:
                    days[d] += Decimal(str(item["realizatsiyaDoSppSum"]))
        expenses = [r.get("vseUslugiSum") for r in group]
        result.append(
            Product(
                channel=channel,
                key=article,
                article=group[0].get("artikulPostavschika") or "",
                label=group[0].get("naimenovanie")
                or (
                    article
                    if not article.startswith("unassigned/")
                    else "Без привязки к артикулу"
                ),
                group=group[0].get("predmet") or "",
                units=values.realized_units,
                revenue=values.revenue,
                returned=values.returned_units,
                orders=values.orders_units,
                cost=values.cost,
                profit=values.profit,
                stock=values.stock,
                daily=dict(days),
                expenses=rounded(sum(expenses, Decimal(0)))
                if all(type(x) in (int, Decimal) for x in expenses)
                else None,
            )
        )
    return result


def abc(rows):
    """ABC по положительной выручке в выбранной группе."""
    total = sum(max(r.revenue, 0) for r in rows)
    running = Decimal(0)
    classes = {}
    for row in sorted(rows, key=lambda r: (-r.revenue, r.uid)):
        classes[row.uid] = (
            "—"
            if row.revenue <= 0
            else "A"
            if running < total * Decimal(".8")
            else "B"
            if running < total * Decimal(".95")
            else "C"
        )
        running += max(row.revenue, 0)
    return classes


async def save_version(store, report_id, kind, key, model):
    async with store._connect() as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS owner_product_versions(
        scope TEXT,report TEXT,kind TEXT,selection TEXT,version TEXT,payload BLOB,
        PRIMARY KEY(scope,report,kind,selection,version))""")
        await db.execute(
            "INSERT INTO owner_product_versions VALUES (?,?,?,?,?,?)",
            (store.scope, report_id, kind, key, model.id, model.model_dump_json()),
        )
        await db.commit()


async def latest(store, report_id, kind="catalog", key="", model=Catalog, version=None):
    async with store._read() as db:
        if (
            not db
            or not await (
                await db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='owner_product_versions'"
                )
            ).fetchone()
        ):
            return None
        row = await (
            await db.execute(
                """SELECT payload FROM owner_product_versions
            WHERE scope=? AND report=? AND kind=? AND selection=? AND (? IS NULL OR version=?) ORDER BY rowid DESC LIMIT 1""",
                (store.scope, report_id, kind, key, version, version),
            )
        ).fetchone()
        return model.model_validate_json(row[0]) if row else None


def seller_scope(report):
    return {
        b.domain: b.scope_id.split("/")[0]
        for b in report.context.bindings
        if b.key.startswith("rask-")
        and b.provider.endswith("-live")
        and not b.scope_id.startswith("missing/")
    }


async def collect_catalog(store, report_id, *, progress=None):
    report = await store.get(report_id)
    if not report or report.status != "ready":
        raise ValueError("Нет готового отчёта")
    period = report.context.periods.current
    rows = from_onec(await store.products(report_id))
    notes = []
    incomplete = []
    if not rows:
        notes.append(
            "Нет сохранённых товарных строк 1С. Обновите сводку для выбранного периода."
        )
    expected = {
        (s.current.channel, s.current.definition_id): s.current.value
        for section in report.sections
        if section.id == SectionId.MARKETPLACES
        for s in section.metric_series()
        if not s.current.dimension
    }
    sellers = seller_scope(report)
    if sellers:
        settings = MarketplaceSettings()
        if settings.rask_mode != "live":
            raise RaskError("Включите рабочее подключение РАСК")
        async with LiveRask(settings.rask_api_key) as api:
            access = await api.sellers()
            for market, seller in sellers.items():
                if progress:
                    progress(f"Читаем все страницы · {market}")
                try:
                    if access.get(market) != seller:
                        raise RaskError("Кабинет отличается от сводки")
                    raw = await api.products(market, seller, period.start, period.end)
                    if not raw:
                        raise RaskError("Нет товарных строк за период")
                    items = market_products(market, raw, period.start, period.end)
                    rows.extend(items)
                    if missing := sum(not r.article for r in items):
                        notes.append(
                            f"{market} · без артикула {missing} строк. Они показаны отдельно."
                        )
                    for metric, attr, unit in (
                        ("revenue", "revenue", "₽"),
                        ("realized_units", "units", "шт."),
                    ):
                        reference = expected.get((market, metric))
                        if reference is None or any(
                            getattr(r, attr) is None for r in items
                        ):
                            notes.append(f"{market} · нет базы для сверки {unit}")
                            incomplete.append(market)
                        elif diff := sum(getattr(r, attr) for r in items) - reference:
                            notes.append(
                                f"{market} · сумма товаров отличается от сводки на {diff:+.2f} {unit} Возможна неполная история."
                            )
                            incomplete.append(market)
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    incomplete.append(market)
                    notes.append(
                        f"{market} · {str(exc) if isinstance(exc, RaskError) else 'Не удалось проверить товарную детализацию'}"
                    )
    else:
        notes.append("Для артикулов площадок нужна сводка из рабочего API РАСК.")
    catalog = Catalog(
        id=str(uuid4()),
        report_id=report.id,
        captured=datetime.now(UTC),
        rows=tuple(rows),
        warnings=tuple(notes),
        incomplete=tuple(dict.fromkeys(incomplete)),
    )
    await save_version(store, report_id, "catalog", "", catalog)
    return catalog


async def historical_article(store, report, market, article=None):
    """Справочник или отдельная версия карточки, независимо от глубины отчёта по артикулам."""
    from src.integrations.marketplaces.rask_live import combine

    settings = MarketplaceSettings()
    seller = seller_scope(report).get(market)
    if not seller or settings.rask_mode != "live":
        raise RaskError("Нет кабинета РАСК для этого снимка")
    async with LiveRask(settings.rask_api_key) as api:
        if (await api.sellers()).get(market) != seller:
            raise RaskError("Изменился кабинет РАСК")
        options = await api.articles(market, seller)
        if article is None:
            return options
        if article not in options:
            raise RaskError("Неизвестный артикул в этом кабинете")
        p = report.context.periods.current
        parts = await api.weekly(market, seller, p.start, p.end, article=article)
    if not parts:
        raise RaskError("Нет подтверждённых недель по артикулу в выбранном периоде")
    total = combine(parts, p.start, p.end)
    covered = sum((stop - first).days + 1 for first, (stop, _) in parts.items())
    note = f"РАСК по неделям · охвачено {covered} из {(p.end - p.start).days + 1} дней."
    if total is None:
        note += " Итоги только по доступным отрезкам. Пропуски не равны нулю."
        total = sum_values([parts[d][1] for d in sorted(parts)])
    item = Product(
        channel=market,
        key=article,
        article=article,
        label=article,
        revenue=total.revenue,
        units=total.realized_units,
        cost=total.cost,
        orders=total.orders_units,
        returned=total.returned_units,
        profit=total.profit,
        stock=total.stock if max(d for d, _ in parts.values()) == p.end else None,
        intervals={a: (b, v.revenue, v.realized_units) for a, (b, v) in parts.items()},
        coverage=note,
    )
    card = Catalog(
        id=str(uuid4()),
        report_id=report.id,
        captured=datetime.now(UTC),
        rows=(item,),
        warnings=(note,),
        incomplete=(market,) if covered != (p.end - p.start).days + 1 else (),
    )
    await save_version(store, report.id, "article", market, card)
    return card
