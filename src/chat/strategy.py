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
    "search_strategies": "Сравнить за десять минут до трёх решений по марже с учётом заданных расходов, дефициту и запасу. Тарифы перемещения за штуку, хранения за штуку в неделю и разового ускорения в рублях задаёт пользователь. Неизвестные затраты требуют сверки. Возможен запрос гипотез у Qwen4. Не исполняет действия и не гарантирует оптимум.",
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

    if has(r"когда .*заказать|срок заказа") and has(r"сырь|материал"):
        return None
    if prior and has(r"без (?:новых|дополнительных) закуп|бюджет.*закуп"):
        return "search_strategies"
    if has(r"чувствительност|критич\w* задерж|задерж.*критич|при какой задерж"):
        return "analyze_sensitivity"
    if has(
        "вероятност.*дефицит|монте.?карло|имитационн|разброс результат|частот.*дефицит"
    ):
        return "simulate_uncertainty"
    if has(
        "стратег|поиск решени|лучши[ейх] вариант|как подготовиться к сезону|способ.*защит|как обеспечить рост|подбери вариант"
    ):
        if (
            prior
            and has("сравни|покажи|объясни|верни")
            and not has(r"\d|если|найди|новы")
        ):
            return "compare_strategies"
        return "search_strategies"
    if has(
        r"(?:спрос|продаж)\w* (?:выше|ниже|растут|упали).*%|(?:потер|сокращени|снижен).*%.*час|\d+%.*(?:поставк|сырь).*задерж|перенес.*спрос|перенеси.*шт|общего материала|измен.*мощност"
    ):
        return "simulate_business"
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
            "измени только|поменяй только|сними только задерж|сравни с исходным|в варианте|для варианта|сохранив|из варианта|оставь только|возьми вариант|^а если"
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
    if re.search("обнови исследование", task.prompt, re.I):
        action = "simulate_business"
    if not action:
        return None
    if re.search(r"\bна (?!4 |четыре )\d+ недел", task.prompt, re.I) and not re.search(
        "задерж|опозд", task.prompt, re.I
    ):
        raise PeriodIssue("Доступны 4 недели или сезон октябрь–январь.")
    if re.search(r"покупател.*(?:перейд|перешл)|клиент.*перейд", task.prompt, re.I):
        raise PeriodIssue(
            "Число покупателей не равно объёму продаж. Уточните артикул и сколько штук спроса перенести между каналами в неделю."
        )
    if (
        action == "simulate_business"
        and prior
        and anchored
        and not prior.pending
        and prior.forecast
        and prior.task.subject == "forecast"
        and prior.task.article
        and prior.task.channel
        and not task.article
        and not task.channels
        and not task.period
        and re.match(r"^(?:а )?(?:если )?(?:спрос|продажи)\b", task.prompt, re.I)
        and not re.search(
            "компани|ассортимент|по всем|в целом|другой|другому", task.prompt, re.I
        )
    ):
        if prior.task.season or prior.task.horizon not in (4, None):
            raise PeriodIssue(
                "Для такого продолжения нужен прогноз на четыре недели. Уточните горизонт сценария."
            )
        task = replace(task, article=prior.task.article, channels=prior.task.channels)
    if task.group:
        raise PeriodIssue(
            "Общая модель работает по всему связанному ассортименту. Для отдельной позиции запросите прогноз с артикулом и каналом."
        )
    if re.search(
        r"с нуля|новое исследование|без прошлых|заново|обнови исследование",
        task.prompt,
        re.I,
    ):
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
    if re.search(r"(?:при наличии|начальн\w* остат\w*)\s*\d+\s*шт", s):
        raise PeriodIssue(
            "Начальный остаток нельзя заменить вручную в этом сценарии. Используйте подтверждённый запас из снимка."
        )
    req = old.model_dump() if old else {}
    values = req.pop("scenario", {})
    transfer = bool(
        re.search(r"перенес|перейд|перевести", s) and len(task.channels) == 2
    )
    if len(task.channels) > 1 and not transfer:
        raise PeriodIssue("Укажите один канал изменения или весь ассортимент.")
    if transfer:
        values.update(channel=None, shifts=())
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
        # Не переносить объект из законченного условия про задержку поставки.
        lead = (
            re.split(r"[,;]|\bесли\b", lead)[-1]
            if re.search(
                r"[,;].*(?:спад|рост|спрос|продаж|цен|мощност|себестоим|поставк|закуп)",
                lead,
            )
            else lead
        )
        keys = re.findall(
            r"спрос|продаж|цен[ауые]|себестоим|мощност|поставк|закуп", lead
        )
        if not keys and re.search(r"^\s*(?:рабочих )?час", s[match.end() :]):
            keys = ["мощност"]
        if not keys and re.search(r"рост|спад", lead):
            keys = ["спрос"]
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
            r"сни[жз]|уменьш|сократ|пад|упал|потер|спад|минус|меньше|ниже|дешев", lead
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
    if "без задерж" in s or "сними только задерж" in s:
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
    for field, term, suffix in (
        ("transfer_rate", r"перемещение", r"(?:за\s+|/\s*)шт\.?"),
        (
            "holding_rate",
            r"хранение",
            r"(?:за\s+|/\s*)шт\.?\s*(?:в\s+|/\s*)нед(?:елю|\.)?",
        ),
        ("expedite_cost", r"ускорение", r"(?!\s*(?:за\s+|/))"),
    ):
        spec = rf"\b{term}\s*(?:за\s*)?(\d+(?:[.,]\d+)?)[ ]*(?:₽|руб\.?)\s*{suffix}(?=$|[\s,;.!?])"
        matches = re.findall(spec, s)
        if len(matches) > 1 or (
            not matches and re.search(rf"\b{term}\s*(?:за\s*)?[-+]?\d", s)
        ):
            raise PeriodIssue(
                "Укажите по одному тарифу, например «перемещение 2 ₽/шт., хранение 1 ₽/шт./нед., ускорение 500 ₽»."
            )
        if matches:
            req[field] = Decimal(matches[0].replace(",", "."))
    if "без ускорения" in s:
        req["allow_expedite"] = False
    elif "ускорение" in s and req.get("expedite_cost") is not None:
        if not values.get("delivery_delay"):
            raise PeriodIssue(
                "Уточните задержку сырья. Ускорение может компенсировать до семи дней задержки."
            )
        req["allow_expedite"] = True
    if re.search("без (?:увеличения|дополнительных|новых) закуп", s):
        req["purchase_budget"] = 0
    if (
        ("%" in s and not changed)
        or re.search(r"\d+\s*шт", s)
        and not transfer
        and "max_shortage" not in req
        and "max_inventory" not in req
    ):
        raise PeriodIssue(
            "Задайте изменение спроса, цены или мощности в процентах либо задержку в днях."
        )
    if (
        task.study_action == "simulate_business"
        and not changed
        and not transfer
        and not re.search(
            "общего материала|обнови исследование|сравни с исходным|плох|благоприят|стресс|вариант|базов",
            s,
        )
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


def scoped(task, request, bundle):
    """Проверить артикул на выбранном составе. Переход допустим между строками одного изделия."""
    from src.analytics.linked import Shift
    from src.chat.intents import ALIASES

    snapshot = bundle.snapshot
    scenario = request.scenario
    sku = scenario.sku
    if task.article:
        if len(bundle.articles) != len(snapshot.lines):
            raise PeriodIssue(
                "Версия не содержит привязки артикулов. Обновите исследование."
            )
        matches = {
            r.sku
            for r, code in zip(snapshot.lines, bundle.articles, strict=True)
            if code.casefold() == task.article.casefold()
            and (not task.channel or task.channel == r.channel)
        }
        if len(matches) != 1:
            raise PeriodIssue(
                "Нет однозначной связи артикула с изделием 1С в этом расчёте. Проверьте канал и сопоставление."
            )
        sku = matches.pop()
    elif re.search("всем товарам|всему ассортименту", task.prompt, re.I):
        sku = None
    shifts = scenario.shifts
    if len(task.channels) == 2:
        text = task.prompt.casefold().replace("ё", "е")
        units = re.search(r"(\d+)\s*шт", text)
        if not units or not sku or int(units[1]) <= 0:
            raise PeriodIssue(
                "Для переноса нужны артикул, два канала и положительное количество в штуках за неделю."
            )
        source, dest = sorted(
            task.channels, key=lambda ch: re.search(ALIASES[ch], text).start()
        )
        if not re.search(r"(?:из|с) (?:канала )?" + ALIASES[source], text):
            raise PeriodIssue("Укажите направление переноса в форме «из WB в розницу».")
        shifts = (
            Shift(source=(sku, source), destination=(sku, dest), units=int(units[1])),
        )
        keys = {x.key for x in snapshot.lines}
        if not {shifts[0].source, shifts[0].destination} <= keys:
            raise PeriodIssue(
                "Нет подтверждённого соответствия одного изделия в обоих каналах."
            )
    if shifts and any(a.source[0] != sku for a in shifts):
        raise PeriodIssue(
            "Для смены изделия после переноса начните новое исследование."
        )
    return request.model_copy(
        update={"scenario": scenario.model_copy(update={"sku": sku, "shifts": shifts})}
    )
