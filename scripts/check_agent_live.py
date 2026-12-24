"""Явный стенд рабочей недели. Только агрегаты и счётчики проверок в выводе."""

import argparse
import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from src.agent.budget import evaluation
from src.agent.runtime import create_runtime
from src.analytics.business import concentration
from src.analytics.sales_projection import WEEK, select_forecast
from src.analytics.scenarios import parse, simulate
from src.chat.actions import archive
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.core.config import AppSettings
from src.reports.assortment import collect_catalog, latest
from src.reports.owners.calculations import rounded
from src.reports.owners.hybrid import working_report_service
from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.periods import moscow_today
from src.reports.product_forecast import create_projection
from src.reports.product_pdf import number

ROOT = Path(__file__).resolve().parents[1]


async def inspect_products(store, r):
    c = await latest(store, r.id) or await collect_catalog(store, r.id)
    print("catalog checked", len(c.rows), len(c.incomplete), flush=True)
    checked = 0
    for channel in ("wb", "ozon", "yandex"):
        rows = [row for row in c.rows if row.channel == channel]
        if channel in c.incomplete or not rows:
            print(channel, "no complete catalog")
            continue
        top, lines = concentration(rows)
        row = next(
            (x for x in top if x.units and x.units > 0 and x.cost is not None), None
        )
        if row:
            before, after = simulate(
                parse("цена +5%, объём -3%", r, c, [row]), [row], "isolated"
            )
            assert after.revenue == rounded(row.revenue * Decimal("1.0185"), 2)
            assert after.gross == rounded(
                (row.revenue * Decimal("1.05") - row.cost) * Decimal(".97"), 2
            )
        f = await create_projection(store, r, c, rows[0], "channel", 4)
        start = f.cutoff - 4 * WEEK
        _, back, _ = select_forecast(f.history, start, 4)
        _, masked, _ = select_forecast(
            {d: x for d, x in f.history.items() if d < start}, start, 4
        )
        assert back == masked
        checked += 1
        print(
            channel,
            "scenario",
            bool(row),
            "history",
            len(f.history),
            "forecast",
            len(f.predictions),
            "models",
            len(f.scores),
            "withheld",
            len(back.keys() & f.history.keys()),
            flush=True,
        )
    assert checked > 0


async def check(*, products=False):
    sandbox = ROOT / "data" / "ag-real"
    sandbox.mkdir(exist_ok=True, parents=True)
    app = AppSettings(
        memory_db_path=sandbox / "memory.db",
        owner_reports_db_path=sandbox / "owners.db",
        production_plan_db_path=sandbox / "plans.db",
        owner_id="ag-eval",
    )
    store = archive(app)
    service = working_report_service(app, store)
    request = OwnerReportRequest(week_start=date(2026, 12, 14))
    run = await service.resolve_owner_report(request)
    report = await store.get(run.id)
    assert report and len(report.sections) == 7
    summary = report.sections[0].payload
    values = {
        x.channel: next(
            s.current.value for s in x.series if s.current.definition_id == "revenue"
        )
        for x in report.sections[1].payload.rows
        if x.channel in summary.total_channels
    }
    assert len(values) == 7 and sum(values.values()) == next(
        s.current.value for s in summary.series if s.current.definition_id == "revenue"
    )
    for role in ("previous", "year_ago"):
        old = sum(
            getattr(s, role).value
            for x in report.sections[1].payload.rows
            if x.channel in getattr(summary, role + "_channels")
            for s in x.series
            if s.current.definition_id == "revenue"
        )
        assert old == next(
            getattr(s, role).value
            for s in getattr(summary, "comparable_" + role)
            if s.current.definition_id == "revenue"
        )
    print("verified totals", len(values), len(report.sources), flush=True)
    if products:
        await inspect_products(store, report)
    chat = Chat(create_runtime(app), new_dialog())
    prompt = (
        "Собери сводку за прошлую неделю"
        if moscow_today() == date(2026, 12, 24)
        else "Собери сводку за 14.12.2026–20.12.2026"
    )
    with patch("src.chat.documents.PROJECT_ROOT", sandbox):
        for index, q in enumerate(
            [
                prompt,
                "Сравни выручку с прошлым периодом",
                "Почему данные частичные?",
                "Разложи изменение выручки по каналам на цену и объём",
                "Открой эту сводку без обновления",
            ]
        ):
            chat.dialog = (
                await open_dialog(chat.runtime.memory, chat.dialog.id)
                if index
                else chat.dialog
            )
            result = await chat.ask(q)
            content = result.content.replace(chr(160), " ").replace(chr(8239), " ")
            outcome = (
                not result.failed
                and result.owner_report_id == run.id
                and "14.12.2026" in content
                and "20.12.2026" in content
            )
            if index in (0, 4):
                outcome = (
                    outcome
                    and result.document_name == "Сводка_2026-12-14_2026-12-20_v1.pdf"
                )
            if index == 1:
                outcome = outcome and all(
                    number(x).replace(chr(160), " ") in content for x in values.values()
                )
            if index == 2:
                outcome = outcome and "остатки" in content and "калькулятор" in content
            if index == 3:
                outcome = outcome and content.count("неразложенный остаток") == 7
            print(
                index + 1,
                bool(outcome),
                len(result.evidence),
                len(result.plots),
                result.model_usage,
                flush=True,
            )
            assert outcome, f"Live integration case {index + 1} failed"
    assert len(await store.recent_ready()) == 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--paid-live", required=True, action="store_true")
    parser.add_argument("--products", action="store_true")
    args = parser.parse_args()
    with evaluation(ROOT / "data" / "ag-budget.sqlite3", "live"):
        asyncio.run(check(products=args.products))
