"""Вариант хранится отдельно от факта, прогноза и рабочего плана."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from src.analytics.scenarios import Result, parse, simulate, threshold
from src.chat.selection import remember, selection
from src.reports.assortment import latest, save_version
from src.reports.owners.calculations import rounded
from src.reports.product_pdf import number
from src.tools.calendar import PeriodIssue


async def production(a, req):
    from src.tools.working_plan import create_product_plan, review_flags

    change = next(
        (x for x in req.changes if x.field == "units" and x.mode == "percent"), None
    )
    f = a.projection
    if not change or not f or f.level != "product" or len(a.rows) != 1:
        raise PeriodIssue(
            "Для условного выпуска нужен прогноз одного сопоставленного SKU и процент изменения объёма."
        )
    trial = f.model_copy(
        update={
            "id": str(uuid4()),
            "predictions": {
                k: rounded(change.apply(v), 4) for k, v in f.predictions.items()
            },
        }
    )
    with TemporaryDirectory() as temp:
        settings = a.app.model_copy(
            update={"production_plan_db_path": Path(temp) / "trial.sqlite"}
        )
        try:
            result = await create_product_plan(
                settings, a.store, a.report, a.catalog, a.rows, f.horizon, pinned=trial
            )
        except (ValueError, OSError, KeyError) as exc:
            raise PeriodIssue(
                "Для выпуска проверьте соответствие SKU, спецификации, остатки 1С и горизонт прогноза."
            ) from exc
    p = result.plan
    return [
        "Условный проект по изменённому прогнозу. Требуется проверка ответственным сотрудником.",
        *review_flags(p),
        *(
            f"{r.week:%d.%m.%Y} · "
            + ("выпуск" if r.role == "manufacture" else "к закупке")
            + f" · {p.items[r.key].label[:100]} — {number(r.quantity)} {p.items[r.key].unit}. "
            + " ".join(r.issues)
            for r in p.rows
        ),
    ]


async def scenario(a):
    intent = a.intent
    all_rows = not intent.article and bool(
        re.search("все[мх]? товар|весь ассортимент|всему каналу", intent.prompt, re.I)
    )
    if not intent.article and not (all_rows and intent.channel):
        raise PeriodIssue(
            "Укажите один артикул и канал или явно выберите все товары канала."
        )
    plan = "plan" in intent.actions
    await a.load(all_rows=all_rows, forecast=plan)
    if not all_rows:
        remember(a.catalog, a.rows)
    req = parse(intent.prompt, a.report, a.catalog, a.rows)
    label = (
        f"{a.rows[0].channel} · {a.rows[0].article or a.rows[0].label}"
        if len(a.rows) == 1
        else f"{intent.channel} · {len(a.rows)} позиций"
    )
    lines = [
        label
        + " · условный расчёт. Неизменные параметры зафиксированы. Реакция спроса на цену не оценивалась."
    ]
    if req.goal != "what_if":
        if len(a.rows) != 1:
            raise PeriodIssue("Для порога нужен один товар.")
        lines.append(threshold(req, a.rows[0]))
        if req.goal == "break_even":
            lines.append(
                "Себестоимость принята за все переменные затраты. Постоянные расходы заданы в вопросе."
            )
        return lines, a.refs
    before, result = simulate(req, a.rows, str(uuid4()))
    for key, title, unit in (
        ("units", "Количество", "шт."),
        ("revenue", "Выручка", "₽"),
        ("gross", "Валовая маржа", "₽"),
        ("expenses", "Расходы площадки", "₽"),
    ):
        old = before[key]
        new = getattr(result, key)
        lines.append(
            f"{title} · факт {number(old)} → вариант {number(new)} {unit}, изменение {number(new - old)} {unit}".rstrip(
                "."
            )
            + "."
            if old is not None
            else title + " · нет полной базы для сравнения."
        )
    if result.expenses is not None and result.gross is not None:
        lines.append(
            f"После вычета указанных расходов {number(result.gross - result.expenses)} ₽. Прочие статьи прибыли не учитываются."
        )
    refs = a.refs
    if intent.scenario_id:
        prior = await latest(
            a.store,
            a.report.id,
            "scenario",
            a.catalog.id,
            Result,
            version=intent.scenario_id,
        )
        if (
            prior
            and prior.request.keys == req.keys
            and prior.request.report_id == req.report_id
            and prior.request.catalog_id == req.catalog_id
        ):
            refs += (prior.id,)
            lines.append(
                f"К предыдущему варианту выручка изменилась на {number(result.revenue - prior.revenue)} ₽."
            )
        else:
            lines.append("Предыдущий вариант несопоставим по составу или версии.")
    if plan:
        try:
            lines.extend(await production(a, req))
        except PeriodIssue as exc:
            lines.append(str(exc))
    await save_version(a.store, a.report.id, "scenario", a.catalog.id, result)
    if (state := selection.get()) is not None:
        state["scenario"] = result.id
    return lines, (*refs, result.id)
