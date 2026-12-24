"""Проверяемая часть поручения. Модель не может расширять границы запроса."""

import re
from contextvars import ContextVar
from dataclasses import dataclass, replace

from src.tools.calendar import PeriodIssue, ResolvedPeriod, parse_period, resolved

ALIASES = {
    "wb": r"\b(?:wb|вб|wildberries|вайлдберри[зс])\b",
    "ozon": r"\b(?:ozon|озон)[аеу]?\b",
    "yandex": r"\b(?:ям|яндекс(?:[ .-]маркет)?|yandex)\b",
    "retail": r"розни[цч]",
    "online": r"интернет[ -]магазин|\bим\b",
    "wholesale": r"\bопт",
    "golden_apple": r"золот\w+ яблок|\bзя\b",
}
METRICS = {
    "revenue": r"выруч|оборот",
    "margin_percent": r"марж",
    "gross_margin": r"валов\w* прибыл",
    "cost": r"себестоим",
    "operating_profit": r"операцион\w* прибыл",
    "average_check": r"средн\w* чек",
    "sale_checks": r"числ\w+ чек|количеств\w+ чек",
    "hours": r"трудочас|час\w* (?:труда|работы)",
    "productivity": r"производительност",
    "output_units": r"объем выпуск",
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
    scenario_id: str | None = None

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
    period = parse_period(text, anchor=anchor)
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
            r"что (?:будет,? )?если|сценари|безубыточ|минимальн.*цен|минимальн.*объем|сколько нужно продать|какую цену|на сколько может|при какой цене",
        ),
        (
            "quality",
            r"качеств\w+ данных|частичн|пропуск|чего не хватает|каких данных|полнот|покрытие данных|источник\w* данных",
        ),
        ("plan", r"сырь|план\w* выпуск|необходим\w* выпуск"),
        ("forecast", r"прогноз|спрогноз"),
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
    if "refresh" in actions and (has("не обнов") or "open" in actions):
        if not has("не обнов"):
            raise PeriodIssue("Открыть готовую версию или собрать новую?")
        actions.remove("refresh")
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
        if has("год к году|год назад|прошл\\w* год|г/г")
        else "previous",
        has(r"pdf|пдф"),
        reference,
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
