"""Офлайн-проверка диалогов при отказе модели. Не измеряет качество Qwen4."""

import asyncio
from collections import Counter
from contextlib import ExitStack
from time import perf_counter
from unittest.mock import patch

from scripts.desktop_cases import synthetic
from scripts.pilot_cases import cases
from src.agent.runtime import create_runtime
from src.agent.yandex import YandexConfigurationError
from src.chat.actions import archive
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.reports.assortment import Catalog, Product, save_version
from src.reports.business_snapshot import BusinessData
from src.reports.owners.grounding import _literal, owner_parts
from src.reports.owners.summary import OwnerReportView
from tests.test_portfolio_stress import portfolio

CHANNELS = {
    "WB": "wb",
    "Ozon": "ozon",
    "розница": "retail",
    "интернет-магазин": "online",
    "Яндекс Маркет": "yandex",
}
STEPS = {
    "report": {
        "create_owner_report",
        "measure_performance",
        "check_coverage",
        "get_owner_report",
    },
    "diagnosis": {"decompose_change", "check_stock", "product_contributions"},
    "forecast": {"analyze_products", "review_forecast", "evaluate_forecast"},
    "production": {"plan_products", "simulate_business", "assess_capacity"},
    "scenario": {"simulate_business", "simulate_scenario", "analyze_sensitivity"},
    "strategy": {"search_strategies", "compare_strategies"},
}


async def seed(runtime, case):
    """Подготовить строки для выбранной карточки. Предыдущие ответы в диалог не переносить."""
    store = archive(runtime.settings)
    from datetime import UTC, date, datetime

    from src.reports.owners.constants import ChannelId

    channel = CHANNELS[case.channel]
    answer = await Chat(runtime, new_dialog()).ask("Выручка WB за прошлую неделю")
    assert answer.owner_report_id
    report = answer.owner_report_id
    s = portfolio(2)
    rows = tuple(
        row.model_copy(
            update={
                "channel": ChannelId(channel if row.channel == "wb" else "wholesale")
            }
        )
        for row in s.lines
    )
    timing = s.inputs.model_copy(
        update={
            "stock_at": date(2026, 12, 21),
            "observed_at": datetime(2026, 12, 21, tzinfo=UTC),
        }
    )
    s = s.model_copy(update={"report_id": report, "lines": rows, "inputs": timing})
    items = tuple(
        Product(
            label=r.sku,
            article=case.sku if i < 2 else "OTHER",
            key=r.sku,
            group="А",
            channel=r.channel,
            units=r.units[0],
            stock=0,
            revenue=r.units[0] * r.price,
            cost=r.units[0] * r.cost,
        )
        for i, r in enumerate(rows)
    )
    cat = Catalog(
        id=s.catalog_id, report_id=report, captured=s.inputs.observed_at, rows=items
    )
    await save_version(store, report, "catalog", "", cat)
    data = BusinessData(
        id=s.id,
        snapshot=s,
        projections=(),
        articles=tuple(x.article for x in items),
        excluded={},
    )
    await save_version(store, report, "business", cat.id + "/four", data)


def check(answer, messages, case):
    """Сверить исполненные шаги, область и текст опубликованных фактов с ответом инструмента."""
    if answer.failed:
        return "error"
    parts = owner_parts(messages)
    if not parts or not answer.owner_report_id:
        return "clarification"
    actual = {p.tool_name for p in parts}
    if case.group in STEPS and not STEPS[case.group].intersection(actual):
        return "other"
    matched = 0
    for part in parts:
        view = OwnerReportView.model_validate(part.content)
        if not view.run or not view.facts or view.clarification_required:
            return "clarification"
        if view.run.id != answer.owner_report_id:
            return "wrong_version"
        expected = {
            "month": "month",
            "half": "half_year",
            "week": "week",
            "year": "year",
        }
        if case.group == "report" and view.run.period.kind != expected[case.expected]:
            return "wrong_period"
        for f in view.facts:
            if _literal(f.text) in answer.content:
                if not f.source_refs:
                    return "unreferenced"
                matched += 1
    return "trace" if matched else "other"


async def compare_policies():
    """Один потолок числа различных правил. Имитация предложений, без оценки качества модели."""
    from src.agent.strategy_search import Proposal, investigate
    from src.analytics.linked import DecisionPolicy, ScenarioDefinition
    from src.analytics.optimization import evaluate, optimize
    from src.analytics.policies import OptimizationRequest
    from src.analytics.simulation import Trial, fingerprint, trajectories

    snapshot = portfolio(8)
    rows = Counter()
    for change in (-30, 10, 35):
        request = OptimizationRequest(
            scenario=ScenarioDefinition(channel="wb", demand_pct=change),
            goal="shortage",
            limit=16,
        )
        proposal = Proposal(allocation="adapt", output_pct=5, reserve_weeks=1)

        async def suggest(payload, base=proposal):
            attempt = len(payload["attempts"])
            # Фиксированный заменитель транспорта. Реакция зависит только от итогов.
            last = payload["attempts"][-1]
            pct = (
                min(50, base.output_pct + attempt * 5)
                if last["shortage"]
                else -5 * attempt
            )
            return base.model_copy(update={"output_pct": pct}).model_dump_json(), {}

        feedback = await investigate(snapshot, request, ask=suggest)
        rules = [v.policy for v in feedback.attempts[1:]]
        series = {
            "current": (evaluate(snapshot, request, DecisionPolicy()),),
            "fixed": (evaluate(snapshot, request, DecisionPolicy(allocation="adapt")),),
        }
        for name, offers in (
            ("local", ()),
            ("one", (DecisionPolicy(**proposal.model_dump()),)),
            ("feedback", rules),
        ):
            found = optimize(snapshot, request, proposals=offers)
            assert len(found.attempts) <= 16 and set(offers) <= {
                a.policy for a in found.attempts
            }
            series[name] = found.selected
            rows[name + "-rules"] += len(found.attempts)
        for name, trials in series.items():
            assert len(trials) == 1 and not trials[0].reason
            policy = trials[0].policy
            trial = Trial(
                digest=fingerprint(snapshot),
                seed=44,
                policy=policy,
                scenario=request.scenario,
                count=100,
                residuals=tuple(
                    tuple((i + j) % 3 - 1 for i in range(len(snapshot.lines)))
                    for j in range(20)
                ),
            )
            for result in trajectories(snapshot, trial):
                rows[name + "-shortage"] += int(result.total("shortage"))
    print("synthetic-policy-check", dict(rows), flush=True)


async def run():
    await compare_policies()
    batch = list(cases())
    assert len({c.id for c in batch}) == 150
    for closed in (False, True):
        start = perf_counter()
        count = Counter()
        by_group = Counter()
        for profile in range(5):
            jobs = [
                c for c in batch if c.id.endswith(f"-{profile}") and c.closed == closed
            ]
            if not jobs:
                continue
            with synthetic(fixed=True), ExitStack() as stack:
                for name in (
                    "src.llm.yandex_provider",
                    "src.chat.decision.propose",
                    "src.agent.strategy_search.yandex_provider",
                ):
                    stack.enter_context(
                        patch(name, side_effect=YandexConfigurationError("offline"))
                    )
                stack.enter_context(
                    patch(
                        "httpx.AsyncClient.send", side_effect=AssertionError("network")
                    )
                )
                stack.enter_context(patch("src.chat.turn.prepare_document"))
                runtime = create_runtime()
                await seed(runtime, jobs[0])
                # Восстановление только подготовленного снимка. Никаких запросов к источникам.
                from src.reports.assortment import latest

                async def saved(app, store, report, cat, season, notify):
                    record = await latest(
                        store, report.id, "business", cat.id + "/four", BusinessData
                    )
                    if season or not record:
                        raise ValueError("Нет среза")
                    return record

                stack.enter_context(patch("src.reports.decisions.prepare", saved))
                for case in jobs:
                    chat = Chat(runtime, new_dialog())
                    if case.group not in {"report", "dialogue"}:
                        await chat.ask("Выручка WB за прошлую неделю")
                    steps = []
                    for question in case.turns:
                        first = len(chat.dialog.history)
                        answer = await chat.ask(question)
                        status = check(answer, chat.dialog.history[first:], case)
                        if status == "error" and "AI Studio" in answer.content:
                            status = "model_required"
                        steps.append(status)
                        count["turns"] += 1
                    overall = next((x for x in steps if x != "trace"), "trace")
                    count[overall] += 1
                    if overall == "trace":
                        by_group[case.group] += 1
        print(
            "heldout" if closed else "development",
            dict(count),
            dict(by_group),
            round(perf_counter() - start, 2),
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(run())
