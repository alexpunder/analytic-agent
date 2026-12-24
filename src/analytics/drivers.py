"""Вклады — арифметические тождества. Наблюдения не устанавливают причинность."""

from decimal import Decimal
from statistics import median

from src.analytics.business import WEEK, continuous
from src.reports.owners.calculations import rounded
from src.reports.owners.presentation import CHANNELS
from src.reports.product_pdf import number
from src.tools.calendar import PeriodIssue


def split_change(before, after, q0, q1):
    if q0 is None or q1 is None or q0 <= 0 or q1 <= 0:
        return Decimal(0), Decimal(0), after - before
    p0, p1 = before / q0, after / q1
    price = rounded((p1 - p0) * (q1 + q0) / 2)
    volume = rounded((q1 - q0) * (p1 + p0) / 2)
    return price, volume, after - before - price - volume


def breakdown(report, intent):
    base = intent.baseline
    if base == "selected":
        raise PeriodIssue("Для разложения выберите предыдущий период или год к году.")
    earlier = getattr(report.context.periods, base)
    if not earlier:
        raise PeriodIssue("Нет сопоставимого периода.")
    lines = [
        f"База {earlier.start:%d.%m.%Y}–{earlier.end:%d.%m.%Y}. Влияния рассчитаны по средним двух периодов. Изменение средней цены включает смену ассортимента. Причины не установлены."
    ]
    refs = []
    for c in intent.channels or getattr(report.sections[0].payload, base + "_channels"):
        rows = {
            m.current.definition_id: m
            for s in report.sections
            for m in s.metric_series()
            if m.current.channel == c and not m.current.dimension
        }
        count = (
            "sale_checks"
            if c == "retail"
            else "realized_units"
            if c in ("wb", "ozon", "yandex")
            else "units"
        )

        def pair(key, rows=rows):
            m = rows.get(key)
            p = getattr(m, base, None)
            if (
                not p
                or not getattr(m, base + "_change")
                or p.data_status != "complete"
                or m.current.data_status != "complete"
                or p.methodology_version != m.current.methodology_version
                or p.unit != m.current.unit
            ):
                return None, None
            refs.extend((*m.current.source_refs, *p.source_refs))
            return p.value, m.current.value

        r0, r1 = pair("revenue")
        q0, q1 = pair(count)
        if (
            r0 is None
            or r1 is None
            or c not in getattr(report.sections[0].payload, base + "_channels")
        ):
            lines.append(f"{CHANNELS[c]} · нет сопоставимой выручки.")
            continue
        price, volume, residual = split_change(r0, r1, q0, q1)
        p, q = (
            ("средний чек", "число чеков")
            if c == "retail"
            else ("средняя цена", "объём")
        )
        known = q0 and q1 and min(q0, q1) > 0
        effect = (
            f"{p} {number(price)} ₽, {q} {number(volume)} ₽"
            if known
            else "нет сопоставимого количества, вклады не определены"
        )
        lines.append(
            f"{CHANNELS[c]} · изменение {number(r1 - r0)} ₽, {effect}, неразложенный остаток {number(residual)} ₽."
        )
    return lines, tuple(dict.fromkeys(refs))


def product_changes(before, after, *, direction=None, limit=10):
    """Сверить полный вклад по UID, затем выбрать до десяти изменений в рублях."""

    def index(rows):
        result = {r.uid: r for r in rows}
        if len(result) != len(rows):
            raise PeriodIssue("Повторные идентификаторы позиций. Нужна сверка.")
        return result

    old, new = index(before), index(after)
    groups = {
        "общие": Decimal(0),
        "только в текущем": Decimal(0),
        "только в базе": Decimal(0),
    }
    deltas = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        delta = (b.revenue if b else 0) - (a.revenue if a else 0)
        groups[
            "общие" if a and b else "только в базе" if a else "только в текущем"
        ] += delta
        deltas.append((b or a, delta))
    total = sum(r.revenue for r in after) - sum(r.revenue for r in before)
    if total != sum(groups.values()):
        raise PeriodIssue("Не сошлась сумма изменений.")
    if direction:
        deltas = [
            (r, v) for r, v in deltas if (v < 0 if direction == "down" else v > 0)
        ]
    top = sorted(deltas, key=lambda x: -abs(x[1]))[:limit]
    return [
        f"Изменение {number(total)} ₽. "
        + ", ".join(f"{k} {number(v)} ₽" for k, v in groups.items())
        + ".",
        *([] if top else ["Позиций с таким направлением изменения нет."]),
        *(
            f"{r.channel} · {r.article or r.label} — вклад {number(v)} ₽"
            for r, v in top
        ),
        f"Остальные позиции {number(total - sum(v for r, v in top))} ₽. Отсутствие позиции в одном периоде не доказывает вывод товара.",
    ]


def anomaly(history):
    if not continuous(history, 13):
        return "Для проверки нужна последняя неделя и минимум 12 предшествующих без пропусков."
    ordered = sorted(history)
    day = ordered[-1]
    base = [history[d] for d in ordered[-13:-1]]
    center = median(base)
    mad = median([abs(x - center) for x in base])
    if not mad:
        return "Разброс MAD равен нулю. Подтвердить выброс этим методом нельзя."
    z = Decimal("0.6745") * (history[day] - center) / mad
    flag = "возможный выброс" if abs(z) > Decimal("3.5") else "порог не превышен"
    seasonal = history.get(day - 52 * WEEK)
    return f"Неделя с {day:%d.%m.%Y} — {number(history[day])} шт. Медиана 12 недель {number(center)}, MAD {number(mad)}, модифицированная z-оценка {number(z)} (порог ±3,5) — {flag}. 52 недели назад {number(seasonal)} шт. Причина не установлена."
