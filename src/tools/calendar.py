"""Календарные ограничения чата. Числа и границы не зависят от модели."""

import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

from src.reports.owners import periods
from src.reports.owners.models import OwnerReportRequest, calendar_start
from src.reports.owners.periods import Kind, Request, report_request

MONTHS = "январ феврал март апрел ма июн июл август сентябр октябр ноябр декабр".split()
MONTH_NAMES = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
WEEK_IN_MONTH = re.compile(
    r"\b(?:(?P<ordinal>перв|втор|трет|четверт|пят|последн)\w* |"
    r"(?P<number>\d{1,2})(?:-?(?:ю|я|ой|ую|ая|ей))? )?"
    r"(?P<full>полн\w* )?недел\w* (?:в )?"
    rf"(?P<month>{'|'.join(MONTH_NAMES)}|(?:{'|'.join(MONTHS)})е)"
    r"\b(?: (?P<year>\d{4})\b)?"
)
LIMITATION = "Поддерживаются закрытые недели с понедельника по воскресенье, календарные месяцы, полугодия и годы. Показать последнюю завершённую неделю?"


# Ссылка на аналогичный интервал задаёт базу сравнения и сохраняет
# гранулярность основного периода (например, месяц остаётся месяцем).
YEAR_REFERENCE = re.compile(
    r"\b(?:с|со|к|за|против|относительно|чем за) "
    r"(?:(?:аналогичн|соответствующ|сопоставим)\w*|т(?:от|ем|ой|у|ому) же) "
    r"(?:период|недел|месяц|полугод)\w* (?:прошл|предыдущ)\w* год\w*\b"
)


class PeriodIssue(ValueError):
    """Требуется уточнение до обращения к источникам."""


@dataclass(frozen=True)
class ResolvedPeriod:
    kind: Kind
    start: date
    end: date
    request: Request

    def matches(self, span):
        return span and (span.start, span.end, getattr(span, "kind", "week")) == (
            self.start,
            self.end,
            self.kind,
        )

    @property
    def label(self):
        return f"{self.start:%d.%m.%Y}–{self.end:%d.%m.%Y}"


def resolved(request: Request):
    if isinstance(request, OwnerReportRequest):
        return ResolvedPeriod(
            "week", request.week_start, request.week_start + timedelta(days=6), request
        )
    return ResolvedPeriod(request.kind, request.month_start, request.through, request)


def week_in_month(match: re.Match, now: date) -> date:
    """Номер недели определяется по понедельникам месяца, включая переходы года."""
    month = next(
        i for i, stem in enumerate(MONTHS, 1) if match["month"].startswith(stem)
    )
    year = int(match["year"] or now.year - (month > now.month))
    if not 1 <= year <= 9999:
        raise PeriodIssue("Проверьте год недели.")
    first = date(year, month, 1)
    first_monday = 1 + (-first.weekday()) % 7
    last_day = monthrange(year, month)[1] - (6 if match["full"] else 0)
    mondays = range(first_monday, last_day + 1, 7)
    if match["number"]:
        number = int(match["number"])
    elif match["ordinal"] == "последн":
        number = len(mondays)
    elif match["ordinal"]:
        number = ("перв", "втор", "трет", "четверт", "пят").index(match["ordinal"]) + 1
    else:
        raise PeriodIssue(
            "Уточните номер недели месяца или даты с понедельника по воскресенье."
        )
    if not 1 <= number <= len(mondays):
        raise PeriodIssue("В указанном месяце нет такой недели. Уточните даты.")
    return first.replace(day=mondays[number - 1])


def parse_period(
    text: str, *, today: date | None = None, anchor=None
) -> ResolvedPeriod | None:
    """Извлечь основной период. Сравнение с предыдущим и горизонт прогноза не меняют его."""
    now = today or periods.moscow_today()
    s = " ".join(text.lower().replace("ё", "е").split())
    s = YEAR_REFERENCE.sub(" ", s)
    s = re.sub(r"\bнедел(?:ю|я) назад\b", "прошлую неделю", s)
    if anchor and getattr(anchor, "kind", "week") == "week":
        s = re.sub(
            r"\b(?:(?:эт|данн|выбранн)\w* недел\w* (?:из )?отчета|недел\w* (?:этого |из )?отчета)\b",
            "",
            s,
        )
    if re.search(
        r"\b(?:сегодня|позавчера|вчера|вчерашн\w*|прошедш\w+ сутки|квартал\w*)\b",
        s.replace("по вчера", ""),
    ):
        raise PeriodIssue(LIMITATION)
    if re.search(
        r"\b(?:за вчера|вчерашн\w*|за сегодня|с понедельника|(?:за |за последние |последние )\d+ (?:дн\w*|сут\w*)|(?:эту|текущ\w*|нынешн\w*) недел\w*)\b",
        s,
    ):
        raise PeriodIssue(LIMITATION)

    def build(kind, start):
        try:
            return resolved(report_request(kind, start=start, today=now))
        except ValueError as e:
            raise PeriodIssue(LIMITATION) from e

    if re.search(r"недел\w* (?:до|перед) (?:эт|обсуж|выбран|указан)", s):
        if not anchor:
            raise PeriodIssue("Уточните, перед каким отчётом нужна неделя.")
        return build("week", anchor.start - timedelta(days=anchor.start.weekday() + 7))
    if named := WEEK_IN_MONTH.search(s):
        remaining = s[: named.start()] + " " + s[named.end() :]
        if WEEK_IN_MONTH.search(remaining) or re.search(
            r"\b(?:\d{4}-\d\d-\d\d|\d\d\.\d\d\.\d{4}|\d{1,2} (?:и|или))\b", remaining
        ):
            raise PeriodIssue("Уточните одну неделю или задайте её точные границы.")
        return build("week", week_in_month(named, now))
    month_names = MONTH_NAMES
    months = "|".join(month_names)
    if start := re.search(
        rf"\bнедел\w* с (\d{{1,2}}) ({months})(?: (\d{{4}}))?(?![\d ]*(?:по|[-–—]))\b",
        s,
    ):
        month = month_names.index(start[2]) + 1
        try:
            day = date(
                int(start[3] or now.year - (month > now.month)), month, int(start[1])
            )
        except ValueError as exc:
            raise PeriodIssue("Проверьте дату начала недели.") from exc
        return build("week", day)
    interval = re.search(
        rf"\b(\d{{1,2}}) ({months})(?: (\d{{4}})(?: года)?)?\s*(?:–|—|-|по)\s*(\d{{1,2}}) ({months})(?: (\d{{4}}))?\b",
        s,
    )
    if interval:
        m1, m2 = (month_names.index(interval[k]) + 1 for k in (2, 5))
        y2 = int(
            interval[6]
            or (
                int(interval[3]) + (m1 > m2)
                if interval[3]
                else now.year - (m2 > now.month)
            )
        )
        y1 = int(interval[3] or y2 - (m1 > m2))
        try:
            a, b = date(y1, m1, int(interval[1])), date(y2, m2, int(interval[4]))
        except ValueError as exc:
            raise PeriodIssue("Проверьте даты периода.") from exc
        s = s[: interval.start()] + f"{a}–{b}" + s[interval.end() :]
    if span := re.search(
        r"\b(\d{1,2})\s*(?:–|—|-|по)\s*(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b(?: (\d{4}))?",
        s,
    ):
        month = next(n for n, stem in enumerate(MONTHS, 1) if span[3].startswith(stem))
        year = int(span[4] or now.year - (month > now.month))
        s = (
            s[: span.start()]
            + f"{year}-{month:02}-{int(span[1]):02}–{year}-{month:02}-{int(span[2]):02}"
            + s[span.end() :]
        )
    iso = re.findall(r"\b(\d{4}-\d\d-\d\d|\d\d\.\d\d\.\d{4})\b", s)
    if iso:
        try:
            dates = [
                date.fromisoformat(d if "-" in d else "-".join(reversed(d.split("."))))
                for d in iso
            ]
        except ValueError as e:
            raise PeriodIssue("Проверьте даты периода.") from e
        for k in ("year", "half_year", "month", "week"):
            if k != "week" and calendar_start(dates[0], k) != dates[0]:
                continue
            if len(dates) == 2 and (p := build(k, dates[0])).end == dates[1]:
                return p
        if len(dates) == 1 and "недел" in s:
            return build("week", dates[0])
        raise PeriodIssue(LIMITATION)
    args = []
    for i, stem in enumerate(MONTHS, 1):
        for m in re.finditer(
            r"\b"
            + (r"ма(?:[йея]|ем)" if stem == "ма" else stem + r"(?:ь|я|е|а|у|ом|ю|ем)?")
            + r"\b(?: (\d{4}))?",
            s,
        ):
            if re.search(r"\d\s*$", s[: m.start()]):
                raise PeriodIssue(LIMITATION)

            year = int(m[1]) if m[1] else now.year - (i > now.month)
            args.append((m.start(), "month", date(year, i, 1)))
    for m in re.finditer(
        r"\b(перв\w*|втор\w*|[12](?:-?[ое])?) полугод\w*(?: (\d{4}))?", s
    ):
        args.append(
            (
                m.start(),
                "half_year",
                date(int(m[2] or now.year), 1 if m[1].startswith(("п", "1")) else 7, 1),
            )
        )
    for m in re.finditer(
        r"\b(позапрошл\w*|прошл\w*|предыдущ\w*|минувш\w*|последн\w* закрыт\w*|текущ\w*|эт(?:от|ого|ом|о)|с начала(?: текущего)?) (недел\w*|месяц\w*|мес\.?|полугод\w*|год\w*)",
        s,
    ):
        if re.search(
            r"(?:\bк|\bс|\bотносительно|\bчем|\bпротив) $", s[: m.start()]
        ) and not m[1].startswith("с начала"):
            continue
        kind = {"не": "week", "ме": "month", "по": "half_year", "го": "year"}[m[2][:2]]
        start = (
            now - timedelta(days=now.weekday())
            if kind == "week"
            else calendar_start(now, kind)
        )
        shifts = (
            0
            if m[1].startswith(("тек", "эт", "с нач"))
            else 2
            if m[1].startswith("поз")
            else 1
        )
        for _ in range(shifts):
            start = (
                start - timedelta(days=7)
                if kind == "week"
                else calendar_start(start - timedelta(days=1), kind)
            )
        args.append((m.start(), kind, start))
    if not args:
        for m in re.finditer(r"\b(20\d\d)\s*(?:год\w*|г\.?)?\b", s):
            if "за " in s[: m.start()] or "год" in m[0]:
                args.append((m.start(), "year", date(int(m[1]), 1, 1)))
    if not args:
        return None
    if len(args) > 1 and not re.search("сравн|сопостав|относительно|против|изменил", s):
        raise PeriodIssue(
            "Уточните один отчётный период или явно попросите сравнение двух периодов."
        )
    _, kind, start = sorted(args)[0]
    return build(kind, start)


def register_calendar(registry, archive):
    def resolve_period(query: str) -> str:
        """Проверить период по Москве без загрузки данных и сохранения сводки.

        Недели закрыты с понедельника по воскресенье включительно. Номер недели
        месяца определяется по понедельникам этого месяца. Если неделя не закрыта
        или период не распознан, вернётся пояснение, без подстановки месяца.

        Args:
            query: Вопрос с одним периодом, например «за первую неделю июня 2026».

        Returns:
            Границы ДД.ММ.ГГГГ–ДД.ММ.ГГГГ либо сообщение для уточнения запроса.
        """
        try:
            result = parse_period(query)
            return result.label if result else "Уточните отчётный период."
        except PeriodIssue as e:
            return str(e)

    async def get_available_periods() -> list[dict]:
        """Перечислить до 30 сохранённых рабочих периодов с их покрытием без сбора."""
        return [
            {
                "start": r.period.start,
                "end": r.period.end,
                "revision": r.revision,
                "coverage": r.data_status,
            }
            for r in await archive.recent_ready()
            if r.period
        ]

    registry.register(resolve_period)
    registry.register(get_available_periods)
