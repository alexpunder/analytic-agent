"""Повторное чтение контрольных проекций отдельно от сборщика сводки."""

import asyncio
import json
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

from src.integrations.marketplaces.rask_xlsm import load_rask_inputs
from src.integrations.onec.odata import open_odata_client
from src.integrations.onec.odata_production import read_assembly_count
from src.integrations.onec.odata_shipments import read_shipment_headers
from src.integrations.onec.odata_week import read_odata_week_snapshot
from src.reports.owners.models import DateSpan
from src.reports.owners.workbooks import read_cost_book, read_labor_hours
from src.validation.archive import checksum, request
from src.validation.collect import archive


def previous(run):
    from src.core.config import AppSettings

    owner = AppSettings().owner_id
    for name, file in (
        ("first", "real-w51.sqlite3"),
        ("second", "ag-real/owners.db"),
        ("prior", "accepted-v2.sqlite3"),
    ):
        path = Path("data") / file
        if not path.exists() or name in run.meta["files"]:
            continue
        with archive(path) as db:
            rows = db.execute(
                """select kind,context,payload,finished_at from owner_product_versions
            join owners_report_runs on owner_product_versions.report=owners_report_runs.id
            where kind in ('catalog','forecast') order by owner_product_versions.rowid"""
            )
            values = []
            for kind, ctx, data, t in rows:
                ctx = json.loads(ctx)
                if ctx.get("owner_id") != ("ag-eval" if name == "second" else owner):
                    continue
                values.append(
                    {
                        "kind": kind,
                        "period": ctx["periods"]["current"],
                        "captured": t,
                        "policy": ctx["methodology_version"],
                        "bindings": {
                            b["key"]: checksum(b["scope_id"].encode())
                            for b in ctx["bindings"]
                        },
                        "data": json.loads(data),
                    }
                )
            if values:
                run.put(name, values)


def books(run, service):
    files = service.workbooks
    if (
        "books" not in run.meta["files"]
        and files.calculator.body
        and files.sku_profile.body
    ):
        run.put(
            "books",
            {
                "book": asdict(read_cost_book(files.calculator)),
                "profile": json.loads(files.sku_profile.body),
                "digests": [
                    f.digest
                    for f in (files.calculator, files.sku_profile, files.timesheet)
                ],
            },
        )
    manifest = Path("inputs/rask-pilot/manifest.json")
    if manifest.exists() and "sheets" not in run.meta["files"]:
        run.put(
            "sheets",
            {
                i.marketplace: {
                    str(w.start): w.values.model_dump(mode="json") for w in i.book.weeks
                }
                for i in load_rask_inputs(manifest)
                if i.book
            },
        )


async def invoices(settings, period, profile):
    base = settings.endpoint()
    async with open_odata_client(settings, base, None, shipments=True) as client:
        records = {}
        for rule in profile.rules:
            docs = await read_shipment_headers(client, base, period, rule)
            records[rule.domain] = [
                {
                    "id": checksum(r.id.bytes),
                    "buyer": checksum(r.buyer.bytes),
                    "amount": r.amount,
                }
                for r in docs.values()
            ]
        return records


async def invoice_detail(run, service):
    """Найти конкретные накладные с отличием суммы заголовка от строк запасов."""
    from collections import defaultdict
    from datetime import date
    from decimal import Decimal

    from src.integrations.onec.odata_products import (
        MAX_BATCH_LINES,
        PRODUCT_LINE_FIELDS,
        SHIPMENT_RESOURCE,
        _by_key,
        _Line,
    )
    from src.validation.archive import compare

    period = DateSpan(start=date(2026, 1, 1), end=date(2026, 12, 23))
    settings = service.onec
    profile = service._local_profiles()[0]
    if not profile or not settings.permits_report(period.start, period.end):
        run.issue("invoice_detail", "scope")
        return
    base = settings.endpoint()
    async with open_odata_client(
        settings, base, None, shipments=True, products=True, weekly=True
    ) as client:
        for rule in profile.rules:
            key = "invoice-" + rule.domain
            if key in run.meta["files"]:
                continue
            try:
                docs = await read_shipment_headers(client, base, period, rule)
                sums = defaultdict(Decimal)
                seen = set()
                async for raw in _by_key(
                    client,
                    base,
                    SHIPMENT_RESOURCE + "_Запасы",
                    PRODUCT_LINE_FIELDS,
                    docs,
                    MAX_BATCH_LINES,
                ):
                    item = _Line.model_validate(raw)
                    if (item.reference, item.number) in seen:
                        raise ValueError("Повтор строки")
                    seen.add((item.reference, item.number))
                    sums[item.reference] += item.total
                run.put(
                    key,
                    [
                        {
                            "date": row.date.date(),
                            **compare(
                                checksum(row.id.bytes), row.amount, sums.get(row.id)
                            ),
                        }
                        for row in docs.values()
                    ],
                )
                print(key, len(docs), flush=True)
            except ValueError as exc:
                run.issue(key, getattr(exc, "code", type(exc).__name__))


async def controls(run, service):
    previous(run)
    books(run, service)
    shipments, _, prod, *_ = service._local_profiles()
    settings = service.onec
    for key in ("w49", "w51", "w48", "w50"):
        first = request(key).week_start
        period = DateSpan(start=first, end=first + timedelta(days=6))
        if not settings.permits_report(period.start, period.end):
            run.issue("control-" + key, "scope")
            continue
        for kind in ("hours", "allocated", "register", "invoices", "assemblies"):
            name = kind + "-" + key
            if name in run.meta["files"]:
                continue
            try:
                async with asyncio.timeout(140):
                    if kind == "hours":
                        data = asdict(
                            read_labor_hours(service.workbooks.timesheet, (period,))[
                                first
                            ]
                        )
                    elif kind == "allocated":
                        from src.integrations.marketplaces.rask_live import slices
                        from src.integrations.onec.odata_timesheet import (
                            read_workshop_hints,
                        )

                        hints = {}
                        for a, b in slices(period.start, period.end):
                            hints[a.year, a.month] = await read_workshop_hints(
                                settings, a, b
                            )
                        data = asdict(
                            read_labor_hours(
                                service.workbooks.timesheet, (period,), hints
                            )[first]
                        )
                    elif kind == "register":
                        data = (
                            await read_odata_week_snapshot(
                                settings, first, check_register=True
                            )
                        ).model_dump(mode="json")
                    elif kind == "invoices":
                        if not shipments:
                            raise ValueError("Нет профиля")
                        data = await invoices(settings, period, shipments)
                    else:
                        data = (
                            await read_assembly_count(
                                settings,
                                period,
                                profile=prod,
                                allow_partial_output=True,
                            )
                        ).model_dump(mode="json")
                    run.put(name, data)
                    print(name, flush=True)
            except (ValueError, TimeoutError) as e:
                run.issue(name, getattr(e, "code", type(e).__name__))
