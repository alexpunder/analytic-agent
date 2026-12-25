"""Воспроизводимый выбор регламентов на один ход, отдельно от формул."""

import re

from src.chat.strategy import TITLES as STUDIES
from src.tools.analysis import tasks

ROUTES = {
    **dict.fromkeys(STUDIES, "business_decisions"),
    "recommend_next_step": "recommendations",
    "check_coverage": "report_quality",
    "define_metric": "metric_dictionary",
    "measure_performance": "channel_economics",
    "metric_series": "sales_series",
    "classify_products": "assortment_structure",
    "check_stock": "stock_coverage",
    "decompose_change": "price_volume",
    "product_contributions": "product_contribution",
    "detect_anomaly": "outlier_review",
    "review_forecast": "forecast_selection",
    "evaluate_forecast": "forecast_actuals",
    "simulate_scenario": "what_if",
}
ACTIONS = {
    "report": "owner_reporting",
    "open": "owner_reporting",
    "refresh": "owner_reporting",
    "plan": "production_planning",
    "product": "product_analysis",
    "compare": "period_comparison",
    "forecast": "demand_forecasting",
    "recommend": "recommendations",
}


def select(runtime, intent):
    if not intent:
        return [], ""
    names = [ROUTES[t] for t in tasks(intent)]
    s = intent.prompt.lower()
    if "scenario" in intent.actions:
        if "plan" in intent.actions:
            names.insert(0, "conditional_production")
        if re.search("порог|безубыточ|минимальн|сколько может|какую цену", s):
            names.insert(0, "thresholds")
    if re.search("почему|снижен|вклад|упал", s):
        names.append("deviation_analysis")
    names.extend(ACTIONS[action] for action in intent.actions if action in ACTIONS)
    if intent.article:
        names.append("product_analysis")
    if intent.period:
        names.append("calendar_resolution")
    if not names and intent.metrics:
        names.append("analytical_answer")
    available = {
        s.name: s
        for s in runtime.skills.list()
        if set(s.required_tools) <= set(runtime.tools.names)
    }
    chosen = []
    content = ""
    for name in dict.fromkeys(names):
        if name in available:
            step = runtime.skills.read(name)
            if len(content) + len(step.instructions) > 2100 or len(chosen) >= 3:
                break
            content += step.instructions + "\n"
            chosen.append(name + "@" + step.info.version)
    return chosen, content


def scope_tools(tools, intent):
    """Исключить параллельный вызов нерелевантного инструмента для однозначных операций."""
    if not intent:
        return tools
    s = intent.prompt.lower()
    actions = set(intent.actions)
    jobs = tasks(intent)
    if jobs:
        selected = set(jobs)
    elif "plan" in actions:
        selected = {"plan_products"}
    elif (
        intent.article
        or "product" in actions
        or "forecast" in actions
        or re.search("карточк|товарн|топ.*шт", s)
    ):
        selected = {"analyze_products"}
    elif "compare" in actions or re.search("снижени|упали|падени", s):
        selected = (
            {"compare_revenue"}
            if (not intent.metrics or intent.metrics == ("revenue",))
            and "динамик" not in s
            else {"get_owner_report", "create_owner_report"}
        )
    elif "refresh" in actions:
        selected = {"create_owner_report"}
    elif "open" in actions:
        selected = {"get_owner_report"}
    elif "report" in actions or intent.metrics:
        selected = (
            {"create_owner_report"}
            if intent.period
            else {"get_owner_report", "create_owner_report"}
        )
    else:
        return tools
    return [t for t in tools if t.name in selected]
