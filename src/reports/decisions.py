"""Выполнить один шаг исследования для выбранной версии предприятия."""

import asyncio
import re
from datetime import datetime
from time import monotonic
from uuid import uuid4

from src.agent.strategy_search import investigate
from src.agent.yandex import YandexSettings
from src.analytics.decision_worker import Computation, compute
from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
from src.analytics.sensitivity import sensitivity, stress
from src.analytics.simulation import fingerprint
from src.chat.events import progress
from src.chat.messages import Chart
from src.chat.selection import selection
from src.chat.strategy import FACTORS, parameters, scoped
from src.chat.visuals import with_chart
from src.core.config import MOSCOW
from src.reports.assortment import latest, save_version
from src.reports.business_snapshot import BusinessData, prepare
from src.reports.product_pdf import number
from src.reports.study import Study, findings, read_study, summarize
from src.tools.calendar import PeriodIssue


def show(report, name, study, usage=None):
    from src.tools.analysis import evidence

    if (state := selection.get()) is not None:
        state.update(study_id=study.id, catalog=study.catalog_id, rows=[])
        if usage:
            state["study_usage"] = usage
    view = evidence(
        report,
        name,
        study.lines,
        (study.id, study.snapshot, study.catalog_id),
        limit=56,
    )
    for chart in study.charts:
        with_chart(view, lambda chart=chart: chart)
    return view


async def data_for(a, previous, season, notify):
    if previous:
        key = previous.catalog_id + ("/season" if previous.season else "/four")
        data = await latest(
            a.store,
            a.report.id,
            "business",
            key,
            BusinessData,
            version=previous.snapshot,
        )
        if (
            not data
            or data.snapshot.report_id != a.report.id
            or data.snapshot.catalog_id != previous.catalog_id
            or previous.digest != fingerprint(data.snapshot)
        ):
            raise PeriodIssue("Исходные данные исследования недоступны или изменились.")
        return data
    from src.tools.products import collect_catalog

    catalog = await latest(a.store, a.report.id, version=a.intent.catalog_id)
    if not catalog and not a.intent.catalog_id:
        catalog = await collect_catalog(a.store, a.report.id, progress=notify)
    if not catalog:
        raise PeriodIssue("Нет товарного каталога этой версии.")
    if "обнови исследование" in a.intent.prompt.casefold():
        return await prepare(
            a.app, a.store, a.report, catalog, season, notify, refresh=True
        )
    return await prepare(a.app, a.store, a.report, catalog, season, notify)


def choose_policy(text, previous):
    match = re.search(r"вариант\w* (?:№\s*)?(\d+)", text, re.I)
    if not match:
        return previous.result.policy if previous else DecisionPolicy()
    rank = int(match[1])
    search = previous.computation.search if previous else None
    if not search or not 1 <= rank <= len(search.selected):
        raise PeriodIssue("Укажите номер из последнего сравнения стратегий.")
    return search.selected[rank - 1].policy


def explain_sensitivity(snapshot, request, text, lines, charts):
    if "задерж" in text.casefold() or request.scenario == ScenarioDefinition():
        points = stress(
            snapshot, request.scenario, DecisionPolicy(), "delivery_delay", range(29)
        )
        first = points[-1]
        lines.append(
            f"Первая нехватка при задержке сырья на {first.change} дн. · неделя с {first.first:%d.%m.%Y}."
            if first.first
            else "При задержке сырья от 0 до 28 дней дефицит на этом горизонте не возник."
        )
        charts.append(
            Chart(
                title="Задержка сырья в днях и дефицит",
                kind="line",
                unit="шт.",
                series={"Дефицит": {str(x.change): str(x.shortage) for x in points}},
            )
        )
    impact = sensitivity(snapshot, request.scenario)
    if impact:
        lines.append(
            "При распределении по изменённому спросу отключаю по одному фактору. Вклады могут пересекаться."
        )
        for field, (shortage, margin) in impact.items():
            lines.append(
                f"{FACTORS[field]} · вклад в дефицит {number(shortage)} шт., в маржу {number(margin)} ₽."
            )
        charts.append(
            Chart(
                title="Вклад факторов в дефицит",
                unit="шт.",
                series={"Вклад": {FACTORS[k]: str(x[0]) for k, x in impact.items()}},
            )
        )


def proposal_source_allowed(snapshot):
    """Допуск подсказок в рабочем чате. Синтетические проверки изолированы."""
    return not snapshot.synthetic


async def decide(a, name):
    """Проверить условия, показать первое приближение, сохранить входы и полный итог."""
    task = a.intent
    notify = progress.get()
    old = (
        await read_study(a.store, a.report.id, task.catalog_id, task.study_id)
        if task.study_id
        else None
    )
    if name in {"explain_decision", "compare_strategies"}:
        if not old or (name == "compare_strategies" and not old.computation.search):
            raise PeriodIssue("Сначала запросите поиск стратегий по сводке.")
        return show(a.report, name, old)
    text = task.prompt.casefold()
    season = bool(
        task.season
        or "сезон" in text
        or (old and old.season and not re.search(r"4 недел|четыре недел", text))
    )
    if old and old.season != season:
        raise PeriodIssue(
            "Для другого горизонта начните новое исследование с указанием периода."
        )
    req = parameters(task, old.request if old else None)
    policy = choose_policy(text, old)
    from src.analytics.policies import reject_action

    if "без ускорения" in text or not req.scenario.delivery_delay:
        policy = policy.model_copy(update={"advance_days": 0})
    if issue := reject_action(policy, req):
        raise PeriodIssue(issue + ". Выберите исходное правило или уточните условия.")
    bundle = await data_for(a, old, season, notify)
    snapshot = bundle.snapshot
    req = scoped(task, req, bundle)
    if not any(req.scenario.matches(row) for row in snapshot.lines):
        raise PeriodIssue(
            "Для выбранного канала нет сопоставленных товаров. Уточните канал."
        )
    base = await asyncio.to_thread(
        simulate, snapshot, ScenarioDefinition(), DecisionPolicy()
    )
    result = await asyncio.to_thread(simulate, snapshot, req.scenario, policy)
    lines, charts = summarize(bundle, req, base, result, old)
    notify(
        f"Первый расчёт · продажи {number(result.total('fulfilled'))} шт., дефицит {number(result.total('shortage'))} шт."
    )
    feedback = None
    data = Computation()
    if name == "analyze_sensitivity":
        await asyncio.to_thread(explain_sensitivity, snapshot, req, text, lines, charts)
    if name in {"search_strategies", "simulate_uncertainty"}:
        deadline = monotonic() + req.seconds
        risk = name == "simulate_uncertainty"
        policies = (policy,)
        if (
            not risk
            and proposal_source_allowed(snapshot)
            and not re.search("без модели|без агента|локально", text)
            and YandexSettings().api_key.get_secret_value()
        ):
            feedback = await investigate(
                snapshot, req, deadline=min(deadline, monotonic() + 120), notify=notify
            )
            lines.append(
                f"Поиск с агентом · {len(feedback.attempts) - 1} новых правил. {feedback.stop}."
            )
            policies = (*policies, *(x.policy for x in feedback.attempts))
        data = await compute(
            snapshot,
            req,
            policies,
            bundle.histories() if risk else None,
            deadline,
            notify,
        )
        findings(data, req, result, lines, charts)
    lines.extend(result.assumptions)
    study = Study(
        id=str(uuid4()),
        report_id=a.report.id,
        catalog_id=snapshot.catalog_id,
        snapshot=bundle.id,
        digest=fingerprint(snapshot),
        request=req,
        parent=old.id if old else None,
        created=datetime.now(MOSCOW),
        season=season,
        base=base,
        result=result,
        feedback=feedback,
        computation=data,
        lines=tuple(lines),
        charts=tuple(charts),
    )
    await save_version(a.store, a.report.id, "study", snapshot.catalog_id, study)
    return show(a.report, name, study, feedback.usage if feedback else None)
