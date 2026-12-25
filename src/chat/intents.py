"""Проверяемая часть поручения. Модель не может расширять границы запроса."""

import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Literal

from src.tools.calendar import (
    MONTHS,
    PeriodIssue,
    ResolvedPeriod,
    parse_period,
    resolved,
)

ALIASES = {
    "wb": r"\b(?:wb|вб|wildberries|вайлдберри[зс])\b",
    "ozon": r"\b(?:ozon|озон)(?:ом|[аеу])?\b",
    "yandex": r"\b(?:ям|яндекс(?:[ .-]маркет)?|yandex)\b",
    "retail": r"розни[цч]",
    "online": r"интернет[ -]магазин|\bим\b",
    "wholesale": r"\bопт",
    "golden_apple": r"золот\w+ яблок|\bзя\b",
}
METRICS = {
    "revenue": r"выруч|оборот",
    "margin_percent": r"марж",
    "gross_margin": r"валов\w* (?:прибыл|марж)|марж\w* в руб",
    "cost": r"себестоим",
    "operating_profit": r"опер(?:ацион\w*|\.)\s*прибыл|после (?:всех )?расходов площадк",
    "top5_share": r"(?:концентраци|дол[яию].*(?:пят|5)).*(?:клиент|покупател)",
    "clients": r"(?:сколько|количество|число) клиент",
    "average_shipment": r"средн\w* (?:сумм\w* )?отгруз",
    "recorded_hours": r"табел\w*.*час|час\w*.*(?:табел|производств)|(?:отработан\w*|учтен\w*) час|час\w* учтен",
    "expense_sales_commission": r"комисси",
    "expense_logistics": r"логистик",
    "average_check": r"средн\w* чек",
    "sale_checks": r"числ\w+ чек|количеств\w+ чек",
    "hours": r"трудочас|час\w* (?:труда|работы)",
    "productivity": r"производительност",
    "output_units": r"объем выпуск|сколько (?:штук |изделий |единиц )?(?:выпуст|произве)|выпуск в штук",
    "returned_units": r"возврат",
    "orders_value": r"заказ",
    "units": r"штук|продан\w+ шт",
    "physical_stock": r"остатк",
}


@dataclass(frozen=True)
class Intent:
    prompt: str
    period: ResolvedPeriod | None
    actions: tuple[str, ...]
    metrics: tuple[str, ...]
    channels: tuple[str, ...]
    article: str
    baseline: str
    pdf: bool
    reference: ResolvedPeriod | None = None
    catalog_id: str | None = None
    uid: str | None = None
    study_id: str | None = None
    study_action: str | None = None
    scenario_id: str | None = None
    delivery: Literal["auto", "pdf", "text"] = "auto"
    subject: Literal["report", "product", "plan", "forecast", "scenario"] = "report"
    detail: Literal["summary", "channels", "stores", "item"] = "summary"
    relative: bool = False
    direction: Literal["up", "down"] | None = None
    plan_id: str | None = None
    revisit_scenario: bool = False
    channel_contribution: bool = False
    horizon: Literal[1, 4, 8, 13, 26] | None = None
    group: str = ""
    season: bool = False
    proposed: tuple[str, ...] = ()
    resume_after: tuple[str, ...] = ()
    drill: Literal["up", "down"] | None = None

    @property
    def channel(self):
        return self.channels[0] if len(self.channels) == 1 else None

    def check_request(self, request, *, refresh=False, reference=False):
        expected = self.reference if reference else self.period
        actual = resolved(request)
        if expected and (actual.start, actual.end, actual.kind) != (
            expected.start,
            expected.end,
            expected.kind,
        ):
            raise PeriodIssue(
                f"Нужен период {expected.label}. Запрос других дат отклонён."
            )
        if reference and not expected:
            raise PeriodIssue("Уточните базу сравнения.")
        if refresh and "refresh" not in self.actions:
            raise PeriodIssue("Для новой версии явно попросите обновить отчёт.")
        if not expected and "forecast" in self.actions and not refresh:
            from src.reports.owners.periods import report_request

            if (
                resolved(request).start
                != report_request("week", period="last_closed").week_start
                or resolved(request).kind != "week"
            ):
                raise PeriodIssue("Уточните базовый период прогноза.")
        if not expected and not refresh and "forecast" not in self.actions:
            raise PeriodIssue("Уточните период сводки.")


current: ContextVar[Intent | None] = ContextVar("current_request", default=None)


# Ответ на уточнение должен содержать только период. Новый вопрос, даже
# с датой, не должен выполнять предыдущее поручение.
_PERIOD_WORD = re.compile(
    rf"(?:{'|'.join(MONTHS)})(?:ь|я|а|е|у|ом|ю|й)?|"
    r"недел\w*|мес(?:яц\w*)?|полугод\w*|год\w*|г|"
    r"перв\w*|втор\w*|трет\w*|четверт\w*|пят\w*|полн\w*|"
    r"позапрошл\w*|прошл\w*|предыдущ\w*|минувш\w*|последн\w*|"
    r"закрыт\w*|текущ\w*|эт(?:от|ого|ом|о|у)|вчера|начала|назад|"
    r"на|за|в|во|с|со|по|до|и|период|пожалуйста|ю|ую|я|ой|ая|ей"
)


def period_question(messages, reply):
    """Найти ожидающий даты запрос в том же диалоге, включая восстановленный."""
    if not messages or messages[-1].get("role") != "assistant":
        return None
    question_id = messages[-1].get("period_question_id")
    if not question_id or not all(
        _PERIOD_WORD.fullmatch(word)
        for word in re.findall(r"[^\W\d_]+", reply.casefold().replace("ё", "е"))
    ):
        return None
    return next(
        (
            msg
            for msg in reversed(messages)
            if msg.get("id") == question_id and msg.get("role") == "user"
        ),
        None,
    )


def understand(prompt, anchor=None):
    # Исправление меняет объект или дату, сохраняя исходный вид поручения.
    text = re.split(
        r"\b(?:нет,? лучше|поправка|точнее|я имел в виду)\b", prompt, flags=re.I
    )[-1].strip()
    if text != prompt.strip() and not re.search(
        "сводк|отч[её]т|сравн|покаж|сопостав|прогноз", text, re.I
    ):
        original = re.split(
            r"\b(?:нет,? лучше|поправка|точнее|я имел в виду)\b", prompt, flags=re.I
        )[0]
        if head := re.search(
            r"(?:сводк\w*|отч[её]т\w*|выручк\w*|прогноз\w*)", original, re.I
        ):
            text = head[0] + " " + text
    s = text.casefold().replace("ё", "е")

    def has(pattern):
        return bool(re.search(pattern, s))

    if (
        has(r"вчера(?!ш)")
        and not has("по вчера")
        or has(
            r"скользящ|последн\w* (?:семь|тридцать) дн|за квартал|сегодняшн|на этой неделе"
        )
    ):
        from src.tools.calendar import LIMITATION

        raise PeriodIssue(LIMITATION)
    if has(
        r"за (?:день|сутки|последн\w* \d+ недел)|(?:перв\w*|втор\w*|трет\w*|четверт\w*) квартал"
    ):
        raise PeriodIssue(
            "Доступны закрытые недели, календарные месяцы, полугодия и годы."
        )
    if has(r"ламод|lamoda|kaspi|каспи"):
        raise PeriodIssue(
            "Этот канал не входит в сводку. Из площадок доступны WB, Ozon и Яндекс Маркет."
        )
    pair = (
        re.split(r"\s+(?:и|с|против|относительно)\s+", s, maxsplit=1)
        if has("сравн|сопостав|против")
        else []
    )
    relative = has(
        r"(?:эт|данн|выбранн)\w* недел\w* (?:из )?отчет|недел\w* (?:этого |из )?отчета"
    )
    if relative and (not anchor or getattr(anchor, "kind", "week") != "week"):
        raise PeriodIssue("Откройте недельную сводку или укажите даты недели.")
    # Дата строки сырья может быть в будущем. Она не задаёт период отчёта.
    calendar_text = re.sub(r"вернись к (прошл\w+ недел\w*)", r"за \1", text, flags=re.I)
    if has(r"сырь|материал|закуп") and not has("отчет|сводк|выручк"):
        calendar_text = re.sub(r"\b(?:\d{4}-\d\d-\d\d|\d\d\.\d\d\.\d{4})\b", "", text)
    from src.tools.calendar import YEAR_REFERENCE

    season = has(r"прогноз|спрогноз|планиру\w* закуп|стратег|сценари|сезон") and has(
        r"октябр\w*\s*(?:[-–—]|по|до)\s*январ"
    )
    if season:
        calendar_text = re.sub(
            r"(?:с\s+)?октябр\w*\s*(?:[-–—]|по|до)\s*январ\w*",
            "",
            calendar_text,
            flags=re.I,
        )
    period = parse_period(calendar_text, anchor=anchor)
    year_reference = bool(YEAR_REFERENCE.search(s))
    if year_reference and not period and not anchor:
        raise PeriodIssue("Уточните основной период для сравнения год к году.")
    reference = None
    if (
        len(pair) == 2
        and period
        and parse_period(pair[0], anchor=anchor)
        and not re.search("предыдущ|прошл.*год", pair[1])
    ):
        reference = parse_period(pair[1], anchor=anchor)
        if reference and period.kind != reference.kind:
            raise PeriodIssue("Для сравнения нужны периоды одного типа.")
    channels = tuple(
        k
        for k, v in ALIASES.items()
        if has(v) and (k != "online" or "интернет" in s or re.search(r"\bИМ\b", text))
    )
    metrics = tuple(k for k, v in METRICS.items() if has(v))
    if not metrics and has(r"покаж\w* продаж\w* за") and has("пропуск|покрыт"):
        metrics = ("revenue", "units")
    if not metrics and has("сводк|отчет") and channels and has("отдельно|выдели"):
        metrics = ("revenue",)
    if "gross_margin" in metrics and not has("маржинальн|процент|%"):
        metrics = tuple(k for k in metrics if k != "margin_percent")
    if "recorded_hours" in metrics:
        metrics = tuple(k for k in metrics if k != "hours")
    if "orders_value" in metrics and has("реализаци") and has("сумм|руб"):
        metrics = tuple(dict.fromkeys((*metrics, "revenue")))
    if "units" in metrics and ("output_units" in metrics or "orders_value" in metrics):
        metrics = tuple(k for k in metrics if k != "units")
        if "orders_value" in metrics and not has("руб|сумм"):
            metrics = tuple(
                "orders_units" if k == "orders_value" else k for k in metrics
            )
    article = re.search(
        r"(?:\b(?:артикул\w*|sku)\s*[№:#]?\s*|(?=\b[A-Za-z]+[-_]?\d))([A-Za-zА-Яа-я0-9][\w./-]{0,80})",
        text,
        re.I,
    )
    if article and article[1].casefold() in {
        "на",
        "в",
        "этого",
        "товара",
        "по",
        "для",
        "и",
    }:
        article = None
    actions = []
    for action, pattern in [
        (
            "scenario",
            r"в расчет[еах].*%|(?:подними|снизь|увеличь|уменьши) цен.*%|что (?:будет,? )?если|сценари|безубыточ|минимальн.*цен|минимальн.*объем|сколько нужно продать|какую цену|на сколько может|при какой цене",
        ),
        (
            "quality",
            r"качеств\w+ данных|частичн|пропуск|чего не хватает|каких данных|полнот|покрытие данных|источник\w* данных|расхождени\w*.*(?:товар|сумм)|(?:товар|сводк).*расхождени",
        ),
        (
            "plan",
            r"сырь|материал|закуп|план\w* выпуск|необходим\w* выпуск|рассчита\w* выпуск",
        ),
        ("forecast", r"прогноз|спрогноз|чего ждать по продаж|ожидаем\w* продаж"),
        ("compare", r"сравн|сопостав|изменил|против|вклад|динамик|год к году|отклонен"),
        ("product", r"товар|артикул|\bsku\b|ассортимент"),
        ("report", r"сводк|отчет|pdf|пдф"),
        ("refresh", r"\bобнови(?:ть|те)?\b|пересобер|заново из источников"),
        ("open", r"готов\w* сводк|без обновлен|из архив|уже готов|сохраненн\w+ отчет"),
        (
            "recommend",
            r"рекоменд|посовет|что (?:делать|проверить|предпринять)|как улучшить",
        ),
    ]:
        if has(pattern):
            actions.append(action)
    if (
        season
        and "plan" in actions
        and has(r"планиру\w* закуп")
        and not has("рассчита|выпуск|сырь")
    ):
        actions.remove("plan")
    if season and "forecast" not in actions:
        actions.append("forecast")
    if "refresh" in actions and (has("не обнов") or "open" in actions):
        if not has("не обнов"):
            raise PeriodIssue("Открыть готовую версию или собрать новую?")
        actions.remove("refresh")
    if (
        not metrics
        and has(r"\bканал\w*\b")
        and has(r"\bвклад\w*\b")
        and not article
        and not has("прибыл|рентабельн|расход|производ|затрат")
    ):
        metrics = ("revenue",)
    contribution = bool(
        metrics == ("revenue",)
        and not channels
        and not article
        and has(r"\bканал\w*\b")
        and has(r"вклад|повлия|влияни")
        and not set(actions).difference({"compare", "open", "report"})
    )
    if contribution and "compare" not in actions:
        actions.append("compare")
    delivery = (
        "text"
        if has(
            r"без (?:pdf|пдф|файл\w*|вложени\w*)|только текст|(?:файл|pdf|пдф|вложение)\s+не (?:нуж\w*|надо|прикладыва\w*)|не прикладыва\w*"
        )
        else "pdf"
        if has(r"pdf|пдф")
        else "auto"
    )
    subject = next(
        (k for k in ("scenario", "plan", "forecast", "product") if k in actions),
        "report",
    )
    detail = (
        "stores"
        if has(r"магазин|точк") and not has("интернет")
        else "channels"
        if has("канал") or len(channels) > 1
        else "item"
        if article
        else "summary"
    )
    return Intent(
        text,
        period,
        tuple(actions),
        metrics,
        channels,
        article[1].rstrip(".") if article else "",
        "selected"
        if reference
        else "year_ago"
        if year_reference or has("год к году|год назад|годом ранее|прошл\\w* год|г/г")
        else "previous",
        delivery == "pdf",
        reference,
        season=season,
        delivery=delivery,
        subject=subject,
        detail=detail,
        channel_contribution=contribution and delivery != "pdf",
        relative=relative,
        drill=("down" if has("просев|просел|паден|снижен|упал|худш") else "up")
        if (
            "revenue" in metrics
            and has("канал")
            and has(r"товар|артикул|sku")
            and has("просев|просел|паден|снижен|упал|худш|вырос|рост|лучш")
        )
        else None,
        direction="down"
        if has("снижен|упал|паден|снизил")
        else "up"
        if has("рост|вырос|увеличил")
        else None,
    )


def available_period(intent, through, today):
    """Только текущий неявный календарный срез можно укоротить по дате 1С."""
    from src.reports.owners.models import calendar_start
    from src.reports.owners.periods import report_request

    p = intent.period
    if not p or p.kind == "week" or through >= p.end:
        return intent
    if (
        p.start != calendar_start(today, p.kind)
        or through < p.start
        or re.search(
            r"по вчера|\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}", intent.prompt, re.I
        )
    ):
        raise PeriodIssue(
            f"Запрошены даты {p.label}, а данные 1С доступны по {through:%d.%m.%Y}. Уточните период."
        )
    return replace(
        intent,
        period=resolved(
            report_request(p.kind, start=p.start, available=through, today=today)
        ),
    )
