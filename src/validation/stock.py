"""Отдельные проекции запасов на дату. Исторический баланс не подтверждает прежнюю редакцию нормы."""

import json
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from src.analytics.demand_forecast import DemandForecast
from src.analytics.production_plan import PlanningInputs, ProductionPlan
from src.core.config import AppSettings
from src.integrations.onec import odata_planning as api
from src.integrations.onec.odata import ODataIssue
from src.reports.onec_odata import odata_report_scope_key
from src.validation.collect import archive
from src.validation.series import HOLDOUT, WEEK


def saved_plans(path, owner):
    if not path.is_file():
        return []
    with archive(path) as db:
        return [
            {"forecast": json.loads(f), "inputs": json.loads(i), "body": json.loads(p)}
            for f, i, p in db.execute(
                "select forecast,inputs,body from production_plans where owner_id=? order by created_at,id",
                (owner,),
            )
        ]


async def balances(reader, items, day):
    keys = {v.id for v in items.values()}
    inventory = defaultdict(lambda: defaultdict(lambda: [Decimal(0), Decimal(0)]))
    for register, column, index in [
        (api.STOCK, "СтруктурнаяЕдиница_Key", 0),
        (api.NEED, "Склад_Key", 1),
    ]:
        for record in await reader.balances(register, keys, day):
            sku = api._sku(record)
            if sku not in items or index and record["ТипДвижения"] != "Отгрузка":
                continue
            qty = Decimal(str(record[api.AMOUNT]))
            inventory[sku][record["Организация_Key"], record[column]][index] += (
                max(qty, 0) if index else qty
            )
    stocks = {}
    for key in items:
        points = inventory[key]
        stocks[key] = {
            "physical": sum(v[0] for v in points.values()),
            "protected": sum(v[1] for v in points.values()),
            "locations": [
                {
                    "organization": org,
                    "warehouse": wh,
                    "physical": v[0],
                    "protected": v[1],
                }
                for (org, wh), v in sorted(points.items())
            ],
            "location_coverage": all(
                UUID(org).int and UUID(wh).int for org, wh in points
            ),
        }
    return stocks


async def movements(reader, items, roots, start):
    """Расход компонентов только по регистраторам с выпуском контрольных изделий."""
    return [
        doc
        for i in range(4)
        for doc in await movements_week(reader, items, roots, start + i * WEEK)
    ]


async def movements_week(reader, items, roots, start):
    end = start + WEEK
    ids = {v.id for v in items.values()}
    condition = (
        f"Period ge datetime'{start}T00:00:00' and Period lt datetime'{end}T00:00:00' and Active eq true and Recorder_Type eq 'StandardODATA.{api.ASSEMBLY}' and "
        + api._matches("Номенклатура_Key", ids)
        + " and "
        + api._matches("Организация_Key", reader.profile.organizations)
    )
    rows = await reader._get(api.STOCK_MOVEMENTS, api.CONTROL_FIELDS, condition)
    seen = set()
    by_doc = defaultdict(list)
    for r in rows:
        day = datetime.fromisoformat(r["Period"]).date()
        if (
            not start <= day < end
            or UUID(r["Организация_Key"]) not in reader.profile.organizations
            or not r["Active"]
            or r["Recorder_Type"] != "StandardODATA." + api.ASSEMBLY
        ):
            raise ODataIssue("movement_scope")
        doc = re.findall(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", r["Recorder"], re.I
        )
        if len(doc) != 1 or (doc[0], r["LineNumber"]) in seen:
            raise ODataIssue("movement_identity")
        seen.add((doc[0], r["LineNumber"]))
        if api._sku(r) in items:
            by_doc[doc[0]].append(
                (day, api._sku(r), r["RecordType"], Decimal(str(r["Количество"])))
            )
    selected = [
        v
        for v in by_doc.values()
        if any(k in roots and kind in ("Приход", "Receipt") for _, k, kind, _ in v)
    ]
    return selected


async def stock(run, service):
    profile = service._local_profiles()[4]
    settings = service.onec
    if not profile or profile.publication_scope != odata_report_scope_key(settings):
        run.issue("stock", "missing_profile")
        return
    if "plans" not in run.meta["files"]:
        plans = saved_plans(
            Path("data/production-plans.sqlite3"), AppSettings().owner_id
        )
        if not plans:
            run.issue("plans", "no_plans")
            return
        run.put("plans", plans)
    record = run.read("plans")[-1]
    plan = ProductionPlan.model_validate(record["body"])
    inputs = PlanningInputs.model_validate(record["inputs"])
    forecast = DemandForecast.model_validate(record["forecast"])
    if "fresh" not in run.meta["files"]:
        try:
            fresh = await api.capture_planning_inputs(
                settings, forecast, plan.method, profile
            )
            run.put("fresh", fresh.model_dump(mode="json"))
        except ODataIssue as e:
            run.issue("fresh", e.code)
    if {inputs.items[k].id for k in plan.forecast_skus} != set(profile.demand_items):
        run.issue("stock", "scope_mismatch")
        return
    async with api._planning_client(settings, None) as client:
        for index in reversed(range(13)):
            start = HOLDOUT + index * 4 * WEEK
            key = f"balance-{start}"
            if key in run.meta["files"] or not settings.permits_report(
                start, start + 4 * WEEK - WEEK // 7
            ):
                continue
            reader = api._Reader(settings.endpoint(), client, profile)
            try:
                positions = await balances(reader, inputs.items, start)
            except ODataIssue as e:
                run.issue(key, e.code)
                continue
            try:
                activity = await movements(
                    reader, inputs.items, plan.forecast_skus, start
                )
            except ODataIssue as e:
                run.issue("movement-" + str(start), e.code)
                activity = None
            run.put(
                key,
                {
                    "day": start,
                    "stock": positions,
                    "movements": activity,
                    "sources": [x.model_dump(mode="json") for x in reader.audits()],
                },
            )
            print(
                key,
                len(positions),
                None if activity is None else len(activity),
                flush=True,
            )
