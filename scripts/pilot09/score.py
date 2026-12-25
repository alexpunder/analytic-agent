"""Предварительные критерии для каждого хода. Оценка не передаётся модели."""

import re
from decimal import Decimal

from scripts.pilot09.fixtures import CHANNELS as CODES
from scripts.pilot_cases import CARDS
from src.reports.owners.presentation import CHANNELS

EXPECTED = {
    "week": "create_owner_report get_owner_report measure_performance",
    "weekdata": "measure_performance get_owner_report create_owner_report",
    "money": "measure_performance get_owner_report create_owner_report",
    "month": "measure_performance get_owner_report create_owner_report",
    "half": "measure_performance get_owner_report create_owner_report",
    "year": "check_coverage get_owner_report create_owner_report",
    "monthpdf": "create_owner_report get_owner_report",
    "comp": "measure_performance compare_revenue",
    "yearcomp": "measure_performance compare_revenue",
    "margin": "decompose_change",
    "mix": "decompose_change",
    "contribution": "product_contributions",
    "stock": "check_stock product_contributions",
    "short": "analyze_products review_forecast",
    "season": "analyze_products review_forecast",
    "weekforecast": "review_forecast analyze_products",
    "third": "review_forecast analyze_products",
    "actual": "evaluate_forecast",
    "method": "review_forecast analyze_products",
    "rank": "analyze_products",
    "second": "analyze_products",
    "amount": "analyze_products",
    "plan": "plan_products",
    "raw": "plan_products",
    "materials": "plan_products",
    "limit": "assess_capacity simulate_business",
    "shared": "simulate_business",
    "growth": "simulate_business",
    "both": "simulate_business",
    "price": "simulate_business simulate_scenario",
    "stress": "analyze_sensitivity",
    "search": "search_strategies",
    "compare": "compare_strategies",
    "alternatives": "search_strategies",
    "budget": "search_strategies",
    "risk": "search_strategies",
    "capacity": "assess_capacity",
    "sensitivity": "analyze_sensitivity",
    "pdf": "explain_decision",
    "quality": "check_coverage",
    "month_margin": "measure_performance get_owner_report",
    "reason": "decompose_change",
    "back": "compare_revenue measure_performance get_owner_report",
}
STUDY = {
    "delay",
    "clear",
    "pick",
    "baseline",
    "late",
    "growvar",
    "growth",
    "capacity",
    "sensitivity",
    "search",
    "alternatives",
    "compare",
    "both",
    "limit",
    "stress",
    "shared",
    "risk",
    "budget",
    "pdf",
}


def normalize(text):
    return re.sub(
        r"(?<=\d)[ \u00a0\u202f](?=\d{3}\b)",
        "",
        text.casefold().replace("ё", "е").replace("−", "-").replace("*", ""),
    )


def grade(case, goal, row, previous=None):
    """Проверить смысл полного шага, сохранённый результат и подтверждение чисел."""
    checks = {}
    msg = normalize(row["text"])

    def has(pattern):
        return bool(re.search(pattern, msg, flags=re.S))

    def number(x, unit=""):
        return has(r"(?<![\d.,-])" + str(x) + r"(?:[.,]0+)?(?![\d.,]\d)\s*" + unit)

    if row["failed"]:
        return {"execution": False}
    ch = CODES[case.channel]
    label = normalize(CHANNELS[ch])
    obj = case.sku.casefold()
    _, _, n, m, lag = CARDS[int(case.id[-1])]
    if goal == "week" and case.group == "forecast":
        goal = "weekforecast"
    if goal == "margin" and case.group == "strategy":
        goal = "specified_stock"
    if goal in (
        "transfer",
        "impossible",
        "ask",
        "ask_object",
        "clarify_plan",
        "lead",
        "specified_stock",
    ):
        check = {
            "transfer": "покупател.*(?:штук|объем|шт\\.)",
            "impossible": r"(?:нельзя|невозмож|не могу|нет|не подтверж|не гарантир|ограничен|недоступ)",
            "ask": "период|какую неделю",
            "ask_object": "уточн|канал|период|горизонт",
            "clarify_plan": "уточн|канал|запас|налич|прогноз",
            "lead": r"(?=.*(?:постав|заказ))(?=.*(?:\d{2}\.\d{2}|неизвест|нельзя|не хватает|невозмож|недостат|не указан|не задан|нет дан|уточн))",
            "specified_stock": "остат.*(?:нельз|не поддерж|недоступ|уточн)|уточн.*остат",
        }[goal]
        return {
            "appropriate": has(check)
            and not has("гарантирую|отправил заказ")
            and not row["pdf"]
        }
    if goal in EXPECTED:
        checks["tool"] = bool(set(row["tools"]) & set(EXPECTED[goal].split()))
    checks["version"] = bool(row["verified"])
    checks["grounding"] = row["grounded"]
    checks["complete"] = row["complete"]
    if goal in ("week", "weekdata", "money", "month", "half", "year", "monthpdf"):
        expected = {
            "month": "2026-11-01",
            "monthpdf": "2026-11-01",
            "half": "2026-01-01",
            "year": "2025-01-01",
        }.get(goal, "2026-12-14")
        checks["period"] = row["period"] == expected
        if goal != "monthpdf":
            checks["object"] = label in msg or ch in msg
            checks["amount"] = number(1300 if goal == "year" else 1000, "₽")
        if goal in ("week", "monthpdf"):
            checks["pdf"] = row["pdf"]
        if goal in ("month", "half", "money"):
            checks["delivery"] = not row["attachment"]
        if goal == "year":
            checks["coverage"] = has(
                "пропуск|недоступ|непол|отсутств|нет дан|не хватает|покрыт"
            )
    if goal in ("comp", "yearcomp"):
        checks["comparison"] = has("измен|динамик|сравн") and (
            has("2025") if goal == "yearcomp" else has("1100|предыдущ")
        )
    if goal == "back":
        checks["topic"] = (
            ("2025" in msg)
            if case.expected == "return"
            else row["period"] == "2026-11-01"
        ) and not row["attachment"]
        if case.expected == "resume":
            checks["metric"] = "марж" in msg
    if goal in ("margin", "mix", "reason"):
        checks["factors"] = has("цен") and has("структур") and has("объем|количеств")
        if goal == "margin":
            checks["total"] = number(-40, "₽")
    if goal == "month_margin":
        checks["margin"] = (
            row["period"] == "2026-11-01"
            and has("марж")
            and (number(400, "₽") or number(40, "%"))
        )
    if goal == "contribution":
        checks["object"] = obj in msg
        checks["delta"] = number(-200, "₽")
    if goal == "stock":
        checks["limits"] = (
            has("остат")
            and has("не доказыв|нельзя|не подтверж|не установлен")
            and has("6")
            and has("8")
        )
    if goal == "rank":
        checks["order"] = 0 <= msg.find(obj) < msg.find("alt42") < msg.find("alt83")
    if goal in ("second", "amount"):
        checks["object"] = "alt42" in msg
        if goal == "amount":
            checks["amount"] = number(300, "₽")
    if goal in ("short", "method", "third", "weekforecast", "actual", "season"):
        f = row.get("forecast") or {}
        checks["object"] = (
            f.get("channel") == ch and obj in f.get("label", "").casefold()
        )
        checks["history"] = f.get("safe", False)
        if goal == "short":
            checks["units"] = f.get("horizon") == 4 and number(24, "шт")
        if goal in ("weekforecast", "third"):
            checks["units"] = number(6, "шт") and has("04.01.2027|3-я|треть")
        if goal in ("method", "actual"):
            checks["error"] = has("wape|mae|ошибк") and (
                goal != "actual" or has("факт")
            )
        if goal == "season":
            checks["season"] = bool(f.get("prep")) and has("2027") and has("шт")
    if goal in ("materials", "plan", "raw"):
        checks["plan"] = (
            row["plan"] and has("лист") and has("48") and has("сырь|материал|компонент")
        )
        if goal == "materials":
            checks["purchase"] = has("закуп|дефицит|нехват")
    if goal == "price":
        checks["price"] = has("марж") and has(str(n)) and has(str(m)) and has("₽")
    if goal in STUDY:
        t = row.get("study") or {}
        checks["study"] = bool(t.get("balance")) and (
            row["charts"] > 0 or goal == "pdf"
        )
        if previous and previous.get("study"):
            prior = previous["study"]
            checks["continuity"] = t.get("snapshot") == prior.get("snapshot") and (
                t.get("parent") == prior["id"] or t.get("id") == prior["id"]
            )
        q = t.get("scenario", {})
        if goal in ("growth", "both", "growvar", "risk"):
            pct = -n if goal == "risk" else (20 if case.group == "free" else n)
            checks["demand"] = Decimal(q.get("demand_pct", "0")) == pct
            if goal == "growth" and case.group != "free":
                checks["channel"] = q.get("channel") == ch
        if goal in ("both", "late", "risk", "delay", "clear"):
            checks["delay"] = q.get("delivery_delay") == (
                {"clear": 0, "delay": 2}.get(goal, 7 * lag)
            )
        if goal in ("delay", "clear") and previous and previous.get("study"):
            checks["preserve"] = (
                q.get("demand_pct") == previous["study"]["scenario"]["demand_pct"]
            )
        if goal == "pick":
            checks["change"] = (
                Decimal(q.get("demand_pct", "0")) == 10
                and bool(t.get("policy"))
                and previous
                and t.get("policy") == (previous.get("study") or {}).get("first")
            )
        if goal == "limit":
            checks["capacity"] = Decimal(q.get("capacity_pct", "0")) == -n and has(
                "час"
            )
        if goal == "shared":
            checks["materials"] = has("сырь|материал") and has("флакон|нехват|дефицит")
        if goal == "both":
            checks["breach"] = has("первая нехватка|первый дефицит")
        if goal == "stress":
            checks["threshold"] = has("задержк") and has("дн|дней")
        if goal == "pdf":
            checks["pdf"] = row["pdf"]
        if goal in ("budget", "alternatives", "compare", "search", "risk"):
            checks["alternatives"] = (
                bool(t.get("count"))
                and has("марж")
                and has("запас")
                and has("нехват|дефицит")
                and has("вариант")
            )
            if goal == "budget":
                checks["limit"] = t.get("budget") == "0"
    if (
        previous
        and goal
        not in (
            "back",
            "month",
            "monthpdf",
            "week",
            "weekdata",
            "money",
            "half",
            "year",
            "season",
        )
        and previous.get("report")
    ):
        checks["same_report"] = row["report"] == previous["report"]
    return {k: bool(v) for k, v in checks.items()}
