"""Узкие проверенные проекции OData для расчёта плана выпуска и сырья."""

import asyncio
import hashlib
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched
from urllib.parse import quote, urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, field_validator

from src.analytics.demand_forecast import DemandForecast, Method, build_demand_forecast
from src.analytics.production_plan import (
    Component,
    Item,
    Lot,
    PlanningInputs,
    Receipt,
    Recipe,
    Stock,
)
from src.integrations.onec.client import OneCError, decode_json_object
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_demand import (
    MAX_PILOT_ITEMS,
    read_odata_demand_history,
)
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.base import ID, Contract

EMPTY = UUID(int=0)
MOSCOW = ZoneInfo("Europe/Moscow")
CLASSIFIER = "Catalog_КлассификаторЕдиницИзмерения"
PACK = "Catalog_ЕдиницыИзмерения"
CATALOG = "Catalog_Номенклатура"
SPEC = "Catalog_Спецификации"
COMPOSITION = SPEC + "_Состав"
ASSEMBLY = "Document_СборкаЗапасов"
PROD_ORDER = "Document_ЗаказНаПроизводство"
BUY_ORDER = "Document_ЗаказПоставщику"
STOCK = "AccumulationRegister_ЗапасыНаСкладах"
NEED = "AccumulationRegister_ПотребностьВЗапасах"
TO_MAKE = "AccumulationRegister_ЗаказыНаПроизводство"
TO_BUY = "AccumulationRegister_ЗаказыПоставщикам"
KEYS = ("Организация_Key", "Номенклатура_Key")
ITEM_KEY = ("Номенклатура_Key", "Характеристика_Key")
UNITS = ("ЕдиницаИзмерения", "ЕдиницаИзмерения_Type")
BASE_HEADER = ("Ref_Key", "Date", "Posted", "DeletionMark")
AMOUNT = "КоличествоBalance"
COLLECTIONS = {
    CATALOG: (
        "Ref_Key",
        "Description",
        "ЕдиницаИзмерения_Key",
        "ИспользоватьХарактеристики",
        "СрокПополнения",
    ),
    CLASSIFIER: ("Ref_Key", "Code", "Description"),
    PACK: (
        "Ref_Key",
        "Коэффициент",
        "ЕдиницаИзмеренияПоКлассификатору_Key",
        "ЕдиницаИзмеренияВладельца_Key",
        "DeletionMark",
    ),
    SPEC: (
        "Ref_Key",
        "Owner_Key",
        "ХарактеристикаПродукции_Key",
        "DeletionMark",
        "Недействителен",
        "ЭтоШаблон",
        "ИспользуетсяРасширение",
        "DataVersion",
    ),
    COMPOSITION: (
        "Ref_Key",
        "LineNumber",
        *ITEM_KEY,
        *UNITS,
        "Спецификация_Key",
        "Количество",
        "КоличествоПродукции",
        "ТипСтрокиСостава",
        "ФормулаНоменклатура",
        "ФормулаХарактеристика",
        "ФормулаКоличество",
        "ИспользуетсяРасширение",
        "ИспользуетсяСопоставление",
    ),
    ASSEMBLY: (*BASE_HEADER, "Организация_Key", "ВидОперации"),
    ASSEMBLY + "_Продукция": ("Ref_Key", "LineNumber", *ITEM_KEY, "Спецификация_Key"),
    PROD_ORDER: (
        *BASE_HEADER,
        "Организация_Key",
        "Финиш",
        "ЗаказПокупателя_Key",
        "УдалитьЗакрыт",
    ),
    BUY_ORDER: (
        *BASE_HEADER,
        "Организация_Key",
        "ДатаПоступления",
        "ЗаказПокупателя_Key",
        "УдалитьЗакрыт",
    ),
    BUY_ORDER + "_Запасы": (
        "Ref_Key",
        "LineNumber",
        *ITEM_KEY,
        "Количество",
        "ДатаПоступления",
        *UNITS,
    ),
}
BALANCES = {
    STOCK: (
        *KEYS,
        "Характеристика_Key",
        "СтруктурнаяЕдиница_Key",
        "Партия_Key",
        "Ячейка_Key",
        AMOUNT,
    ),
    NEED: (
        *KEYS,
        "Характеристика_Key",
        "Склад_Key",
        "ЗаказНаПроизводство_Key",
        "ЗаказПокупателя_Key",
        "ТипДвижения",
        AMOUNT,
    ),
    TO_MAKE: (
        *KEYS,
        "Характеристика_Key",
        "Склад_Key",
        "ЗаказНаПроизводство_Key",
        AMOUNT,
    ),
    TO_BUY: (*KEYS, "Склад_Key", "ЗаказПоставщику_Key", AMOUNT),
}


class PlanningProfile(Contract):
    organizations: tuple[UUID, ...] = Field(min_length=1, max_length=6)
    warehouses: tuple[UUID, ...] = Field(default=(), max_length=30)
    demand_items: tuple[UUID, ...] = Field(default=(), max_length=MAX_PILOT_ITEMS)
    publication_scope: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    recipe_ids: dict[ID, UUID] = Field(default_factory=dict)
    lots: dict[ID, Lot] = Field(default_factory=dict)

    @field_validator("organizations", "warehouses", "demand_items")
    @classmethod
    def unique_keys(cls, keys):
        if any(not key.int for key in keys) or len(set(keys)) != len(keys):
            raise ValueError("В профиле нужны уникальные непустые идентификаторы")
        return keys


async def forecast_from_onec(
    settings: ODataSettings, profile: PlanningProfile, method: Method, horizon: int
) -> DemandForecast:
    """Использовать четыре последние закрытые недели текущего пилота спроса."""
    if (
        profile.publication_scope is not None
        and profile.publication_scope != odata_report_scope_key(settings)
    ):
        raise ODataIssue("planning_profile_scope")
    if not profile.demand_items:
        raise ValueError(
            "Укажите номенклатуру спроса в профиле или передайте готовый прогноз"
        )
    if method == "seasonal_naive":
        raise ValueError(
            "Для сезонного метода передайте готовый прогноз с годовой историей"
        )
    today = datetime.now(MOSCOW).date()
    monday = today - timedelta(days=today.weekday())
    history = await read_odata_demand_history(
        settings, frozenset(profile.demand_items), monday - timedelta(weeks=4), monday
    )
    forecast = build_demand_forecast(
        history, datetime.now(MOSCOW), horizon, require_snapshot=True
    )
    if set(profile.demand_items) - {_key(row.sku)[0] for row in forecast.series}:
        raise ODataIssue("planning_demand_history_incomplete")
    return forecast


def _key(value: str) -> tuple[UUID, UUID]:
    item, variant = value.split(":")
    return UUID(item), UUID(variant)


def _sku(row):
    return f"{UUID(row[ITEM_KEY[0]])}:{UUID(row[ITEM_KEY[1]])}"


def _matches(field, keys):
    return (
        "(" + " or ".join(f"{field} eq guid'{key}'" for key in sorted(set(keys))) + ")"
    )


def _qty(value):
    return (
        Decimal(str(value))
        .quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        .normalize()
    )


class _Reader:
    def __init__(self, base, client, profile):
        self.base = base.rstrip("/")
        self.client = client
        self.profile = profile

    async def _get(self, route, fields, condition=None):
        params = {
            "$format": "json",
            "$select": ",".join(fields),
            "$top": 1001,
            "$inlinecount": "allpages",
        }
        if condition is not None:
            params["$filter"] = condition
        path = quote(route, safe="/$()'=,:")
        url = httpx.URL(
            f"{self.base}/{path}?{urlencode(params, quote_via=quote, safe='$')}"
        )
        request = self.client.build_request(
            "GET", url, headers={"Accept": "application/json"}
        )
        base = httpx.URL(self.base)
        if (
            request.method != "GET"
            or request.content
            or url.scheme != "https"
            or url.host != base.host
            or url.port != base.port
            or not url.path.startswith(base.path + "/")
        ):
            raise ODataIssue("planning_read_only")
        try:
            response = await self.client.send(request, stream=True)
            try:
                if response.status_code != 200:
                    raise ODataIssue("planning_http_error", response.status_code)
                payload = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    if len(payload) + len(chunk) > 1024 * 1024:
                        raise ODataIssue("planning_response_limit")
                    payload.extend(chunk)
            finally:
                await response.aclose()
        except httpx.HTTPError:
            raise ODataIssue("planning_transport") from None
        data = decode_json_object(bytes(payload))
        rows = data.get("value")
        if (
            not isinstance(rows, list)
            or not str(data.get("odata.count")).isdigit()
            or len(rows) != int(data["odata.count"])
            or len(rows) > 1000
            or any(
                k.lower().endswith("nextlink") and value for k, value in data.items()
            )
        ):
            raise ODataIssue("planning_incomplete_collection")
        if any(set(row) != set(fields) for row in rows):
            raise ODataIssue("planning_projection")
        return rows

    async def rows(self, collection, column, keys):
        fields = COLLECTIONS[collection]
        result = []
        for batch in batched(sorted(set(keys)), 12):
            group = await self._get(collection, fields, _matches(column, batch))
            if any(UUID(row[column]) not in batch for row in group):
                raise ODataIssue("planning_outside_scope")
            result.extend(group)
        return result

    async def balances(self, register, keys, day):
        fields = BALANCES[register]
        warehouse = "СтруктурнаяЕдиница_Key" if register == STOCK else "Склад_Key"
        rows = []
        for batch in batched(sorted(set(keys)), 6):
            condition = f"{_matches('Номенклатура_Key', batch)} and {_matches('Организация_Key', self.profile.organizations)}"
            if self.profile.warehouses:
                condition += " and " + _matches(warehouse, self.profile.warehouses)
            arguments = f"Period=datetime'{day}T00:00:00',Condition='{condition.replace(chr(39), chr(39) * 2)}'"
            group = await self._get(f"{register}/Balance({arguments})", fields)
            if any(
                UUID(r["Номенклатура_Key"]) not in batch
                or UUID(r["Организация_Key"]) not in self.profile.organizations
                or (
                    self.profile.warehouses
                    and UUID(r[warehouse]) not in self.profile.warehouses
                )
                for r in group
            ):
                raise ODataIssue("planning_outside_scope")
            rows.extend(group)
        identifiers = [tuple(row[k] for k in fields if k != AMOUNT) for row in rows]
        if len(set(identifiers)) != len(identifiers):
            raise ODataIssue("planning_duplicate_balance")
        return rows


def _valid_spec(row, key):
    return _key(key) == (
        UUID(row["Owner_Key"]),
        UUID(row["ХарактеристикаПродукции_Key"]),
    ) and not (
        row["DeletionMark"]
        or row["Недействителен"]
        or row["ЭтоШаблон"]
        or row["ИспользуетсяРасширение"]
    )


async def _select(reader, roots, before):
    ids = {_key(key)[0] for key in roots}
    records = await reader.rows(SPEC, "Owner_Key", ids)
    outputs = await reader.rows(ASSEMBLY + "_Продукция", "Номенклатура_Key", ids)
    docs = await reader.rows(ASSEMBLY, "Ref_Key", {UUID(r["Ref_Key"]) for r in outputs})
    valid_docs = {
        row["Ref_Key"]: row["Date"]
        for row in docs
        if row["Posted"]
        and not row["DeletionMark"]
        and row["ВидОперации"] == "Сборка"
        and UUID(row["Организация_Key"]) in reader.profile.organizations
        and datetime.fromisoformat(row["Date"]).date() <= before
    }
    chosen, issues = {}, []
    for key in roots:
        options = {UUID(r["Ref_Key"]): r for r in records if _valid_spec(r, key)}
        preferred = reader.profile.recipe_ids.get(key)
        if preferred is None:
            used = [
                (valid_docs[r["Ref_Key"]], UUID(r["Спецификация_Key"]))
                for r in outputs
                if r["Ref_Key"] in valid_docs
                and _sku(r) == key
                and UUID(r["Спецификация_Key"]) in options
            ]
            if used:
                last = max(stamp for stamp, _ in used)
                latest = {id_ for stamp, id_ in used if stamp == last}
                preferred = next(iter(latest)) if len(latest) == 1 else None
            elif len(options) == 1:
                preferred = next(iter(options))
        if preferred in options:
            chosen[key] = options[preferred]
        else:
            issues.append(f"Не выбрана действующая спецификация {key}")
    return chosen, issues


async def _recipes(reader, roots, before):
    selected, issues = await _select(reader, roots, before)
    compositions = {}
    frontier = set(selected)
    for _ in range(10):
        if not frontier:
            return selected, compositions, tuple(issues)
        ids = {UUID(selected[key]["Ref_Key"]): key for key in frontier}
        rows = await reader.rows(COMPOSITION, "Ref_Key", ids)
        if len({(row["Ref_Key"], row["LineNumber"]) for row in rows}) != len(rows):
            raise ODataIssue("planning_duplicate_recipe_line")
        pending = {}
        for key in sorted(frontier):
            card = selected[key]["Ref_Key"]
            lines = [row for row in rows if row["Ref_Key"] == card]
            if (
                any(
                    row["ТипСтрокиСостава"] != "Материал"
                    or row["ИспользуетсяРасширение"]
                    or row["ИспользуетсяСопоставление"]
                    or any(
                        row[name]
                        for name in (
                            "ФормулаКоличество",
                            "ФормулаНоменклатура",
                            "ФормулаХарактеристика",
                        )
                    )
                    for row in lines
                )
                or not lines
            ):
                issues.append(
                    f"Состав {key} требует правил расширения или сопоставления"
                )
                continue
            compositions[key] = lines
            for row in lines:
                child = _sku(row)
                id_ = UUID(row["Спецификация_Key"])
                if not id_.int:
                    continue
                if child in selected:
                    if UUID(selected[child]["Ref_Key"]) != id_:
                        raise ODataIssue("planning_nested_recipe_conflict")
                elif child in pending and pending[child] != id_:
                    raise ODataIssue("planning_nested_recipe_conflict")
                else:
                    pending[child] = id_
        frontier = set(pending)
        loaded = {
            UUID(row["Ref_Key"]): row
            for row in await reader.rows(SPEC, "Ref_Key", pending.values())
        }
        for child, id_ in pending.items():
            if id_ not in loaded or not _valid_spec(loaded[id_], child):
                raise ODataIssue("planning_nested_recipe_unconfirmed")
            selected[child] = loaded[id_]
    raise ODataIssue("planning_recipe_depth")


async def _unit_definitions(reader, items, compositions):
    unit_keys = {UUID(row["ЕдиницаИзмерения_Key"]) for row in items.values()}
    pack_keys = set()
    for lines in compositions.values():
        for row in lines:
            if row[UNITS[1]] == "StandardODATA." + PACK:
                pack_keys.add(UUID(row[UNITS[0]]))
    units = {
        UUID(row["Ref_Key"]): row
        for row in await reader.rows(CLASSIFIER, "Ref_Key", unit_keys)
    }
    packs = {
        UUID(row["Ref_Key"]): row
        for row in await reader.rows(PACK, "Ref_Key", pack_keys)
    }
    return units, packs


def _factor(row, base_unit, packs):
    unit = UUID(row[UNITS[0]])
    if row[UNITS[1]] == "StandardODATA." + CLASSIFIER and unit == base_unit:
        return Decimal(1)
    if row[UNITS[1]] == "StandardODATA." + PACK and (pack := packs.get(unit)):
        if (
            not pack["DeletionMark"]
            and UUID(pack["ЕдиницаИзмеренияВладельца_Key"]) == base_unit
            and UUID(pack["ЕдиницаИзмеренияПоКлассификатору_Key"]) == base_unit
            and Decimal(str(pack["Коэффициент"])) > 0
        ):
            return Decimal(str(pack["Коэффициент"]))
    raise ODataIssue("planning_unit_conversion")


def _dated(value):
    parsed = datetime.fromisoformat(value).date()
    return parsed if parsed.year > 1900 else None


async def _scheduled(reader, stock_at, item_ids, keys, catalog):
    incoming, issues = defaultdict(list), defaultdict(list)
    for register, resource, order_key, due, kind in (
        (TO_MAKE, PROD_ORDER, "ЗаказНаПроизводство_Key", "Финиш", "production"),
        (TO_BUY, BUY_ORDER, "ЗаказПоставщику_Key", "ДатаПоступления", "purchase"),
    ):
        amounts = await reader.balances(register, item_ids, stock_at)
        order_ids = {UUID(r[order_key]) for r in amounts if UUID(r[order_key]).int}
        docs = {
            row["Ref_Key"]: row
            for row in await reader.rows(resource, "Ref_Key", order_ids)
        }
        lines = defaultdict(list)
        if register == TO_BUY:
            for line in await reader.rows(BUY_ORDER + "_Запасы", "Ref_Key", order_ids):
                lines[line["Ref_Key"], line["Номенклатура_Key"]].append(line)
        grouped = defaultdict(Decimal)
        for row in amounts:
            key = (
                _sku(row)
                if register == TO_MAKE
                else f"{row['Номенклатура_Key']}:{EMPTY}"
            )
            grouped[row[order_key], key] += Decimal(str(row[AMOUNT]))
        for (order_id, key), qty in grouped.items():
            if qty <= 0:
                continue
            doc = docs.get(order_id)
            if (
                not doc
                or not doc["Posted"]
                or doc["DeletionMark"]
                or doc["УдалитьЗакрыт"]
                or UUID(doc["Организация_Key"]) not in reader.profile.organizations
                or UUID(doc["ЗаказПокупателя_Key"]).int
            ):
                if key in keys:
                    issues[key].append(
                        "Незакрытая запись регистра без свободного подтверждённого заказа"
                    )
                continue
            day = _dated(doc[due])
            if register == TO_BUY:
                item_id = str(_key(key)[0])
                possible = lines[order_id, item_id]
                choices = {(_sku(r), _dated(r[due]) or day) for r in possible}
                correct_unit = all(
                    UUID(r[UNITS[0]])
                    == UUID(catalog[_key(key)[0]]["ЕдиницаИзмерения_Key"])
                    and r[UNITS[1]] == "StandardODATA." + CLASSIFIER
                    for r in possible
                )
                if len(choices) != 1 or not correct_unit:
                    for target in keys:
                        if _key(target)[0] == _key(key)[0]:
                            issues[target].append(
                                "Остаток заказа поставщику нельзя однозначно связать с датой, единицей и характеристикой"
                            )
                    continue
                key, day = next(iter(choices))
            if key not in keys:
                continue
            if day is None or day < stock_at:
                issues[key].append("Приход без даты или просрочен к началу горизонта")
                continue
            incoming[key].append(
                Receipt(id=order_id, due=day, quantity=_qty(qty), kind=kind)
            )
    return incoming, issues


async def capture_planning_inputs(
    settings: ODataSettings,
    forecast: DemandForecast,
    method: Method,
    profile: PlanningProfile,
    *,
    transport=None,
) -> PlanningInputs:
    """Зафиксировать текущие спецификации и остатки на начало прогнозной недели."""
    if (
        not settings.enabled
        or not settings.username.get_secret_value()
        or not settings.password.get_secret_value()
    ):
        raise ODataIssue("planning_configuration")
    if (
        profile.publication_scope is not None
        and profile.publication_scope != odata_report_scope_key(settings)
    ):
        raise ODataIssue("planning_profile_scope")
    roots = {item.sku for item in forecast.series if item.method == method}
    if not roots or len(roots) > 30:
        raise ODataIssue("planning_sku_limit")
    observed_at = datetime.now(UTC)
    today = observed_at.astimezone(MOSCOW).date()
    if (
        forecast.target_start != today.fromordinal(today.toordinal() - today.weekday())
        or forecast.mode != "observed"
    ):
        raise ODataIssue("planning_current_observed_week_required")
    try:
        async with (
            asyncio.timeout(90),
            httpx.AsyncClient(
                auth=httpx.BasicAuth(
                    settings.username.get_secret_value(),
                    settings.password.get_secret_value(),
                ),
                timeout=16,
                trust_env=False,
                follow_redirects=False,
                transport=transport,
            ) as client,
        ):
            reader = _Reader(settings.endpoint(), client, profile)
            cards, compositions, recipe_issues = await _recipes(reader, roots, today)
            keys = roots | {
                _sku(line) for rows in compositions.values() for line in rows
            }
            item_ids = {_key(key)[0] for key in keys}
            catalog = {
                UUID(row["Ref_Key"]): row
                for row in await reader.rows(CATALOG, "Ref_Key", item_ids)
            }
            if catalog.keys() != item_ids:
                raise ODataIssue("planning_catalog_incomplete")
            units, packs = await _unit_definitions(reader, catalog, compositions)
            items = {}
            for key in sorted(keys):
                id_, characteristic = _key(key)
                item = catalog[id_]
                classifier = UUID(item["ЕдиницаИзмерения_Key"])
                if classifier not in units or (
                    item["ИспользоватьХарактеристики"] and not characteristic.int
                ):
                    raise ODataIssue("planning_base_unit_or_variant_unknown")
                unit = units[classifier]
                items[key] = Item(
                    id=id_,
                    characteristic=characteristic,
                    label=item["Description"].strip(),
                    unit=unit["Description"].strip(),
                    piece=str(unit["Code"]) == "796",
                )
            if any(not items[key].piece for key in roots):
                raise ODataIssue("planning_forecast_units_not_pieces")
            recipes = {}
            for key, rows in compositions.items():
                components = defaultdict(Decimal)
                for row in rows:
                    child = _sku(row)
                    material = catalog[_key(child)[0]]
                    ratio = Decimal(str(row["Количество"])) / Decimal(
                        str(row["КоличествоПродукции"])
                    )
                    components[child] += ratio * _factor(
                        row, UUID(material["ЕдиницаИзмерения_Key"]), packs
                    )
                card = cards[key]
                recipes[key] = Recipe(
                    version_id=f"{card['Ref_Key']}/{card['DataVersion']}",
                    components=tuple(
                        Component(key=child, per_unit=_qty(value))
                        for child, value in sorted(components.items())
                        if value > 0
                    ),
                )
            physical, protected = defaultdict(Decimal), defaultdict(Decimal)
            for row in await reader.balances(STOCK, item_ids, forecast.target_start):
                physical[_sku(row)] += Decimal(str(row[AMOUNT]))
            for row in await reader.balances(NEED, item_ids, forecast.target_start):
                if row["ТипДвижения"] == "Отгрузка":
                    protected[_sku(row)] += max(Decimal(0), Decimal(str(row[AMOUNT])))
            incoming, order_issues = await _scheduled(
                reader, forecast.target_start, item_ids, keys, catalog
            )
    except ODataIssue:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError, OneCError):
        raise ODataIssue("planning_invalid_input") from None
    except TimeoutError:
        raise ODataIssue("planning_timeout") from None
    lots = {}
    for key in sorted(keys):
        if key in profile.lots:
            lots[key] = profile.lots[key]
        elif key not in cards and key not in roots:
            duration = Decimal(str(catalog[_key(key)[0]]["СрокПополнения"] or 0))
            if 0 < duration <= 365 and duration == duration.to_integral_value():
                lots[key] = Lot(lead_days=int(duration))
    stocks = {
        key: Stock(
            physical=_qty(physical[key]),
            protected=_qty(protected[key]),
            receipts=tuple(incoming[key]),
            issues=tuple(dict.fromkeys(order_issues[key])),
        )
        for key in sorted(keys)
    }
    scope = hashlib.sha256(
        f"{settings.endpoint()}/{settings.username.get_secret_value()}/{profile.model_dump_json()}".encode()
    ).hexdigest()
    revision = hashlib.sha256(
        repr((observed_at, scope, recipes, stocks)).encode()
    ).hexdigest()
    issues = (
        *recipe_issues,
        "Доступность рассчитана как физический остаток за вычетом открытой потребности на отгрузку в выбранном контуре. Поставки внутри недели зачтены в её итог.",
    )
    return PlanningInputs(
        observed_at=observed_at,
        stock_at=forecast.target_start,
        scope_id=scope,
        revision=revision,
        items=items,
        recipes=recipes,
        stock=stocks,
        lots=lots,
        manufactured_skus=tuple(sorted(cards)),
        issues=issues,
    )
