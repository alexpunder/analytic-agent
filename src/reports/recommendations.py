"""Ограниченные решения для конкретных проверенных наблюдений."""

from src.reports.owners.comparison import _points
from src.reports.owners.presentation import CHANNELS
from src.reports.product_pdf import number
from src.tools.calendar import PeriodIssue


async def advise(a):
    i = a.intent
    if i.article:
        await a.load()
        row = a.rows[0]
        if row.cost is None:
            return [
                f"Факт · {row.article} — нет себестоимости.",
                "Рекомендация · проверьте соответствие SKU калькулятору. Оценивать изменение цены по марже пока нельзя.",
            ], a.refs
        if row.margin is None or not row.units or row.units < 0:
            raise PeriodIssue("Недостаточно данных для рекомендации по товару.")
        return [
            f"Факт · {row.article}, продано {number(row.units)} шт., валовая маржа {number(row.margin)} ₽.",
            "Рекомендация · проверьте скидки и себестоимость этой позиции до изменения цены."
            if row.margin <= 0
            else "Рекомендация · проверьте расходы канала и остаток перед решением об увеличении продаж.",
            "Для количественной оценки укажите изменение цены и объёма. Связь между ними не установлена.",
        ], a.refs
    if set(i.metrics).intersection(
        {"margin_percent", "gross_margin", "operating_profit"}
    ):
        from src.chat.requirements import AnswerRequirements

        checked = AnswerRequirements.from_intent(a.report, i).validate(a.report)
        refs = tuple(
            dict.fromkeys(
                ref
                for _, series in checked.rows
                if series
                for ref in series.current.source_refs
            )
        )
        if checked.status != "complete":
            return [
                "Рекомендация · сверьте покрытие себестоимости и расходов площадки. По неполным данным нельзя судить об изменении рентабельности."
            ], refs or (a.report.id,)
        return [
            "Рекомендация · сравните скидки, себестоимость и расходы канала для одних и тех же товаров. По одному показателю причину установить нельзя."
        ], refs
    if i.baseline == "selected":
        raise PeriodIssue(
            "Для рекомендации выберите сравнение с прошлым периодом или годом."
        )
    now, base = _points(a.report, "current"), _points(a.report, i.baseline)
    matches = [
        c
        for c in now
        if c in base and now[c][0] == base[c][0] and (not i.channels or c in i.channels)
    ]
    if not matches:
        raise PeriodIssue(
            "Нет сопоставимых данных. Рекомендация по каналам не подтверждена."
        )

    def delta(c):
        return now[c][1].value - base[c][1].value

    if any(
        w in i.prompt.lower() for w in ("вывод", "главн", "важн", "итог", "внимани")
    ):
        ordered = sorted(matches, key=lambda c: abs(delta(c)), reverse=True)[:3]
        lines = []
        refs = []
        for c in ordered:
            before, after = base[c][1], now[c][1]
            refs.extend((*before.refs, *after.refs))
            action = (
                "Проверьте возвраты и количество продаж."
                if delta(c) < 0
                else "Проверьте, сохранилась ли маржинальность."
                if delta(c) > 0
                else "Сопоставьте количество и среднюю цену."
            )
            lines.append(
                f"{CHANNELS[c]} · выручка {number(before.value)} → {number(after.value)} ₽, изменение {number(delta(c))} ₽. {action}"
            )
        lines.append(
            "В порядке абсолютного изменения среди сопоставимых каналов. Причина изменения по выручке не установлена."
        )
        return lines, tuple(dict.fromkeys(refs))
    c = min(matches, key=delta)
    before, after = base[c][1], now[c][1]
    action = (
        "сначала разберите снижение в этом канале"
        if delta(c) < 0
        else "проверьте, сохранилась ли маржа при такой динамике"
    )
    return [
        f"Факт · {CHANNELS[c]}, выручка с {getattr(a.report.context.periods, i.baseline).start:%d.%m.%Y} — {number(before.value)} ₽, с {a.report.context.periods.current.start:%d.%m.%Y} — {number(after.value)} ₽. Изменение {number(delta(c))} ₽.",
        "Гипотеза · мог измениться товарный состав. Причина по выручке не установлена.",
        f"Рекомендация · {action}. Сопоставьте количество, среднюю цену и возвраты общих SKU за обе даты. Если состав одинаков, проверьте цены этих позиций.",
    ], tuple(dict.fromkeys((*before.refs, *after.refs)))
