"""Детализация сопоставимого изменения выручки по полным товарным версиям."""

import re
from dataclasses import replace

from src.analytics.drivers import product_changes
from src.chat.events import progress
from src.reports.assortment import latest
from src.reports.owners.comparison import _points
from src.reports.owners.hybrid import working_report_service
from src.reports.owners.periods import report_request
from src.reports.owners.presentation import CHANNELS
from src.tools import products
from src.tools.calendar import PeriodIssue, resolved


def leader(now, base, task):
    """Выбрать канал по рублям в заданном направлении, без произвольного выбора при равенстве."""
    deltas = {
        c: now[c][1].value - base[c][1].value
        for c in CHANNELS
        if c in now and c in base and now[c][0] == base[c][0]
    }
    candidates = {
        c: abs(v)
        for c, v in deltas.items()
        if (v < 0 if task.drill == "down" else v > 0)
    }
    if not candidates:
        raise PeriodIssue(
            "У сопоставимых каналов нет изменений в заданном направлении."
        )
    tied = [c for c, v in candidates.items() if v == max(candidates.values())]
    if task.channel in tied:
        return task.channel
    if len(tied) > 1 or task.channels:
        raise PeriodIssue(
            "Уточните один канал для детализации — "
            + ", ".join(CHANNELS[c] for c in tied)
            + "."
        )
    return tied[0]


def alternatives(old, catalog, base, now, channels):
    """Ограничить анализ парами с совпадающими источниками и итогами каналов."""
    from src.analytics.drivers import investigate_decline

    def rows(catalog, channel, amount):
        items = [r for r in catalog.rows if r.channel == channel]
        if (
            channel in catalog.incomplete
            or any(r.coverage for r in items)
            or sum(r.revenue for r in items) != amount
        ):
            return []
        return items

    before, after = [], []
    for c in sorted(base.keys() & now.keys()):
        if base[c][0] != now[c][0]:
            continue
        left = rows(old, c, base[c][1].value)
        right = rows(catalog, c, now[c][1].value)
        if left and right:
            before.extend(left)
            after.extend(right)
        elif c in channels:
            return [
                "Суммы каналов и товаров требуют сверки. Гипотезы о падении не оценены."
            ]
    return investigate_decline(before, after, comparable=channels)


async def drilldown(analysis):
    """Сверить выбор канала, обе версии, состав источников и суммы до выдачи вклада."""
    r, i = analysis.report, analysis.intent
    if i.reference:
        request = i.reference.request
    else:
        span = getattr(r.context.periods, i.baseline, None)
        if not span:
            raise PeriodIssue("Нет сопоставимого периода для товарной детализации.")
        kind = getattr(span, "kind", "week")
        request = report_request(
            kind, start=span.start, through=span.end if kind != "week" else None
        )
        if not resolved(request).matches(span):
            raise PeriodIssue("Не совпадают границы базового периода.")
    service = working_report_service(analysis.app, analysis.store)
    run = await (
        service.find(request)
        if "open" in i.actions
        else service.resolve_owner_report(request)
    )
    if (
        not run
        or not resolved(request).matches(run.period)
        or not (other := await analysis.store.get(run.id))
        or other.context.methodology_version != r.context.methodology_version
    ):
        raise PeriodIssue("Нет совместимой версии за базовый период.")
    now, base = _points(r, "current"), _points(other, "current")
    channel = leader(now, base, i)
    if not i.reference:
        embedded = _points(r, i.baseline)
        if (
            channel not in embedded
            or embedded[channel][0] != base[channel][0]
            or embedded[channel][1].value != base[channel][1].value
            or leader(now, embedded, i) != channel
        ):
            raise PeriodIssue(
                "База сравнения изменилась. Сначала сверьте версии отчётов."
            )
    analysis.intent = replace(i, channels=(channel,))
    await analysis.load(all_rows=True)
    old = await latest(analysis.store, other.id)
    if not old and "open" not in i.actions:
        old = await products.collect_catalog(
            analysis.store, other.id, progress=progress.get()
        )
    if not old or old.report_id != other.id or channel in old.incomplete:
        raise PeriodIssue("Нет полного каталога базового периода.")
    before = [row for row in old.rows if row.channel == channel]
    if (
        not before
        or any(row.coverage for row in before)
        or any(
            sum(row.revenue for row in rows) != points[channel][1].value
            for rows, points in ((before, base), (analysis.rows, now))
        )
    ):
        raise PeriodIssue(
            "Суммы по товарам не подтверждают выручку канала. Нужна сверка каталогов."
        )
    amount = re.search(
        r"(?:топ[ -]?|^|\s)(\d+|три|пять|два)\s+(?:товар|позици|артикул)",
        i.prompt,
        re.I,
    )
    size = (
        {"три": 3, "пять": 5, "два": 2}.get(amount[1].lower(), amount[1])
        if amount
        else 3
    )
    if not 1 <= int(size) <= 10:
        raise PeriodIssue("Укажите от одной до десяти позиций.")
    lines = [
        CHANNELS[channel] + " · изменение выручки по товарам.",
        *product_changes(before, analysis.rows, direction=i.drill, limit=int(size)),
    ]
    if i.drill == "down":
        lines.extend(alternatives(old, analysis.catalog, base, now, (channel,)))
    if "recommend" in i.actions or re.search(
        "проверь|проверить|первая очередь", i.prompt, re.I
    ):
        lines.append(
            "Рекомендация · сверьте по дням остатки и условия акций. Причина изменения по вкладу в выручку не установлена."
        )
    return lines, (r.id, analysis.catalog.id, other.id, old.id)
