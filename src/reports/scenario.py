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


async def explain_saved(a):
    """Проверить итог ранее рассчитанного варианта по точной версии без новой записи."""
    i = a.intent
    saved = await latest(
        a.store, a.report.id, "scenario", i.catalog_id, Result, version=i.scenario_id
    )
    cat = await latest(a.store, a.report.id, version=i.catalog_id)
    if (
        not saved
        or not cat
        or cat.report_id != a.report.id
        or saved.request.report_id != a.report.id
        or saved.request.catalog_id != cat.id
    ):
        raise PeriodIssue(
            "Вариант относится к другому отчёту. Уточните исходный сценарий."
        )
    selected = {r.uid: r for r in cat.rows}
    if not set(saved.request.keys) <= selected.keys():
        raise PeriodIssue("Вариант нельзя проверить по этой версии каталога.")
    rows = [selected[k] for k in saved.request.keys]
    before, result = simulate(saved.request, rows, saved.id)
    if (state := selection.get()) is not None:
        state.update(catalog=cat.id, scenario=saved.id)
    if result != saved:
        raise PeriodIssue("Расчёт расходится с сохранённой версией. Нужна сверка.")
    lines = [
        "Условный расчёт по сохранённому варианту. Результат не гарантирован, изменение спроса отдельно не оценивалось."
    ]
    if result.gross is None:
        lines.append("Маржа и прибыль неизвестны из-за неполной себестоимости.")
    else:
        lines.append(
            f"Валовая маржа — {number(before['gross'])} → {number(result.gross)} ₽. Изменение {number(result.gross - before['gross'])} ₽."
        )
        if result.expenses is not None:
            old = before["gross"] - before["expenses"]
            new = result.gross - result.expenses
            lines.append(
                f"После учтённых расходов площадки — {number(old)} → {number(new)} ₽. Изменение {number(new - old)} ₽. Полная прибыль компании требует остальных статей расходов."
            )
        else:
            lines.append("Прибыль после расходов площадки не определена.")
    return lines, (cat.id, saved.id)


async def scenario(a):
    intent = a.intent
    if intent.revisit_scenario:
        return await explain_saved(a)
    if (
        intent.scenario_id
        and intent.catalog_id
        and not intent.article
        and not intent.channels
        and re.search(
            "сохранив|оставь|поменяй только|измени только|добавь к сценарию",
            intent.prompt,
            re.I,
        )
    ):
        return await revise_saved(a)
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
    labels = {
        "price": "цена",
        "units": "количество",
        "cost": "себестоимость",
        "expenses": "расходы",
    }
    percentages = [
        f"{labels[x.field]} {x.value:+f}%" for x in req.changes if x.mode == "percent"
    ]
    if percentages:
        lines.append("Изменения в расчёте · " + ", ".join(percentages) + ".")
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


async def revise_saved(a):
    """Изменить только названные условия. Исходная версия остаётся в архиве."""
    await explain_saved(a)
    i = a.intent
    saved = await latest(
        a.store, a.report.id, "scenario", i.catalog_id, Result, version=i.scenario_id
    )
    cat = await latest(a.store, a.report.id, version=i.catalog_id)
    index = {r.uid: r for r in cat.rows}
    rows = [index[k] for k in saved.request.keys]
    edits = parse(i.prompt, a.report, cat, rows)
    if edits.goal != "what_if":
        raise PeriodIssue("Уточните условие варианта.")
    fields = {c.field: c for c in saved.request.changes}
    fields.update({c.field: c for c in edits.changes})
    req = edits.model_copy(update={"changes": tuple(fields.values())})
    if req == saved.request:
        return await explain_saved(a)
    _, result = simulate(req, rows, str(uuid4()))
    await save_version(a.store, a.report.id, "scenario", cat.id, result)
    if (state := selection.get()) is not None:
        state.update(catalog=cat.id, scenario=result.id)
    lines = [
        f"Изменено условий — {len(edits.changes)}. Всего условий — {len(fields)}. Исходный отчёт сохранён.",
        f"Выручка {number(result.revenue)} ₽, к прошлому варианту {number(result.revenue - saved.revenue)} ₽.",
    ]
    if result.gross is not None and saved.gross is not None:
        lines.append(
            f"Валовая маржа {number(result.gross)} ₽, изменение {number(result.gross - saved.gross)} ₽."
        )
    return lines, (cat.id, saved.id, result.id)
