"""Сохраняемый результат условного исследования и его представление для руководителя."""

from datetime import datetime, timedelta
from html import escape
from typing import Literal

from src.agent.strategy_search import Feedback
from src.analytics.decision_worker import Computation
from src.analytics.linked import SimulationResult
from src.analytics.optimization import action_cost
from src.analytics.policies import OptimizationRequest
from src.chat.messages import Chart
from src.chat.strategy import FACTORS
from src.reports.assortment import latest
from src.reports.owners.base import ID, Contract
from src.reports.owners.presentation import CHANNELS
from src.reports.product_pdf import number as fmt
from src.tools.calendar import PeriodIssue


class Study(Contract):
    version: Literal["study-v1"] = "study-v1"
    id: ID
    parent: ID | None = None
    report_id: ID
    catalog_id: ID
    snapshot: ID
    digest: ID
    season: bool
    created: datetime
    request: OptimizationRequest
    base: SimulationResult
    result: SimulationResult
    computation: Computation
    feedback: Feedback | None = None
    lines: tuple[str, ...]
    charts: tuple[Chart, ...]


async def read_study(store, report_id, catalog_id, ident):
    """Прочитать конкретный расчёт по версии и области владельца, без пересчёта."""
    record = (
        await latest(store, report_id, "study", catalog_id, Study, version=ident)
        if catalog_id and ident
        else None
    )
    if not record or (record.id, record.report_id, record.catalog_id) != (
        ident,
        report_id,
        catalog_id,
    ):
        raise PeriodIssue("Откройте сохранённое исследование этой сводки.")
    return record


def change(value, old):
    if old is None or value is None:
        return "нет оценки"
    return ("+" if value > old else "") + fmt(value - old)


def totals(label, result):
    return (
        f"{label} · спрос {fmt(result.total('demand'))} шт., исполнено {fmt(result.total('fulfilled'))}, "
        f"нехватка {fmt(result.total('shortage'))}, выпуск {fmt(result.total('production'))}, остаток на конец {fmt(result.weeks[-1].end_stock)} шт. "
        f"Выручка {fmt(result.total('revenue'))} ₽, валовая маржа {fmt(result.total('margin'))} ₽."
    )


def policy_name(policy):
    label = {
        "baseline": "исходные доли",
        "adapt": "по изменённому спросу",
        "margin": "приоритет маржи",
        "proportional": "пропорционально спросу",
    }[policy.allocation]
    advance = (
        f", ускорение поставок на {policy.advance_days} дн."
        if policy.advance_days
        else ""
    )
    return f"{label}, поправка выпуска {policy.output_pct:+d}%, запас на {policy.reserve_weeks} нед.{advance}"


def describe(request):
    s = request.scenario
    parts = []
    for field, label in FACTORS.items():
        value = getattr(s, field)
        if field == "shifts" and value:
            parts.append(
                f"{label} между каналами {sum(x.units for x in value)} шт. в неделю"
            )
        elif value:
            parts.append(
                f"{label} {fmt(value)}" + ("%" if field.endswith("_pct") else " дн.")
            )
    scope = CHANNELS.get(s.channel, "все каналы")
    return (
        "Условия · "
        + scope
        + " · "
        + (", ".join(parts) or "исходный прогноз")
        + ". Изменение мощности и поставок действует на общие ресурсы."
    )


def summarize(bundle, request, base, result, old):
    """Показать охват, условия, разницу с опорным планом и с предыдущим ходом."""
    snapshot = bundle.snapshot
    weeks = result.weeks
    start = weeks[result.target_offset].day
    end = weeks[-1].day + timedelta(days=6)
    lines = [
        ("Тестовые данные. " if snapshot.synthetic else "")
        + f"Условный расчёт за {start:%d.%m.%Y}–{end:%d.%m.%Y}. Решение на {weeks[0].day:%d.%m.%Y}. "
        f"Изделий {len({x.sku for x in snapshot.lines})}, строк по каналам {len(snapshot.lines)}.",
        describe(request),
        totals("Без изменений", base),
        totals("Сценарий", result),
        f"Изменение нехватки {change(result.total('shortage'), base.total('shortage'))} шт., валовой маржи {change(result.total('margin'), base.total('margin'))} ₽.",
    ]
    scenario = request.scenario
    if scenario.sku:
        lines.append(
            f"Изделие для изменения условий · {snapshot.inputs.items[scenario.sku].label[:120]}. Итог охватывает все связанные изделия."
        )
    for shift in scenario.shifts:
        lines.append(
            f"Перенос из канала {CHANNELS[shift.source[1]]} в канал {CHANNELS[shift.destination[1]]} · {shift.units} шт. в неделю."
        )
    if (scenario.delivery_delay or scenario.purchase_pct) and not any(
        m.kind == "purchase"
        for item in snapshot.inputs.stock.values()
        for m in item.receipts
    ):
        lines.append(
            "Нет подтверждённых будущих закупок в снимке. Изменение срока или объёма поставки на расчёт не повлияло."
        )
    volumes = bundle.volume()
    if sum(volumes.values()) != base.total("demand"):
        raise ValueError("Исходный спрос не совпадает с суммой товаров")
    grouped = {}
    for (_, group), volume in volumes.items():
        grouped[group] = grouped.get(group, 0) + volume
    top = sorted(grouped, key=lambda k: -grouped[k])[:3]
    lines.append(
        "Исходный прогноз по сопоставленным группам · "
        + ", ".join(f"{key[:60]} — {fmt(grouped[key])} шт." for key in top)
        + (
            f". Прочие — {fmt(sum(grouped[k] for k in grouped if k not in top))} шт."
            if len(grouped) > 3
            else "."
        )
    )
    if result.policy != base.policy:
        lines.append("Выбранное правило · " + policy_name(result.policy) + ".")
    if result.target_offset:
        lines.append(
            f"До сезона {result.target_offset} нед. На подготовке выпуск {fmt(result.total('production', whole=True) - result.total('production'))} шт. Нехватка {fmt(result.total('shortage', whole=True) - result.total('shortage'))} шт."
        )
    if old and old.snapshot == snapshot.id:
        lines.append(
            f"К предыдущему варианту · нехватка {change(result.total('shortage'), old.result.total('shortage'))} шт., маржа {change(result.total('margin'), old.result.total('margin'))} ₽."
        )
    if first := next((w for w in weeks if w.shortage), None):
        lines.append(
            f"Первая нехватка на неделе с {first.day:%d.%m.%Y} · {fmt(first.shortage)} шт. До этой даты проверьте остатки и сроки поступлений."
        )
    if result.opening_deficit:
        lines.append(
            f"На старте есть непокрытые обязательства по {len(result.opening_deficit)} позициям."
        )
    if result.total("margin") is None:
        lines.append(
            "Без полного покрытия цен и себестоимости общая маржа и её изменение неизвестны."
        )
        if result.total("covered_margin") is not None:
            lines.append(
                f"Только строки с ценой и себестоимостью · маржа {fmt(result.total('covered_margin'))} ₽ на {fmt(result.total('covered_sales'))} из {fmt(result.total('fulfilled'))} проданных шт. Частичная маржа не используется для выбора победителя."
            )
    if constrained := next((w for w in weeks if w.gaps), None):
        lines.append(
            f"Нехватка для запрошенных партий на {constrained.day:%d.%m.%Y}. В расчёте выпуск сокращён. До закупки сверьте сроки и нормы."
        )
        for k, amount in sorted(constrained.gaps.items())[:3]:
            if k.startswith("hours/"):
                label, unit = "Часы участка " + k.split("/", 1)[1], "ч"
            else:
                item = snapshot.inputs.items[k]
                label, unit = "Сырьё или материал · " + item.label[:120], item.unit[:24]
            lines.append(
                f"{label} · недостаёт {fmt(amount) if amount >= 1 or not amount else str(amount)} {unit}."
            )
    material_gap = next(
        (
            (week, key)
            for week in weeks
            for key in sorted(week.gaps)
            if not key.startswith("hours/") and week.gaps[key] > 0
        ),
        None,
    )
    if material_gap:
        week, key = material_gap
        item = snapshot.inputs.items[key]
        lines.append(
            f"Первый дефицит сырья или материалов на {week.day:%d.%m.%Y} · {item.label[:120]}, недостаёт {fmt(week.gaps[key])} {item.unit[:24]}."
        )
    elif snapshot.inputs.recipes:
        lines.append(
            "Для партий при заданной мощности нехватка материалов не выявлена. Это не гарантирует покрытие всего спроса."
        )
    for channel in sorted({r.channel for r in snapshot.lines}):
        rows = [w.channels[channel] for w in weeks[result.target_offset :]]
        lines.append(
            f"{CHANNELS[channel]} · исходный прогноз {fmt(sum(v for (c, _), v in volumes.items() if c == channel))} шт., исполнено {fmt(sum(x[0] for x in rows))} шт., дефицит {fmt(sum(x[1] for x in rows))} шт."
        )
    if not snapshot.capacity:
        lines.append(
            "Нет графика или четырёх полных недель с выпуском и часами. Ограничение часов не проверено."
        )
    for item in snapshot.capacity:
        source = "оценка по истории" if item.source == "historical" else "график"
        hours = sum(h * (100 + request.scenario.capacity_pct) / 100 for h in item.hours)
        used = sum(w.used_hours[item.site] for w in weeks)
        lines.append(
            f"Участок {item.site} · занято {fmt(used)} из {fmt(hours)} ч за весь расчёт, {source}."
        )
    if any(bundle.excluded.values()):
        lines.append(
            "Ограничения охвата · "
            + ", ".join(f"{key} — {n}" for key, n in bundle.excluded.items() if n)
            + "."
        )
    charts = [
        Chart(
            title="Изделия по неделям",
            unit="шт.",
            kind="line",
            series={
                name: {w.day.isoformat(): str(getattr(w, key)) for w in weeks}
                for name, key in (
                    ("Свободный остаток", "end_stock"),
                    ("Нехватка", "shortage"),
                    ("Выпуск", "production"),
                )
            },
        )
    ]
    if snapshot.capacity:
        charts.append(
            Chart(
                title="Занятые часы по участкам",
                unit="ч",
                kind="line",
                series={
                    a.site: {
                        w.day.isoformat(): str(w.used_hours[a.site]) for w in weeks
                    }
                    for a in snapshot.capacity
                },
            )
        )
    return lines, charts


def findings(data, req, result, lines, charts):
    """Пояснить пределы поиска, эффект и проверку устойчивости на дополнительных условиях."""
    if data.note:
        lines.append(data.note)
    if risk := data.risk:
        lines.append(
            f"Дефицит возник в {risk.shortages} из {risk.completed} испытаний. Условная частота на истории, без оценки вероятности в будущем."
        )
        if risk.shortage_distribution:
            charts.append(
                Chart(
                    title="Распределение дефицита по интервалам, шт.",
                    unit="испытаний",
                    series={
                        "Частота": {
                            k: str(v) for k, v in risk.shortage_distribution.items()
                        }
                    },
                )
            )
        for key, label in (
            ("fulfilled", "Продажи, шт."),
            ("margin", "Валовая маржа, ₽"),
            ("shortage", "Дефицит, шт."),
            ("stock", "Остаток, шт."),
            ("hours", "Часы"),
        ):
            if key in risk.ranges:
                a, b, c = risk.ranges[key]
                lines.append(
                    f"{label} · минимум {fmt(a)}, среднее {fmt(b)}, максимум {fmt(c)}."
                )
        charts.append(
            Chart(
                title="Разброс в испытаниях",
                unit="шт.",
                series={
                    label: dict(
                        zip(
                            ("Минимум", "Среднее", "Максимум"),
                            map(str, risk.ranges[key]),
                            strict=True,
                        )
                    )
                    for key, label in (
                        ("fulfilled", "Продажи"),
                        ("stock", "Остаток"),
                        ("shortage", "Дефицит"),
                    )
                },
            )
        )
    if not (search := data.search):
        return
    priority = {
        "tradeoffs": "маржа, дефицит и запас",
        "margin": "маржа",
        "stock": "средний запас",
        "shortage": "дефицит",
    }[req.goal]
    lines.append(
        f"Цель · {priority}. Проверено {len(search.attempts)} вариантов. "
        + ("Время вышло. " if search.timed_out else "")
        + (
            "Проверена вся заданная сетка правил."
            if search.exhausted
            else "Сравнение ограничено проверенными правилами."
        )
    )
    rates = [
        f"{label} {fmt(getattr(req, k))} {unit}"
        for k, label, unit in (
            ("transfer_rate", "перемещение", "₽/шт."),
            ("holding_rate", "хранение", "₽/шт./нед."),
            ("expedite_cost", "ускорение", "₽ однократно"),
        )
        if getattr(req, k) is not None
    ]
    if rates:
        lines.append(
            "При известной марже критерий выбора учитывает заданные расходы за весь горизонт с подготовкой. Тарифы · "
            + ", ".join(rates)
            + "."
        )
    if req.transfer_rate is None or req.holding_rate is None:
        lines.append(
            "Часть тарифов перемещения или хранения неизвестна. Сравнение не включает отсутствующие расходы."
        )
    limits = [
        f"{label} {fmt(getattr(req, k))}"
        for k, label in (
            ("min_margin", "маржа от, ₽"),
            ("max_shortage", "дефицит до, шт."),
            ("max_inventory", "средний запас до, шт."),
            ("purchase_budget", "бюджет до, ₽"),
        )
        if getattr(req, k) is not None
    ]
    if limits:
        lines.append("Ограничения · " + ", ".join(limits) + ".")
    if not search.selected:
        reasons = sorted({x.reason for x in search.attempts if x.reason})
        lines.append(
            "Нет подтверждённого решения. "
            + (
                "; ".join(reasons)
                or "Для приоритета маржи нужно полное покрытие затрат."
            )
        )
        return
    for i, x in enumerate(search.selected, 1):
        lines.append(
            f"Вариант {i} с {result.weeks[0].day:%d.%m} · {policy_name(x.policy)}. Маржа {fmt(x.margin)} ₽ ({change(x.margin, result.total('margin'))}), нехватка {fmt(x.shortage)} шт. ({change(x.shortage, result.total('shortage'))}), средний запас {fmt(x.inventory)} шт. ({change(x.inventory, result.average_inventory)})."
        )
        if rates or x.known_cost:
            lines.append(
                f"Отправлено в каналы {fmt(x.transferred)} шт., известные расходы действий {fmt(x.known_cost)} ₽."
            )
        if x.margin is not None and result.total("margin") is not None:
            extra = (
                x.margin
                - result.total("margin")
                - x.known_cost
                + action_cost(result, req)
            )
            if extra > 0:
                lines.append(
                    f"Порог дополнительных расходов относительно исходного варианта {fmt(extra)} ₽. При превышении выигрыш по марже исчезает."
                )
            elif extra < 0:
                lines.append(
                    f"Потеря по марже с заданными расходами {fmt(-extra)} ₽. Проверьте ценность снижения дефицита или запаса."
                )
        for factor, label in (
            ("-10", "Спрос −10 п. п."),
            ("10", "Спрос +10 п. п."),
            ("delay", "Задержка ещё на 7 дней"),
            ("capacity", "Мощность −20 п. п."),
        ):
            v = data.stresses.get(f"{i}/{factor}")
            b = data.stresses.get(f"0/{factor}")
            if not v or not b:
                continue
            if v.reason:
                lines.append(f"{label} · вариант {i} не прошёл проверку. {v.reason}.")
                continue
            if b.shortage is None:
                lines.append(f"{label} · нет допустимой базы сравнения.")
                continue
            review = v.shortage > b.shortage or (
                None not in (v.margin, b.margin)
                and v.margin - v.known_cost < b.margin - b.known_cost
            )
            lines.append(
                f"{label} · дефицит {fmt(v.shortage)} шт., маржа {fmt(v.margin)} ₽, средний запас {fmt(v.inventory)} шт. "
                + (
                    "Пересмотрите вариант, есть ухудшение относительно исходного правила."
                    if review
                    else "Пороги соблюдены. Сверьте издержки смены плана."
                )
            )
    charts.append(
        Chart(
            title="Сравнение решений",
            unit="шт.",
            series={
                label: {
                    f"Вариант {i}": str(getattr(x, k))
                    for i, x in enumerate(search.selected, 1)
                }
                for label, k in (
                    ("Средний запас", "inventory"),
                    ("Нехватка", "shortage"),
                )
            },
        )
    )
    lines.append(
        "Перед изменениями подтвердите сроки, перемещения и затраты на хранение. Закупки и цены не изменены."
    )


def render_study(study):
    """Сформировать PDF только из закреплённого расчёта без подключения к источникам."""
    from src.reports.owners.pdf_exports import weasyprint_executable
    from src.reports.owners.weasy_pdf import render_html_pdf

    body = "".join(f"<p>{escape(line)}</p>" for line in study.lines)
    rows = "".join(
        f"<tr><td>{w.day:%d.%m.%Y}</td>"
        + "".join(
            f"<td>{fmt(x)}</td>"
            for x in (
                w.demand,
                w.fulfilled,
                w.shortage,
                w.production,
                w.end_stock,
                w.margin,
            )
        )
        + "</tr>"
        for w in study.result.weeks
    )
    return render_html_pdf(
        """<!doctype html><html lang="ru"><meta charset="utf-8"><style>
    @page {size:A4; margin:17mm; @bottom-right{content:counter(page)}}
    body{font:11pt 'Segoe UI',sans-serif;color:#193142}h1,h2{color:#135d62}
    p,tr{break-inside:avoid}p{line-height:1.35}p:nth-child(-n+6){padding:8px;background:#edf5f5;border-radius:6px}
    table{width:100%;border-collapse:collapse;font-size:9pt;text-align:right}td,th{padding:5px;border-bottom:1px solid #bfced4}
    </style><h1>Сводка · Исследование</h1>"""
        + body
        + "<h2>План по неделям</h2><table><thead><tr><th>С даты</th><th>Спрос</th><th>Продано</th><th>Дефицит</th><th>Выпуск</th><th>Запас</th><th>Маржа, ₽</th></tr></thead><tbody>"
        + rows
        + "</tbody></table><p>Объёмы в штуках. Прочерк означает отсутствие оценки.</p></html>",
        weasyprint_executable(),
    )
