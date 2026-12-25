"""Проверяемая часть запроса об изменении условий в общей модели предприятия."""

import re
from dataclasses import replace
from decimal import Decimal

from src.analytics.linked import ScenarioDefinition
from src.analytics.policies import OptimizationRequest
from src.tools.calendar import PeriodIssue

TITLES = {
    "simulate_business": "Сценарий по ассортименту",
    "assess_capacity": "Загрузка цехов",
    "analyze_sensitivity": "Чувствительность к условиям",
    "simulate_uncertainty": "Разброс результатов",
    "search_strategies": "Поиск стратегий",
    "compare_strategies": "Сравнение вариантов",
    "explain_decision": "Условия и основания расчёта",
}
DESCRIPTIONS = {
    "simulate_business": "Сравнить прогноз по связанным товарам со сценарием с учётом общих материалов и часов.",
    "assess_capacity": "Сверить доступные и занятые часы по цехам, отделить оценки от графиков.",
    "analyze_sensitivity": "Измерить вклад условий по одному либо найти первое нарушение на сетке задержек.",
    "simulate_uncertainty": "Оценить разброс на общих исторических ошибках. Частота в испытаниях не является вероятностью будущих потерь.",
    "search_strategies": "Сравнить за десять минут до трёх решений по марже, дефициту и запасу. Возможен запрос гипотез у Qwen4. Не исполняет действия и не гарантирует оптимум.",
    "compare_strategies": "Показать уже проверенные стратегии этого диалога без повторного поиска.",
    "explain_decision": "Открыть сохранённый результат исследования и ограничения без нового чтения источников.",
}
FACTORS = {
    "demand_pct": "спрос",
    "price_pct": "цена",
    "cost_pct": "себестоимость",
    "capacity_pct": "мощность",
    "purchase_pct": "объём поставки",
    "delivery_delay": "задержка сырья",
    "shipping_delay": "задержка отгрузки",
    "shifts": "перенос спроса",
}


def operation(text, prior=False):
    """Распознать запрос по ассортименту, сохранив отдельный сценарий карточки товара."""
    s = text.casefold().replace("ё", "е")

    def has(pattern):
        return re.search(pattern, s)

    if has(r"чувствительност|критич\w* задерж|при какой задерж"):
        return "analyze_sensitivity"
    if has(
        "вероятност.*дефицит|монте.?карло|имитационн|разброс результат|частот.*дефицит"
    ):
        return "simulate_uncertainty"
    if has("стратег|поиск решени|лучши[ейх] вариант|как подготовиться к сезону"):
        if (
            prior
            and has("сравни|покажи|объясни|верни")
            and not has(r"\d|если|найди|новы")
        ):
            return "compare_strategies"
        return "search_strategies"
    if has("загрузк[ауи] (?:цех|участ)|мощност.*цех|хватает ли часов"):
        return "assess_capacity"
    if has(
        "плох.*сценари|благоприятн.*сценари|стресс.?тест|сценари.*ассортимент|сценари.*компани|связанн.*сценари"
    ) or (
        has("если|сценари|смоделируй")
        and has(r"задерж|мощност|поставк|спрос|продаж")
        and not has(r"артикул|товар[ау]?\b|позици|sku")
    ):
        return "simulate_business"
    if prior:
        if has(
            "измени только|поменяй только|в варианте|для варианта|сохранив|из варианта|оставь только|возьми вариант|^а если"
        ):
            return "simulate_business"
        if has(
            r"исследован|объясни (?:этот )?вариант|^почему так|^покажи (?:этот )?расчет|^(?:дай |пришли |сделай |сформируй )?(?:в )?(?:pdf|пдф)\b"
        ):
            return "explain_decision"
    return None


def resolve_study(task, prior, anchored):
    """Привязать продолжение к точной версии беседы. Новый вопрос начинает независимый сценарий."""
    previous = (
        prior.choice
        if prior and not task.period and anchored and prior.task.study_action
        else None
    )
    action = operation(task.prompt, previous and previous.study_id)
    if not action:
        return None
    if re.search(r"\bна (?!4 |четыре )\d+ недел", task.prompt, re.I) and not re.search(
        "задерж|опозд", task.prompt, re.I
    ):
        raise PeriodIssue("Доступны 4 недели или сезон октябрь–январь.")
    if task.article or task.group:
        raise PeriodIssue(
            "Общая модель работает по всему связанному ассортименту. Для отдельной позиции запросите прогноз с артикулом и каналом."
        )
    if re.search(r"с нуля|новое исследование|без прошлых|заново", task.prompt, re.I):
        previous = None
    period = task.period
    if not anchored and not period:
        from src.reports.owners.periods import report_request
        from src.tools.calendar import resolved

        period = resolved(report_request("week", period="last_closed"))
    return replace(
        task,
        period=period,
        study_action=action,
        subject="scenario",
        actions=("scenario",),
        drill=None,
        channel_contribution=False,
        study_id=previous.study_id if previous else None,
        catalog_id=previous.catalog if previous else None,
    )


def parameters(task, old=None):
    """Менять только однозначные поля. Не использовать модель для выбора числа или знака."""
    s = task.prompt.casefold().replace("ё", "е").replace("−", "-")
    req = old.model_dump() if old else {}
    values = req.pop("scenario", {})
    if len(task.channels) > 1:
        raise PeriodIssue("Укажите один канал изменения или весь ассортимент.")
    if task.channel:
        values["channel"] = task.channel
    elif re.search("по всем каналам|вся компания|всей компании", s):
        values["channel"] = None
    if (
        re.search(r"плох.*сценари|неблагоприятн.*сценари|стресс.?тест", s)
        and "%" not in s
    ):
        values.update(demand_pct=-20, delivery_delay=7)
    elif re.search(r"\bблагоприятн.*сценари", s) and "%" not in s:
        values.update(demand_pct=20, delivery_delay=0)
    cursor = 0
    changed = set()
    for match in re.finditer(r"([+-]?\s*\d+(?:[.,]\d+)?)\s*%", s):
        lead = s[cursor : match.start()]
        keys = re.findall(
            r"спрос|продаж|цен[ауые]|себестоим|мощност|поставк|закуп", lead
        )
        if not keys:
            raise PeriodIssue("Уточните, что меняется в процентах и в какую сторону.")
        field = {
            "спрос": "demand_pct",
            "продаж": "demand_pct",
            "себестоим": "cost_pct",
            "мощност": "capacity_pct",
            "поставк": "purchase_pct",
            "закуп": "purchase_pct",
        }.get(keys[-1], "price_pct")
        if field in changed:
            raise PeriodIssue("Укажите одно изменение для каждого показателя.")
        raw = match[1].replace(" ", "").replace(",", ".")
        value = Decimal(raw)
        down = re.search(
            r"сни[жз]|уменьш|сократ|пад|упал|минус|меньше|ниже|дешев", lead
        )
        up = re.search(
            r"выраст|раст|рост|увелич|подним|повыс|плюс|больше|выше|дорож", lead
        )
        if (
            (down and (up or raw.startswith("+")))
            or (up and raw.startswith("-"))
            or (not up and not down and raw[0] not in "+-" and value)
        ):
            raise PeriodIssue("Уточните направление изменения, например «спрос +20%».")
        values[field] = -abs(value) if down else value
        changed.add(field)
        cursor = match.end()
    delays = list(
        re.finditer(
            r"(задерж\w*|опозд\w*)[^,%;]{0,32}?(?:(\d+|одну|две)\s*)?(нед(?:ел\w*|\.)|день|дн\w*|сут\w*)",
            s,
        )
    )
    for delay in delays:
        n = delay[2] or "1"
        days = (int(n) if n.isdigit() else 2 if n == "две" else 1) * (
            7 if delay[3].startswith("нед") else 1
        )
        key = (
            "shipping_delay"
            if "отгруз" in s[max(0, delay.start() - 22) : delay.end()]
            else "delivery_delay"
        )
        if key in changed:
            raise PeriodIssue("Уточните одну задержку для каждого этапа.")
        values[key] = days
        changed.add(key)
    if "без задерж" in s:
        values.update(delivery_delay=0, shipping_delay=0)
        changed.add("delivery_delay")
    if (
        len(changed.intersection({"delivery_delay", "shipping_delay"})) == 0
        and re.search("задерж|опозд", s)
        and task.study_action != "analyze_sensitivity"
    ):
        raise PeriodIssue("Уточните задержку в днях или неделях.")
    goals = {"margin": "марж", "shortage": "дефицит", "stock": "остат|запас"}
    for goal, pattern in goals.items():
        if re.search(
            r"(?:приоритет|главное|максимизир\w*|минимизир\w*|минимум|максимум)\W+(?:"
            + pattern
            + ")",
            s,
        ):
            req["goal"] = goal
    if re.search("без приоритета|все критерии", s):
        req["goal"] = "tradeoffs"
    for field, pattern in {
        "min_margin": r"марж\w* не (?:ниже|менее)",
        "max_shortage": r"дефицит\w* не (?:выше|более|больше)",
        "max_inventory": r"(?:остат\w*|запас\w*) не (?:выше|более|больше)",
        "purchase_budget": r"бюджет\w*(?: закуп\w*)?(?: до)?",
    }.items():
        if hit := re.search(pattern + r"\s*(\d+(?:[.,]\d+)?)\s*(тыс|млн)?", s):
            req[field] = (
                Decimal(hit[1].replace(",", "."))
                * {None: 1, "тыс": 1000, "млн": 1000000}[hit[2]]
            )
    if "без увеличения закуп" in s:
        req["purchase_budget"] = 0
    if (
        ("%" in s and not changed)
        or re.search(r"\d+\s*шт", s)
        and "max_shortage" not in req
        and "max_inventory" not in req
    ):
        raise PeriodIssue(
            "Задайте изменение спроса, цены или мощности в процентах либо задержку в днях."
        )
    if (
        task.study_action == "simulate_business"
        and not changed
        and not re.search("плох|благоприят|стресс|вариант|базов", s)
    ):
        raise PeriodIssue(
            "Какие условия изменить? Например, спрос +20% и задержка сырья на неделю."
        )
    try:
        return OptimizationRequest(scenario=ScenarioDefinition(**values), **req)
    except ValueError as exc:
        raise PeriodIssue(
            "Изменения допустимы от −100 до +500%, задержка от 0 до 365 дней."
        ) from exc
