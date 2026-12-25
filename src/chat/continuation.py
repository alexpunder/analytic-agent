"""Короткие ответы дополняют только совместимые поля активного поручения."""

import re
from dataclasses import replace

from src.chat.dialogue import DialogueState
from src.chat.intents import Intent
from src.tools.calendar import PeriodIssue

WEEKS = {
    "одну": 1,
    "один": 1,
    "четыре": 4,
    "восемь": 8,
    "тринадцать": 13,
    "двадцать шесть": 26,
}
VALID = tuple(set(WEEKS.values()))


class Missing(PeriodIssue):
    """Одно недостающее поле. Остальная часть задачи уже определена."""

    def __init__(self, task, slot, message):
        super().__init__(message)
        self.task = task
        self.slot = slot


def duration(text):
    """Горизонт в неделях. Не путать номера недель прогноза и даты отчёта."""
    word = re.search(
        r"\bна\s+(\d+|" + "|".join(WEEKS) + r")\b(?:\s+недел\w*|\s*[.!?]?$)", text
    )
    if word:
        return int(word[1]) if word[1].isdigit() else WEEKS[word[1]]
    if re.search(r"\bна неделю\b(?! с)", text):
        return 1
    return None


async def catalog_channel(store, task, focus):
    """Подставить канал только для однозначного артикула из каталога выбранного периода."""
    from src.reports.assortment import latest
    from src.reports.owners.periods import report_request
    from src.tools.calendar import resolved

    if focus and not task.period:
        ident = focus[0]
    else:
        period = task.period or resolved(report_request("week", period="last_closed"))
        ident = next(
            (v.id for v in await store.recent_ready() if period.matches(v.period)), None
        )
    if (
        not ident
        or not (cat := await latest(store, ident))
        or cat.report_id != ident
        or cat.incomplete
    ):
        return task
    rows = [
        r
        for r in cat.rows
        if r.article and r.article.casefold() == task.article.casefold()
    ]
    if len(rows) != 1 or rows[0].coverage:
        return task
    return replace(task, channels=(rows[0].channel,))


def resolve(task: Intent, prior: DialogueState | None, text: str, *, anchored=False):
    """Вернуть уточнённую задачу и перечень унаследованных параметров."""
    s = text.casefold().replace("ё", "е").strip()
    old = prior.task if prior else None
    from src.chat.strategy import resolve_study
    from src.tools.analysis import tasks

    if (
        task.article
        and re.search(r"^хватит ли\b", s)
        and not re.search(
            "материал|сырь|мощност|час|остат|запас|товар|недел|дн[яей]", s
        )
    ):
        raise Missing(
            replace(task, subject="forecast", actions=("forecast",)),
            "horizon",
            "На сколько недель проверить запас товара по прогнозу продаж?"
            if task.channel
            else "Нужно проверить запас товара по прогнозу продаж? Уточните канал и горизонт в неделях.",
        )
    if re.search(r"гарантир\w* (?:постав|отгруз|выпуск|продаж)", s):
        raise PeriodIssue(
            "Гарантировать поставку или продажи нельзя. Для оценки выполнимости нужны подтверждённые остатки, доступная мощность и сроки. Модель планирует по неделям."
        )
    if (
        not (prior and (prior.choice.plan or prior.choice.forecast))
        and re.search(r"когда (?:нужно )?заказать|срок заказа", s)
        and re.search("сырь|материал", s)
    ):
        raise PeriodIssue(
            "Дату заказа нельзя подтвердить по одному сроку поставки. Сначала рассчитайте выпуск и сырьё по прогнозу товара. Дата заказа указывается при известном сроке и неделе потребности."
        )
    if (
        old
        and re.fullmatch(
            r"(?:а )?(?:причин\w* (?:этого )?изменения|почему так)[?!. ]*", s
        )
        and set(old.metrics).intersection({"gross_margin", "margin_percent"})
        and old.subject == "report"
    ):
        return replace(
            task,
            prompt="Разложи изменение валовой маржи",
            metrics=("gross_margin",),
            channels=old.channels,
            baseline=old.baseline,
            reference=old.reference,
        ), ("metrics", "channels", "baseline")
    if study := resolve_study(task, prior, anchored):
        return study, ("study",) if study.study_id else ()
    slots = []
    # Явный возврат ко всем каналам снимает узкий фильтр, в том числе
    # в фразе «не только WB, а по всей компании».
    company = bool(
        re.search(
            r"по всем каналам|по всей компании|в целом по компании|сними фильтр канал",
            s,
        )
    )
    if (
        company
        and old
        and old.subject == "report"
        and old.metrics
        and not prior.pending
        and not task.article
        and not task.group
        and not (set(task.actions) - {"compare"})
        and (not task.channels or "не только" in s)
    ):
        compare = (
            "compare" in task.actions
            or "compare" in old.actions
            or task.baseline == "year_ago"
        )
        metrics = task.metrics or old.metrics
        baseline = task.baseline if re.search(r"год|предыдущ|г/г", s) else old.baseline
        if baseline == "selected" and task.period and not task.reference:
            raise Missing(task, "baseline", "С каким периодом сравнить новый срез?")
        return replace(
            task,
            channels=(),
            metrics=metrics,
            actions=("compare",) if compare else (),
            baseline=baseline,
            detail="channels" if "канал" in s or compare else "summary",
            reference=(task.reference or old.reference)
            if baseline == "selected"
            else None,
            channel_contribution=compare and metrics == ("revenue",),
        ), ("metrics",)

    if (
        prior
        and prior.pending == "metric"
        and task.channels
        and not task.metrics
        and not task.actions
    ):
        raise Missing(
            replace(old, channels=task.channels),
            "metric",
            "Какой показатель посмотреть по выбранному каналу?",
        )
    if (
        not prior
        and not task.metrics
        and not task.article
        and not task.actions
        and task.channels
        and not tasks(task)
    ):
        raise Missing(
            task, "metric", "Какой показатель посмотреть по выбранному каналу?"
        )
    if (
        not prior
        and task.actions == ("compare",)
        and not anchored
        and not tasks(task)
        and not task.metrics
        and not task.article
        and not re.search("канал|магазин", s)
    ):
        raise Missing(task, "metric", "Какой показатель сравнить?")
    if (
        prior
        and prior.pending == "retry"
        and old.drill
        and task.channel
        and not task.period
        and not task.metrics
        and not task.actions
    ):
        return replace(
            old,
            period=None,
            channels=task.channels,
            resume_after=prior.steps[: prior.completed],
        ), ("goal", "baseline")
    if (
        prior
        and prior.pending == "retry"
        and re.fullmatch(r"(?:продолжай|продолжи|повтори|попробуй снова)[.!]?", s)
    ):
        return replace(
            old,
            period=None if prior.report else old.period,
            resume_after=prior.steps[: prior.completed],
        ), ("goal",)
    horizon = duration(s)
    group = re.search(r'(?:групп|категори)\w*\s+[«"]([^»"]{1,100})[»"]', text, re.I)
    if "forecast" in task.actions and not task.article and not group:
        # Название может быть без кавычек. Конец задаёт предлог канала или горизонта.
        named = re.search(
            r"\b(групп[аыуе]|категори[ияю]|товар[ау]?)\s+(?!на\b|по\b|для\b|с\b)([^,;!?]{1,100}?)(?=\s+(?:на|по|для|в)\s|[,.!?;]|$)",
            text,
            re.I,
        )
        if named and not re.search(r"этого товара|этот товар|по прогнозу товара", s):
            term = named[2].strip(' «»"')
            if named[1].casefold().startswith("товар"):
                task = replace(task, article=term)
            else:
                task = replace(task, group=term)
    if group:
        task = replace(task, group=group[1])
    correction = bool(
        re.match(
            r"^(?:нет\b|поправка|точнее|я имел|вместо|а теперь|тогда|лучше|вернись к прошл)",
            s,
        )
    )
    if (
        prior
        and prior.pending
        and not re.search(r"сводк|отчет|отмен|обнови|новая задач", s)
    ):
        standalone = bool(
            task.metrics
            and re.search("сколько|как[иа]|покаж|вывед|сравни|сопоставь", s)
        ) or bool(set(task.actions) - {"product", "compare"} and not correction)
        if not standalone and (
            task.channels
            or task.metrics
            or task.period
            or task.article
            or horizon
            or task.baseline == "year_ago"
            or group
            or re.search("предыдущ|строк|позици|товар", s)
        ):
            task = replace(
                old,
                prompt=old.prompt + " " + task.prompt,
                period=task.period or old.period,
                article=task.article or old.article,
                channels=task.channels or old.channels,
                metrics=task.metrics or old.metrics,
                group=task.group or old.group,
                baseline=task.baseline
                if task.baseline != "previous" or prior.pending == "baseline"
                else old.baseline,
                channel_contribution=old.channel_contribution and not task.channels,
            )
            slots.append("goal")
    if (
        old
        and prior.pending in ("horizon", "channel")
        and "goal" in slots
        and re.search("хватит ли", old.prompt, re.I)
        and (horizon or task.horizon)
    ):
        horizon = horizon or task.horizon
        if horizon not in VALID:
            raise Missing(old, "horizon", "Доступны горизонты 1, 4, 8, 13 и 26 недель.")
        if not task.channel:
            raise Missing(
                replace(task, horizon=horizon),
                "channel",
                "Для какого канала сравнить запасы с прогнозом?",
            )
        return replace(
            task, horizon=horizon, actions=("forecast",), subject="forecast"
        ), tuple(slots)
    if old and not slots:
        if (
            old.subject == "forecast"
            and horizon is not None
            and not task.actions
            and not task.period
        ):
            task = replace(
                old,
                prompt=(
                    f"Прогноз продаж артикула {old.article}. "
                    if old.article
                    else "Прогноз группы. "
                    if old.group
                    else "Прогноз канала. "
                )
                + task.prompt,
                channels=task.channels or old.channels,
                actions=("forecast",),
                period=None,
                plan_id=None,
            )
            slots.append("forecast")
        elif (
            not task.article
            and not task.metrics
            and not task.group
            and not re.search(
                r"топ|товар|позици|артикул|качеств|данн|откуда|почему|объясн|метод|определени|что значит|как счит|что такое|какая сумма|сколько денег|наторгов",
                s,
            )
            and (
                (
                    not task.actions
                    and (task.channels or task.period)
                    and (len(s.split()) <= 8 or correction)
                )
                or task.actions == ("compare",)
                and not re.search("прогноз|план", s)
            )
        ):
            if (
                old.metrics
                and old.subject == "report"
                and not set(old.actions).intersection({"refresh", "scenario"})
            ):
                compare = "compare" in task.actions or "compare" in old.actions
                baseline = (
                    task.baseline if re.search(r"год|предыдущ|г/г", s) else old.baseline
                )
                if task.period and baseline == "selected":
                    raise Missing(
                        task, "baseline", "С каким периодом сравнить новый срез?"
                    )
                channels = task.channels or (
                    () if task.detail == "channels" else old.channels
                )
                task = replace(
                    task,
                    metrics=old.metrics,
                    channels=channels,
                    detail="channels" if compare and not channels else "summary",
                    actions=("compare",) if compare else (),
                    baseline=baseline,
                    reference=old.reference if baseline == "selected" else None,
                    channel_contribution=compare
                    and not channels
                    and old.metrics == ("revenue",),
                )
                slots.append("metrics")
            elif old.subject == "forecast" and task.channels and not old.article:
                task = replace(
                    task,
                    actions=("forecast",),
                    subject="forecast",
                    horizon=old.horizon,
                    group=old.group,
                )
                slots.append("forecast")
            elif old.article and task.period and not task.channels:
                task = replace(
                    task,
                    article=old.article,
                    channels=old.channels,
                    subject="product",
                    actions=("product",),
                )
                slots.append("article")
        elif (
            task.metrics
            and not task.channels
            and old.channels
            and correction
            and not task.actions
            and not task.article
        ):
            task = replace(task, channels=old.channels)
            slots.append("channels")
    if (
        "forecast" in task.actions
        and not set(tasks(task)).intersection(
            {"detect_anomaly", "check_stock", "review_forecast", "evaluate_forecast"}
        )
        and ("plan" not in task.actions or horizon is not None)
        and not re.search(
            "метод|объясн|последн|качеств|факт|ошиб|почему|обосн|провер|исходн|wape|недел[еи] прогноз",
            s,
        )
    ):
        if horizon is not None and horizon not in VALID:
            raise Missing(
                task,
                "horizon",
                "На сколько недель построить прогноз? Доступны 1, 4, 8, 13 и 26.",
            )
        task = replace(task, horizon=horizon or task.horizon or 4)
        if (
            not task.article
            and not task.group
            and re.search(r"\b(?:товар|групп|категори)\w*", s)
            and not re.search(r"эт\w* товар|позици|строк", s)
        ):
            raise Missing(
                task,
                "object",
                "Укажите товар и канал для прогноза, например артикул и площадку.",
            )
        if (
            task.article
            and not task.channels
            and not task.uid
            and not (prior and prior.choice.rows)
        ):
            raise Missing(
                task, "channel", "Для какого канала рассчитать прогноз товара?"
            )
    return task, tuple(slots)
