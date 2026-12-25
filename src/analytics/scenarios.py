"""Условные варианты. Стоимость и цена за единицу, расходы за весь период."""

import re
from decimal import ROUND_CEILING
from decimal import Decimal as D
from typing import Literal

from pydantic import Field, model_validator

from src.reports.owners.base import ID, Contract, Exact
from src.reports.owners.calculations import rounded
from src.reports.product_pdf import number
from src.tools.calendar import PeriodIssue


class Change(Contract):
    field: Literal["price", "units", "cost", "expenses"]
    mode: Literal["percent", "delta", "set"]
    value: Exact = Field(ge=-1000000000, le=1000000000)

    def apply(self, x):
        if self.mode == "percent":
            result = x * (1 + self.value / 100)
        elif self.mode == "delta":
            result = x + self.value
        else:
            result = self.value
        if result < 0:
            raise PeriodIssue(
                "После изменения получено отрицательное значение. Уточните условие."
            )
        return result


class ScenarioRequest(Contract):
    report_id: ID
    catalog_id: ID
    keys: tuple[ID, ...] = Field(min_length=1)
    changes: tuple[Change, ...] = Field(max_length=4)
    goal: Literal["what_if", "price", "units", "fall", "break_even"] = "what_if"
    fixed: Exact | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.keys)) != len(self.keys) or len(
            {c.field for c in self.changes}
        ) != len(self.changes):
            raise PeriodIssue(
                "Повтор товара или два изменения одного показателя. Разделите варианты."
            )
        if self.goal == "what_if" and not self.changes:
            raise PeriodIssue("Укажите условие, например «цена +5 %, объём −2 %».")
        return self


class Result(Contract):
    id: ID
    request: ScenarioRequest
    revenue: Exact
    gross: Exact | None
    expenses: Exact | None
    units: Exact


KEYS = {
    "цен": "price",
    "объем": "units",
    "продаж": "units",
    "количеств": "units",
    "себестоим": "cost",
    "расход": "expenses",
}
PATTERN = re.compile(
    r"(?:(сниз\w*|уменьш\w*|повыс\w*|увелич\w*|подня\w*|подним\w*|повыси\w*)\s+)?\b(цен|объем|продаж|количеств|себестоим|расход)\w*(?: за (?:единицу|штуку))?\s*(пад\w*|упад\w*|сниз\w*|выраст\w*|увелич\w*|уменьш\w*|раст\w*)?\s*(на|до|=)?\s*([+-]?)\s*(\d+(?:[.,]\d+)?)\s*(%|процент\w*|₽|руб\w*|шт\w*)?"
)


def parse(text, report, catalog, rows):
    s = text.casefold().replace("ё", "е").replace("−", "-").replace("–", "-")
    goal = (
        "break_even"
        if "безубыточ" in s
        else "fall"
        if re.search("на сколько мо|допустим.*(?:пад|сниж)", s)
        else "price"
        if re.search("минимальн.*цен|какую цену|при какой цене", s)
        else "units"
        if re.search("сколько (?:штук|нужно продать|надо продать)|минимальн.*объем", s)
        else "what_if"
    )
    fixed = re.search(
        r"постоянн\w* (?:затрат|расход)\w*\s*(?:=|в размере)?\s*(\d+(?:[.,]\d+)?)\s*(?:руб|₽)",
        s,
    )
    if fixed:
        s = s[: fixed.start()] + " " + s[fixed.end() :]
    s = re.sub(r"\bв расчете\b", "", s)
    for row in rows:
        if row.article and any(ch.isalpha() for ch in row.article):
            s = re.sub(
                r"(?<=\s)" + re.escape(row.article.casefold()) + r"(?=\s+на\s+\d)",
                "",
                s,
            )
    changes = []
    for match in PATTERN.finditer(s):
        verb, key, post, mode, sign, n, unit = match.groups()
        field = KEYS[key]
        negative = (verb or post or "").startswith(("сниз", "уменьш", "пад", "упад"))
        percent = (unit or "").startswith(("%", "процент"))
        if (
            not unit
            or (not percent and unit.startswith("шт") != (field == "units"))
            or (mode in ("до", "=") and percent)
            or (sign and (verb or post or mode in ("до", "=")))
        ):
            raise PeriodIssue("Уточните знак и единицы изменения каждого показателя.")
        value = D(n.replace(",", ".")) * (
            -1 if negative and mode != "до" or sign == "-" else 1
        )
        change = "percent" if percent else "set" if mode in ("до", "=") else "delta"
        if change != "set" and not (verb or post or sign):
            raise PeriodIssue("Укажите направление изменения знаком плюс или минус.")
        if any(c.field == field for c in changes):
            raise PeriodIssue("Задайте по одному изменению каждого показателя.")
        changes.append(Change(field=field, mode=change, value=value))
    if re.search(r"\d\s*(?:%|руб|₽|шт|процент)", PATTERN.sub("", s)) or re.search(
        r"\d\s+\d{3}", s
    ):
        raise PeriodIssue(
            "Часть числовых условий не распознана. Уточните значения и единицы."
        )
    if not changes and goal == "what_if":
        raise PeriodIssue(
            "Для сценария укажите артикул и изменения, например «цена +5 %, объём −2 %»."
        )
    return ScenarioRequest(
        report_id=report.id,
        catalog_id=catalog.id,
        keys=tuple(r.uid for r in rows),
        changes=tuple(changes),
        goal=goal,
        fixed=D(fixed[1].replace(",", ".")) if fixed else None,
    )


def totals(rows, changes):
    sales = units = cost = expenses = D(0)
    full_cost = full_expense = True
    for row in rows:
        if row.units is None or row.units <= 0 or row.revenue < 0:
            raise PeriodIssue(
                "Для расчёта нужны положительные продажи в штуках и неотрицательная выручка."
            )
        v = {
            "units": row.units,
            "price": row.revenue / row.units,
            "cost": row.cost / row.units if row.cost is not None else None,
            "expenses": row.expenses,
        }
        for c in changes:
            if v[c.field] is None:
                raise PeriodIssue("Нет исходной суммы для заданного изменения.")
            v[c.field] = c.apply(v[c.field])
        units += v["units"]
        sales += v["price"] * v["units"]
        if v["cost"] is None:
            full_cost = False
        else:
            cost += v["cost"] * v["units"]
        if v["expenses"] is None:
            full_expense = False
        else:
            expenses += v["expenses"]
    return {
        "revenue": rounded(sales, 2),
        "gross": rounded(sales - cost, 2) if full_cost else None,
        "units": rounded(units, 4),
        "expenses": rounded(expenses, 2) if full_expense else None,
    }


def threshold(req, row):
    if row.cost is None or not row.units or row.units < 0 or row.revenue <= 0:
        raise PeriodIssue("Для порога нужны цена, положительный объём и себестоимость.")
    p = row.revenue / row.units
    c = row.cost / row.units
    q = row.units
    target = row.revenue - row.cost
    if target < 0:
        raise PeriodIssue("При исходном убытке укажите другую базу расчёта.")
    for a in req.changes:
        if a.field == "expenses" or a.field == (
            "price" if req.goal == "price" else "units"
        ):
            raise PeriodIssue(
                "Нельзя менять искомую величину или смешивать расходы с валовой маржой."
            )
        if a.field == "price":
            p = a.apply(p)
        if a.field == "units":
            q = a.apply(q)
        if a.field == "cost":
            c = a.apply(c)
    if req.goal == "price":
        if q <= 0:
            raise PeriodIssue("Цена при нулевом объёме не определена.")
        p = (target / q + c).quantize(D(".01"), rounding=ROUND_CEILING)
        answer = f"Минимальная цена {number(p)} ₽ за единицу."
    else:
        if req.goal == "break_even":
            if req.fixed is None:
                raise PeriodIssue(
                    "Укажите постоянные расходы в рублях. Допущение — переменные затраты равны себестоимости товара."
                )
            target = req.fixed
        if p <= c:
            raise PeriodIssue(
                "При неположительном вкладе единицы порог не подтверждён."
            )
        q = (target / (p - c)).to_integral_value(rounding=ROUND_CEILING)
        answer = f"Минимальный объём {number(q)} шт."
        if req.goal == "fall":
            answer += (
                f" Допустимое снижение {number(100 * (1 - q / row.units))} %."
                if q <= row.units
                else " Снижение невозможно, требуется рост."
            )
    if rounded(q * (p - c), 8) < rounded(target, 8):
        raise PeriodIssue("Порог не прошёл проверку.")
    return (
        answer
        + f" Проверка подстановкой — валовая маржа {number(q * (p - c))} ₽ при цели {number(target)} ₽."
    )


def simulate(request, rows, ident):
    if tuple(r.uid for r in rows) != request.keys:
        raise PeriodIssue("Изменился состав выборки.")
    if len(rows) > 1 and (
        request.goal != "what_if" or any(c.mode != "percent" for c in request.changes)
    ):
        raise PeriodIssue("Для абсолютного изменения или порога нужен один товар.")
    prior = totals(rows, ())
    result = Result(id=ident, request=request, **totals(rows, request.changes))
    return prior, result
