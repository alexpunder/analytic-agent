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
