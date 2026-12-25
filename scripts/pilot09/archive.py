"""Контроль обезличенных итогов. Отчёты и исходные строки остаются локально."""

import argparse
import asyncio
import json
import os
import re
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

import httpx
import httpx2

from scripts.pilot09.cases import ARCHIVE
from scripts.pilot09.meter import session
from scripts.replay_portfolio_risk import cohort, read_inputs
from src.agent.runtime import create_runtime
from src.agent.strategy_search import investigate
from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
from src.analytics.optimization import optimize
from src.analytics.policies import OptimizationRequest
from src.analytics.risk import rolling_errors, summarize_risk
from src.analytics.simulation import Trial, fingerprint
from src.chat.actions import archive, discuss
from src.chat.turn import Chat
from src.reports.assortment import Catalog, latest, save_version
from src.reports.business_snapshot import BusinessData
from src.reports.formatting import exact_label
from src.reports.owners.comparison import _points
from src.reports.owners.grounding import _literal
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.models import OwnerReport
from src.reports.product_pdf import number
from src.validation.archive import Run


async def inspect_archive(run, db, record):
    """Проверить реальные версии в изолированном профиле, запретить обращения к источникам и модели."""
    with TemporaryDirectory() as temp, ExitStack() as stack:
        owner = OwnerReport.model_validate(run.read("w51")["report"]).context.owner_id
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "AGENT_OWNER_ID": owner,
                    "ONEC_ODATA_ENABLED": "false",
                    "AGENT_MEMORY_DB_PATH": str(Path(temp) / "history.db"),
                    "AGENT_OWNER_REPORTS_DB_PATH": str(Path(temp) / "reports.db"),
                    "AGENT_PRODUCTION_PLAN_DB_PATH": str(Path(temp) / "plans.db"),
                    "RASK_MODE": "disabled",
                    "YANDEX_AISTUDIO_API_KEY": "",
                },
            )
        )
        for client in (httpx.AsyncClient, httpx2.AsyncClient):
            stack.enter_context(
                patch.object(
                    client,
                    "send",
                    side_effect=AssertionError("Выход за границы архива"),
                )
            )
        runtime = create_runtime()
        store = archive(runtime.settings)
        versions = {}
        for key in ("w50", "w51", "nov", "h1", "y25"):
            x = run.read(key)
            report = OwnerReport.model_validate(x["report"])
            cat = Catalog.model_validate(x["catalog"])
            if cat.report_id != report.id or report.context.owner_id != owner:
                raise ValueError("Разные версии владельца или отчёта")
            ref = (await store.claim(report.context, parent=None)).run
            local = report.model_copy(
                update={"id": ref.id, "revision": ref.revision, "parent_id": None}
            )
            await store.finish(ref, local)
            await save_version(
                store,
                ref.id,
                "catalog",
                "",
                cat.model_copy(update={"report_id": ref.id}),
            )
            versions[key] = (ref, report, cat)

        async def answer(key, prompt, tool):
            ref = versions[key][0]
            chat = Chat(runtime, await discuss(runtime, ref))
            a = await chat.ask(prompt)
            proven = bool(
                not a.failed
                and a.owner_report_id == ref.id
                and any(
                    e.get("refs") and e["tool"] == tool and e.get("report") == ref.id
                    for e in a.evidence
                )
            )
            return proven, a.content

        for key, label in zip(("w51", "nov", "h1", "y25"), ARCHIVE[:4], strict=True):
            _, r, c = versions[key]
            amount = _points(r, "current")["wb"][1].value
            good, text = await answer(key, "Выручка WB", "measure_performance")
            record(
                label,
                good and _literal(exact_label(amount) + " ₽") in text,
                "chat",
                incomplete=len(c.incomplete),
            )
        _, r, c = versions["w51"]
        good, text = await answer(
            "w51",
            "Какие товары канала WB сильнее всего потянули выручку вниз?",
            "product_contributions",
        )
        now, old = (
            [x for x in versions[key][2].rows if x.channel == "wb"]
            for key in ("w51", "w50")
        )
        prior = {x.uid: x.revenue for x in old}
        current = {x.uid: x.revenue for x in now}
        drop = min(
            current.get(k, 0) - prior.get(k, 0) for k in current.keys() | prior.keys()
        )
        record("contribution", good and _literal(number(drop) + " ₽") in text, "chat")
        good, text = await answer(
            "w51",
            "Почему изменилась валовая маржа WB? Разложи по факторам.",
            "decompose_change",
        )
        skip = {x.uid for x in [*old, *now] if x.cost is None}
        delta = sum(x.margin for x in now if x.uid not in skip) - sum(
            x.margin for x in old if x.uid not in skip
        )
        record(
            "margin",
            good and _literal(number(delta) + " ₽") in text and "структур" in text,
            "chat",
        )
        product = next(
            x
            for x in now
            if x.stock
            and x.stock > 0
            and re.fullmatch(r"[a-zA-Z]+[0-9]+", x.article)
            and sum(r.article.casefold() == x.article.casefold() for r in now) == 1
        )
        good, text = await answer(
            "w51", f"Покрытие запаса артикула {product.article} на WB", "check_stock"
        )
        record(
            "stock",
            good
            and _literal(number(product.stock) + " шт.") in text
            and product.article in text,
            "chat",
        )
        raw = await latest(
            hybrid_archive(db, owner), r.id, "business", c.id + "/four", BusinessData
        )
        s, histories = await read_inputs(run, db, raw.id)
        if s.id != raw.id or len({line.sku for line in s.lines}) != 770:
            raise ValueError("Изменился контрольный состав")
        complete = all(
            p.horizon == 4
            and p.predictions
            and p.history
            and max(p.history) < p.cutoff
            and len(p.predictions) == 4
            for p in raw.projections
        )
        base = simulate(s, ScenarioDefinition(), DecisionPolicy())
        record(
            "forecast",
            bool(
                complete
                and len(s.lines) == len(raw.projections)
                and sum(raw.volume().values()) == base.total("demand")
            ),
            "portfolio",
            skus=len({line.sku for line in s.lines}),
            lines=len(s.lines),
            excluded=sum(raw.excluded.values()),
        )
        return s, histories


def verify_policy(snapshot, histories, record):
    """Проверить сценарии и отличить ограничение охвата от успешной имитации."""
    for goal, change in [
        ("growth", ScenarioDefinition(demand_pct=20)),
        ("capacity", ScenarioDefinition(capacity_pct=-20)),
    ]:
        outcome = simulate(snapshot, change, DecisionPolicy())
        balanced = all(
            w.fulfilled + w.shortage == w.demand
            and w.end_stock >= 0
            and sum(v[0] for v in w.channels.values()) == w.fulfilled
            for w in outcome.weeks
        )
        if goal == "capacity":
            balanced = (
                balanced
                and bool(snapshot.capacity)
                and all(
                    w.used_hours.get(site.site, 0) * 5 <= site.hours[i] * 4
                    for i, w in enumerate(outcome.weeks)
                    for site in snapshot.capacity
                )
            )
        record(goal, balanced, "portfolio", sites=len(snapshot.capacity))
    full = rolling_errors(snapshot, histories)
    part = cohort(snapshot, histories, "history")
    errors = rolling_errors(part, histories)
    trial = Trial(
        digest=fingerprint(part),
        scenario=ScenarioDefinition(),
        policy=DecisionPolicy(),
        residuals=errors,
        seed=17,
        count=100,
    )
    check = summarize_risk(part, trial, deadline=monotonic() + 600)
    record(
        "risk",
        not check.limited and check.completed == 100 and len(full) < 16,
        "diagnostic",
        full_weeks=len(full),
        rows=len(part.lines),
        weeks=len(errors),
        trials=check.completed,
    )


async def run(name, paid=False):
    """Активировать единственный разрешённый формат агрегатной подсказки после локальной проверки."""
    source = Run.open("final24")
    database = Path("data/decision-pilot/bulk.db")
    if not database.is_file() or not source.meta.get("sealed"):
        raise ValueError("Нет зафиксированного архива")
    with session(name, paid, aggregate_only=True) as (folder, meter):
        done = set()

        def record(key, passed, path, **counts):
            bill = meter()
            assert key not in done and key in ARCHIVE
            done.add(key)
            row = {
                "case": key,
                "passed": bool(passed),
                "path": path,
                "counts": counts,
                "meter": bill,
            }
            with (folder / "controls.jsonl").open("a", encoding="utf-8") as file:
                print(json.dumps(row), file=file)
            print(key, bool(passed), counts, bill["http"], flush=True)

        s, histories = await inspect_archive(source, database, record)
        verify_policy(s, histories, record)
        q = OptimizationRequest(
            scenario=ScenarioDefinition(demand_pct=20, delivery_delay=7),
            goal="shortage",
            limit=48,
        )
        feedback = await investigate(s, q) if paid else None
        extra = [a.policy for a in feedback.attempts[1:]] if feedback else []
        local = optimize(s, q)
        search = optimize(s, q, proposals=extra) if extra else local
        record(
            "strategy",
            bool(search.selected and not search.timed_out and (not paid or extra)),
            "portfolio",
            tested=len(search.attempts),
            proposals=len(extra),
            better=bool(
                search.selected
                and local.selected
                and search.selected[0].shortage < local.selected[0].shortage
            ),
        )
        if done != set(ARCHIVE):
            raise ValueError("Неполная проверка")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--paid", action="store_true")
    try:
        asyncio.run(run(**vars(parser.parse_args())))
    except Exception as error:
        import traceback

        print(
            type(error).__name__,
            [
                (Path(frame.filename).name, frame.lineno)
                for frame in traceback.extract_tb(error.__traceback__)[-5:]
            ],
        )
        raise SystemExit(1) from None
