"""Проверка закреплённого прогноза по полным неделям без переобучения."""

import re
from datetime import UTC, datetime
from uuid import uuid4

from src.analytics.sales_projection import NAMES, WEEK
from src.core.config import MOSCOW
from src.reports import product_forecast as api
from src.reports.assortment import latest, save_version
from src.reports.owners.base import Contract, Date, Exact
from src.reports.owners.periods import moscow_today
from src.reports.product_pdf import number
from src.tools.calendar import PeriodIssue


class ActualReview(Contract):
    id: str
    report_id: str
    projection_id: str
    captured: datetime
    actual: dict[Date, Exact]
    issues: tuple[str, ...]


def requested_weeks(text, horizon):
    """Позиции внутри закреплённого прогноза, с единицы и включительно."""
    s = text.casefold().replace("ё", "е")
    if interval := re.search(
        r"(?:с\s+|недел\w*\s+)(\d+)(?:-й|-ой)?\s*(?:по|до|[-–—])\s*(\d+)(?:-ю|-ую)?(?:\s+недел\w*)?",
        s,
    ):
        start, end = map(int, interval.groups())
    elif re.search("все недели|весь горизонт|целиком|по неделям", s):
        start, end = 1, horizon
    elif m := re.search(
        r"(перв|втор|трет|четверт|последн|следующ)\w* недел|(\d+)-(?:ю|ую|й|я|ой) недел|недел\w*\s*№\s*(\d+)",
        s,
    ):
        start = end = (
            {
                "перв": 1,
                "втор": 2,
                "трет": 3,
                "четверт": 4,
                "последн": horizon,
                "следующ": 1,
            }[m[1]]
            if m[1]
            else int(m[2] or m[3])
        )
    else:
        return ()
    if not 1 <= start <= end <= horizon:
        raise PeriodIssue(
            f"У выбранного прогноза {horizon} нед. Укажите номер недели внутри горизонта."
        )
    return tuple(range(start, end + 1))


def forecast_detail(f, text):
    """Получить числа нужных недель и пояснить исторические показатели версии."""
    lines = explain(f)
    detail = []
    for n in requested_weeks(text, f.horizon):
        day = f.cutoff + (n - 1) * WEEK
        amount = f.predictions.get(day)
        value = (
            "нет подтверждённого прогноза"
            if amount is None
            else number(amount) + " шт."
        )
        detail.append(f"Неделя {n} с {day:%d.%m.%Y} — {value}.")
    if re.search(r"гарант|надеж|надёж|довер", text, re.I):
        detail.append(
            "Нет, прогноз не гарантирует объём продаж. Окна проверки относятся к прошлым неделям."
        )
    if "wape" in text.lower():
        detail.append(
            "WAPE — сумма абсолютных ошибок в штуках, делённая на сумму модулей фактических продаж, в процентах. При нулевой базе не определена. Чем ниже, тем меньше относительная ошибка."
        )
    if "mae" in text.lower():
        detail.append(
            "MAE — средняя абсолютная ошибка в шт. Показывает, на сколько штук в среднем прогноз расходился с фактом."
        )
    if "смещен" in text.lower():
        detail.append(
            "Смещение — среднее значение разности «прогноз минус факт». Плюс означает завышение, минус — занижение."
        )
    if f.predictions:
        detail.append(
            f"Суммарно за {f.horizon} нед. — {number(sum(f.predictions.values()))} шт."
        )
    return list(dict.fromkeys([*detail, *lines]))


def explain(f):
    origin = getattr(f, "history_cutoff", None) or f.cutoff
    boundary = "прогнозом" if origin == f.cutoff else "отсечением"
    if origin > f.cutoff or any(d >= origin or d.weekday() for d in f.history):
        raise PeriodIssue("Обнаружена дата вне периода обучения. Прогноз исключён.")
    n = 0
    while origin - (n + 1) * WEEK in f.history:
        n += 1
    lines = [
        f"{f.label} · прогноз продаж нетто в штуках с {f.cutoff:%d.%m.%Y}, горизонт {f.horizon} нед. История до {origin:%d.%m.%Y} (исключая дату), {len(f.history)} недель, непрерывно перед {boundary} {n}. Скрытый спрос при отсутствии товара неизвестен."
    ]
    if not f.method:
        lines.append("Истории недостаточно. Пропущенные продажи не заменены нулями.")
    elif getattr(f, "validation", None):
        lines.append(f.description())
        if f.validation.method != "current":
            lines.append(
                "Метод выбран по выигрышу на отдельном периоде для этого канала, уровня и горизонта. Ошибка выше рассчитана для выбранного объекта."
            )
        lines.append(
            "Контрольные окна могут пересекаться. Ошибка на прошлых данных не гарантирует будущую точность."
        )
        if f.validation.folds < 2:
            lines.append("Для оценки устойчивости недостаточно окон.")
    elif f.scores:
        lines.append(
            f"Выбран метод «{NAMES[f.method]}» по минимальной MAE, затем по абсолютному смещению на одинаковых прошлых окнах. Ошибки на истории не гарантируют будущую точность."
        )
        for s in f.scores:
            lines.append(
                f"{NAMES[s.method]} · MAE {number(s.mae)} шт., WAPE "
                + (
                    f"{number(s.wape)} %"
                    if s.wape is not None
                    else "не определена при нулевом факте"
                )
                + f", смещение {number(s.bias)} шт., окон {s.folds}, наблюдений {s.count}."
            )
    else:
        lines.append("Базовый метод без достаточного числа окон для проверки точности.")
    return lines + list(f.issues)


def compare(f, actual, today):
    expected = {f.cutoff + i * WEEK for i in range(f.horizon)}
    if (
        f.cutoff.weekday()
        or set(f.predictions) != expected
        or any(d >= (getattr(f, "history_cutoff", None) or f.cutoff) for d in f.history)
    ):
        raise PeriodIssue("Проверьте границы истории и горизонт версии.")
    days = sorted(d for d in expected if d + WEEK <= today and d in actual)
    if not days:
        raise PeriodIssue(
            "Нет завершённых недель с подтверждённым фактом для этой версии."
        )
    errors = [f.predictions[d] - actual[d] for d in days]
    absolute = sum(abs(x) for x in errors)
    total = sum(abs(actual[d]) for d in days)
    wape = (
        f"{number(100 * absolute / total)} %"
        if total
        else "не определена при нулевом факте"
    )
    label = (
        "Ретроспективное сравнение"
        if f.captured.astimezone(MOSCOW).date() > f.cutoff
        else "Сравнение с фактом"
    )
    return [
        f"{label} · {f.label}. Подтверждено {len(days)} из {f.horizon} недель. MAE {number(absolute / len(days))} шт., WAPE {wape}, смещение (прогноз минус факт) {number(sum(errors) / len(days))} шт.",
        *(
            f"С {d:%d.%m.%Y} прогноз {number(f.predictions[d])} шт., факт {number(actual[d])} шт."
            for d in days
        ),
    ]


async def review(analysis, check):
    from src.tools.products import archived_projection

    store, r, i = analysis.store, analysis.report, analysis.intent
    if not analysis.forecast or not (
        f := await archived_projection(store, r.id, analysis.forecast)
    ):
        raise PeriodIssue(
            "В этой версии нет выбранного прогноза. Уточните товар, канал и горизонт."
        )
    cat = await latest(store, r.id, version=f.catalog_id)
    if (
        not cat
        or cat.report_id != r.id
        or f.channel in cat.incomplete
        or i.channels
        and i.channels != (f.channel,)
    ):
        raise PeriodIssue("Не подтверждена версия каталога или канал прогноза.")
    rows = [
        row
        for row in cat.rows
        if row.channel == f.channel
        and (f.level != "group" or row.group)
        and api.selection(row, f.level, f.horizon) == f.key
    ]
    if (
        not rows
        or f.level == "product"
        and len(rows) != 1
        or i.article
        and (
            f.level != "product"
            or i.article.casefold()
            not in (rows[0].article.casefold(), rows[0].label.casefold())
        )
    ):
        raise PeriodIssue("Выбранный прогноз относится к другому товару или уровню.")
    refs = (f.catalog_id, f.id)
    analysis.projection = f
    if not check:
        return forecast_detail(f, i.prompt), refs
    today = moscow_today()
    stop = min(f.cutoff + f.horizon * WEEK, today)
    stop = f.cutoff + ((stop - f.cutoff) // WEEK) * WEEK
    if stop <= f.cutoff:
        raise PeriodIssue("С начала прогноза ещё не завершилась ни одна неделя.")
    if "open" in i.actions:
        saved = await latest(store, r.id, "actuals", f.id, ActualReview)
        if not saved or saved.report_id != r.id or saved.projection_id != f.id:
            raise PeriodIssue("Проверка этой версии ещё не сохранялась.")
    else:
        try:
            if f.channel in api.MARKET_IDS:
                actual, issues = await api.market_history(
                    r, rows[0], f.level, f.cutoff, stop
                )
            else:
                actual, issues = await api.onec_history(
                    store, r, rows[0], f.level, f.cutoff, stop, None, True
                )
        except (ValueError, OSError, api.RaskError, api.ODataIssue) as exc:
            raise PeriodIssue(
                "Факт не получен. Проверьте подключение и профиль источника."
            ) from exc
        actual = {
            d: v for d, v in actual.items() if f.cutoff <= d < stop and not d.weekday()
        }
        saved = ActualReview(
            id=str(uuid4()),
            report_id=r.id,
            projection_id=f.id,
            captured=datetime.now(UTC),
            actual=actual,
            issues=tuple(issues),
        )
        compare(f, actual, today)
        await save_version(store, r.id, "actuals", f.id, saved)
    analysis.actuals = {d: q for d, q in saved.actual.items() if d < stop}
    return compare(f, saved.actual, today) + list(saved.issues), (*refs, saved.id)
