"""Приёмочный чат на рабочих данных. Снимки, ответы и ключи остаются локально."""

import json
import re
from datetime import date
from time import perf_counter
from unittest.mock import patch

from pydantic_ai.messages import ToolCallPart

from scripts.agent_baseline import ROOT, write_record
from src.agent.runtime import create_runtime
from src.chat.actions import archive
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.core.config import AppSettings
from src.integrations.onec.odata_products import CostSale
from src.reports.assortment import Catalog, latest, save_version
from src.reports.owners.hybrid import hybrid_archive, working_report_service
from src.reports.owners.models import OwnerReport
from src.reports.owners.periods import moscow_today
from src.reports.product_links import ProductLink, address
from src.validation.archive import PERIODS, checksum, request, save
from src.validation.cache import seed


def settings(folder):
    return AppSettings(
        owner_id="historical-validation",
        memory_db_path=folder / "memory.db",
        owner_reports_db_path=folder / "owners.db",
        production_plan_db_path=folder / "plans.db",
    )


async def prepare(folder, source):
    """Проверить совместимость и перенести только десять выбранных версий в пустой профиль."""
    source.verified("protocol")
    evidence = ROOT / "data/validation/evidence.sqlite3"
    if not evidence.exists() or moscow_today() != date(2026, 12, 24):
        raise ValueError("Для этой серии нужен индекс HV и контрольная дата 24.12.2026")
    app = settings(folder)
    store = archive(app)
    service = working_report_service(app, store)
    profile, *_, ids = service._local_profiles()
    if not profile or not ids[-1] or service.marketplace.rask_mode != "live":
        raise ValueError("Нет профиля рабочих источников")
    sellers = await service._inputs(offline=False)
    mapping = {}
    original = hybrid_archive(ROOT / "data/accepted-v2.sqlite3", AppSettings().owner_id)
    for name in PERIODS:
        snap = source.read(name)
        r = OwnerReport.model_validate(snap["report"])
        cat = Catalog.model_validate(snap["catalog"])
        if (
            r.context != service._context(request(name), *ids, sellers)
            or cat.report_id != r.id
            or r.revision != 1
        ):
            raise ValueError("Профиль или версия расходятся с проверенным срезом")
        claim = await store.claim(r.context, parent=None)
        if not claim.acquired:
            raise ValueError("Нужен новый профиль")
        ident = claim.run.id
        report = r.model_copy(update={"id": ident})
        catalog = cat.model_copy(update={"report_id": ident})
        await store.finish(
            claim.run,
            report,
            products=tuple(CostSale.model_validate(x) for x in snap["sales"]),
        )
        await save_version(store, ident, "catalog", "", catalog)
        found = await service.find(request(name))
        if (
            not found
            or found.id != ident
            or (await store.get(ident)).sections != r.sections
        ):
            raise ValueError("Архив не воспроизвёл проверенный срез")
        mapping[name] = {"report": ident, "original": r.id, "catalog": cat.id}
        if name == "w51":
            roots = source.read("plans")[-1]
            products = {
                roots["inputs"]["items"][k]["id"]
                for k in roots["body"]["forecast_skus"]
            }
            for row in cat.rows:
                if row.channel != "retail" or row.key not in products:
                    continue
                key = address(r, row)
                link = await latest(original, "bindings", "link", key, ProductLink)
                if link and str(link.item) == row.key:
                    await save_version(store, "bindings", "link", key, link)
                    mapping["retail"] = row.uid
            wb = sorted(
                (
                    x
                    for x in cat.rows
                    if x.channel == "wb"
                    and x.cost
                    and x.units
                    and x.units > 0
                    and x.daily
                    and re.fullmatch(r"[\w.-]{2,28}", x.article)
                    and x.group
                    and re.fullmatch(r"[\w .,()-]{1,64}", x.group)
                ),
                key=lambda x: (-x.revenue, x.uid),
            )
            mapping["wb"] = wb[0].uid
            if "retail" not in mapping:
                raise ValueError("Не найдено сохранённое сопоставление для выпуска")
        print("snapshot", name, flush=True)
    seed(service, profile)
    save(
        folder / "versions.json",
        {
            "inputs": source.meta["sealed"],
            "versions": mapping,
            "forecast": source.verified("forecast")[1],
            "index": checksum(evidence.read_bytes()),
        },
    )
    return mapping


async def turn(chat, question, card=None):
    """Выполнить один штатный ход, получить инструменты и параметры без повторов."""
    before = len(chat.dialog.history)
    start = perf_counter()
    progress = []
    answer = await chat.ask(question, notify=progress.append, card=card)
    history = chat.dialog.history[before:]
    calls = [x for m in history for x in m.parts if isinstance(x, ToolCallPart)]
    return (
        answer,
        calls,
        {
            "seconds": round(perf_counter() - start, 2),
            "dialog": chat.dialog.id,
            "message": answer.id,
            "tools": [p.tool_name for p in calls],
            "arguments": [
                {
                    k: v
                    for k, v in x.args_as_dict().items()
                    if k
                    in {
                        "action",
                        "level",
                        "horizon",
                        "sort_by",
                        "limit",
                        "baseline",
                        "detail",
                        "calendar_kind",
                        "week_start",
                        "month_start",
                        "period",
                        "refresh",
                        "channel",
                        "section",
                    }
                }
                for x in calls
            ],
            "skills": (getattr(answer, "procedure", None) or {}).get("versions", []),
            "status": (getattr(answer, "grounding", None) or {}).get("status"),
            "corrections": getattr(answer, "corrections", 0),
            "progress": len(progress),
            "timings_ms": getattr(answer, "timings_ms", {}),
            "evidence": sum(bool(i.get("refs")) for i in answer.evidence),
            "plots": len(answer.plots),
            "pdf": bool(answer.document_name),
            "failed": answer.failed,
            "usage": answer.model_usage,
        },
    )


def pdf_valid(folder, answer, report, kind="Сводка"):
    span = report.context.periods.current
    name = f"{kind}_{span.start}_{span.end}_v{report.revision}.pdf"
    if answer.document_name != name:
        return False
    for target in (folder / "data/reports").glob("*/" + name):
        raw = target.read_bytes()
        if raw.startswith(b"%PDF-") and b"%%EOF" in raw[-100:]:
            return True
    return False


async def cold(folder, meter):
    """Начать без архивов, открыть результат из диалога и проверить запрос обновления."""
    from src.reports.owners.periods import report_request
    from src.tools.calendar import resolved
    from src.validation.analytics import arith
    from src.validation.direct import values

    expected = resolved(report_request("week", period="last_closed"))
    app = settings(folder)
    store = archive(app)
    runtime = create_runtime(app)
    chat = Chat(runtime, new_dialog())
    version = None
    with patch("src.chat.documents.PROJECT_ROOT", folder):
        for i, prompt in enumerate(
            (
                "Собери сводку за прошлую неделю в PDF",
                "Открой эту сводку без обновления",
                "Обнови этот отчёт из источников и приложи PDF",
            ),
            1,
        ):
            if i > 1:
                chat.dialog = await open_dialog(runtime.memory, chat.dialog.id)
            answer, _, row = await turn(chat, prompt)
            report = (
                await store.get(answer.owner_report_id)
                if answer.owner_report_id
                else None
            )
            checks = {
                "chat": not answer.failed,
                "tool": bool(
                    set(row["tools"])
                    & (
                        {"get_owner_report", "create_owner_report"}
                        if i == 2
                        else {"create_owner_report"}
                    )
                ),
            }
            if report:
                channels = report.sections[1].payload.rows
                amounts = [values(x).get("revenue") for x in channels]
                checks.update(
                    period=bool(expected.matches(report.context.periods.current)),
                    pdf=pdf_valid(folder, answer, report),
                    sections=len(report.sections) == 7,
                    revenue=len(amounts) == 7
                    and None not in amounts
                    and sum(amounts)
                    == values(report.sections[0].payload).get("revenue"),
                    arithmetic=not any(r["status"] == "diff" for r in arith(report)),
                    revision=report.revision == (2 if i == 3 else 1)
                    and (
                        i == 1
                        or (
                            report.parent_id == version
                            if i == 3
                            else report.id == version
                        )
                    ),
                    archive=len(await store.recent_ready(all_versions=True))
                    == (2 if i == 3 else 1),
                )
                if i == 1:
                    version = report.id
            else:
                checks["report"] = False
            write_record(
                folder / "cases.jsonl",
                row
                | {
                    "case": f"L{i}",
                    "valid": all(checks.values()),
                    "checks": checks,
                    "issues": [k for k, v in checks.items() if not v],
                    "meter": meter.usage(),
                },
            )


async def field(folder, meter, source, prior=None, *, holdout=False):
    """Фиксировать календарь HV. Текущая закрытая неделя проверяется отдельно через cold."""
    from src.reports.owners.periods import turn_day

    token = turn_day.set(date(2026, 12, 24))
    try:
        await _historical(folder, meter, source, prior, holdout)
    finally:
        turn_day.reset(token)


async def _historical(folder, meter, source, prior, holdout):
    """Проверить все сценарии без подмены выбора инструмента или результатов API."""
    from uuid import uuid4

    from scripts.agent_field_cases import cases
    from scripts.agent_field_score import grade
    from src.chat.summaries import summary_cards

    dialogs = {}
    if prior:
        from scripts.agent_questions import copy_profile, questions, supplement

        inputs, dialogs = copy_profile(prior, folder)
        save(folder / "versions.json", inputs)
    else:
        if not (folder / "versions.json").exists():
            await prepare(folder, source)
        inputs = json.loads((folder / "versions.json").read_bytes())
    if (
        source.meta["sealed"] != inputs["inputs"]
        or inputs["forecast"] != source.verified("forecast")[1]
        or inputs["index"]
        != checksum((ROOT / "data/validation/evidence.sqlite3").read_bytes())
    ):
        raise ValueError("Исходный срез или индекс HV изменились")
    mapping = inputs["versions"]
    app = settings(folder)
    runtime = create_runtime(app)
    store = archive(app)
    catalog = await latest(store, mapping["w51"]["report"])
    objects = {x.uid: x for x in catalog.rows}
    if not re.fullmatch(r"[\w.-]{2,40}", objects[mapping["retail"]].article):
        raise ValueError("Неподходящий артикул")
    item = objects[mapping["wb"]]
    tasks = list(questions() if prior else cases(item, objects[mapping["retail"]]))
    if holdout:
        from scripts.agent_unseen import unseen

        tasks = list(unseen())
    snapshot = folder / "cases.jsonl"
    if snapshot.exists():
        raise ValueError("Для первого запуска нужна новая серия")
    with patch("src.chat.documents.PROJECT_ROOT", folder):
        for case in tasks:
            # Ответы в дочерних ветках читаются из хранилища. Контекст не конструируется по эталону.
            if case.parent:
                base = await open_dialog(runtime.memory, dialogs[case.parent])
                dialog = base.model_copy(deep=True, update={"id": str(uuid4())})
            else:
                dialog = new_dialog()
            chat = Chat(runtime, dialog)
            card = next(
                (x for x in summary_cards() if "card-" + x.kind == case.key), None
            )
            answer, _, row = await turn(chat, case.question, card)
            dialogs[case.key] = dialog.id
            report = await store.get(mapping[case.period]["report"])
            selected = (
                await latest(store, report.id, version=mapping[case.period]["catalog"])
                if case.forecast and report.id != catalog.report_id
                else catalog
            )
            checks = await grade(
                case, answer, row, store, report, selected, inputs["forecast"], folder
            )
            if holdout:
                from scripts.agent_unseen import validate

                await validate(
                    case, answer, checks, store, report, base.messages[-1], row
                )
            elif prior:
                await supplement(
                    checks, case, answer, row, store, report, base.messages[-1], item
                )
            write_record(
                snapshot,
                row
                | {
                    "case": case.key,
                    "parent": case.parent,
                    "period": case.period,
                    "valid": all(checks.values()),
                    "checks": checks,
                    "issues": [k for k, v in checks.items() if not v],
                    "meter": meter.usage(),
                },
            )
