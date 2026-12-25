"""Пригодность входов по позициям. Только чтение проверенного локального архива."""

from collections import Counter, defaultdict
from datetime import date
from uuid import UUID

from src.analytics.production_plan import PlanningInputs
from src.integrations.onec.odata_planning import (
    CATALOG,
    SPEC,
    ODataSettings,
    PlanningProfile,
    _planning_client,
    _Reader,
    _valid_spec,
    odata_report_scope_key,
)
from src.reports.assortment import Catalog
from src.reports.owners.base import Contract
from src.validation.coverage import DAY, DIRECT, WEEK
from src.validation.series import build_series


class Readiness(Contract):
    channel: str
    item: str
    group: str
    characteristic: str | None
    observed: int
    gaps: int
    zeros: int
    first: date | None
    last: date | None
    spec_candidates: int | None
    blockers: dict[str, str]

    @property
    def eligible(self):
        return [k for k in CAPABILITIES if k not in self.blockers]


CAPABILITIES = (
    "sales",
    "forecast",
    "margin",
    "inventory",
    "output",
    "materials",
    "capacity",
    "optimization",
)


def assess(
    row, points, *, complete, end, specs=None, variant=None, inputs=None, capacity=False
):
    """Проверить минимальные основания на дату. Пригодность ряда не означает точность."""
    points = {k: v for k, v in points.items() if k <= end}
    first, last = min(points, default=None), max(points, default=None)
    blockers = {}
    if row.units is None or not complete or row.key.startswith("unassigned/"):
        blockers["sales"] = "Нет сопоставимой полной товарной строки"
    if "sales" in blockers or last != end or not points:
        blockers["forecast"] = "Нет подтверждённого конца ряда или сверки канала"
    if "sales" in blockers or row.cost is None:
        blockers["margin"] = "Нет полной строки с себестоимостью"
    sku = (
        f"{row.key}:{variant}"
        if variant is not None and row.channel in DIRECT
        else None
    )
    stock = (
        inputs.stock.get(sku)
        if inputs and sku and inputs.stock_at == end + WEEK
        else None
    )
    if row.stock is None and (not stock or stock.physical is None):
        blockers["inventory"] = "Нет остатка на дату"
    if not sku:
        blockers["output"] = "Не подтверждены товар и характеристика 1С"
    elif not stock or stock.physical is None or sku not in inputs.recipes:
        blockers["output"] = "Нет проверенного состава или остатка на дату"
    elif "forecast" in blockers:
        blockers["output"] = blockers["forecast"]
    if "output" in blockers:
        blockers["materials"] = blockers["output"]
    else:
        visited = set()
        todo = [sku]
        while todo:
            parent = todo.pop()
            if parent in visited:
                continue
            visited.add(parent)
            if parent in inputs.recipes:
                for c in inputs.recipes[parent].components:
                    if (
                        c.key not in inputs.stock
                        or inputs.stock[c.key].physical is None
                    ):
                        blockers["materials"] = "Неизвестен остаток компонента"
                    todo.append(c.key)
    if not capacity:
        blockers["capacity"] = "Нет подтверждённой или расчётной мощности"
    if blockers:
        blockers["optimization"] = "Ограничения требуют уточнения"
    return Readiness(
        channel=row.channel,
        item=row.key,
        group=row.group,
        characteristic=str(variant) if variant is not None else None,
        observed=len(points),
        gaps=(last - first) // WEEK + 1 - len(points) if first else 0,
        zeros=sum(v == 0 for v in points.values()),
        first=first,
        last=last,
        spec_candidates=specs,
        blockers=blockers,
    )


async def inventory(
    keys, profile: PlanningProfile, settings: ODataSettings, *, transport=None
):
    """Прочитать только справочные поля 1С через ограниченный GET. Возвращает кандидатов."""
    if not settings.enabled or profile.publication_scope != odata_report_scope_key(
        settings
    ):
        raise ValueError("Несовместимая область 1С")
    async with _planning_client(settings, transport) as client:
        reader = _Reader(settings.endpoint(), client, profile)
        return {
            "spec": await reader.rows(SPEC, "Owner_Key", keys),
            "items": await reader.rows(CATALOG, "Ref_Key", keys),
        }


def summarize(rows):
    """Посчитать доли от одного и того же перечня строк, включая неполные."""
    return dict(
        rows=len(rows),
        **{k: sum(k in row.eligible for row in rows) for k in CAPABILITIES},
    )


def audit(run, period, parts):
    """Сверить версию каталога с подтверждёнными входами без изменения архива."""
    block = run.read(period)
    catalog = Catalog.model_validate(block["catalog"])
    ctx = block["report"]["context"]
    scope = next(b["scope_id"] for b in ctx["bindings"] if b["key"] == "retail-odata")
    monday = date.fromisoformat(ctx["periods"]["current"]["start"])
    if (
        monday.weekday()
        or date.fromisoformat(ctx["periods"]["current"]["end"]) != monday + WEEK - DAY
    ):
        raise ValueError("Нужна полная неделя")
    profile = PlanningInputs.model_validate(run.read("fresh"))
    history = {
        (s.channel, s.key): s.points
        for s in build_series(run)
        if s.level == "product" and s.channel in DIRECT
    }
    items = {}
    specs = Counter()
    for part in parts:
        if part["scope"] != scope or part["sealed"] != run.meta["sealed"]:
            raise ValueError("Пакет другой публикации или архива")
        for r in part["items"]:
            key = r["Ref_Key"]
            if key in items or key not in part["keys"]:
                raise ValueError("Дубль или посторонняя позиция")
            items[key] = r
        for r in part["spec"]:
            key = r["Owner_Key"]
            if key not in part["keys"]:
                raise ValueError("Посторонняя спецификация")
            if _valid_spec(r, f"{key}:{UUID(int=0)}"):
                specs[key] += 1
    rows = []
    for p in catalog.rows:
        variant = (
            UUID(int=0)
            if p.channel in DIRECT
            and p.key in items
            and not items[p.key]["ИспользоватьХарактеристики"]
            else None
        )
        rows.append(
            assess(
                p,
                history.get((p.channel, p.key), {}),
                complete=p.channel not in catalog.incomplete,
                end=monday,
                specs=specs[p.key] if variant is not None else None,
                variant=variant,
                inputs=profile,
            )
        )
    links = defaultdict(set)
    for row in rows:
        if (
            row.characteristic
            and row.spec_candidates == 1
            and "forecast" not in row.blockers
        ):
            links[row.item].add(row.channel)
    return rows, {
        "scope": summarize(rows),
        "channels": {
            ch: summarize([r for r in rows if r.channel == ch])
            for ch in sorted({r.channel for r in rows})
        },
        "items": len(items),
        "single_spec": sum(
            specs[k] == 1
            for k, v in items.items()
            if not v["ИспользоватьХарактеристики"]
        ),
        "multiple_channels_single_spec": sum(len(v) > 1 for v in links.values()),
    }
