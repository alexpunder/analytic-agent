"""Сбор в изолированный архив. Секреты и тела HTTP-запросов не сохраняются."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from src.core.config import AppSettings
from src.integrations.marketplaces.rask_live import LiveRask, slices
from src.integrations.onec.odata_planning import PlanningProfile
from src.integrations.onec.odata_products import WeeklyProducts, read_weekly_products
from src.reports.assortment import collect_catalog, latest
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.calendar_data import archive_cache_key, cached
from src.reports.owners.hybrid import hybrid_archive, working_report_service
from src.reports.owners.models import DateSpan
from src.validation.archive import PERIODS, checksum, request

START = date(2023, 12, 25)
END = date(2026, 12, 20)


def archive(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def recover(settings, path):
    """Проверить идентичность профиля архивному по штатному отпечатку области."""
    if not path.is_file():
        return None
    with archive(path) as db:
        row = db.execute(
            "select inputs,body from production_plans where owner_id=? order by created_at desc limit 1",
            (AppSettings().owner_id,),
        ).fetchone()
    if not row:
        return None
    data, plan = map(json.loads, row)
    org = sorted(
        {
            p["organization"]
            for s in data["stock"].values()
            for p in s.get("locations", [])
        }
    )
    if not org or not data.get("target"):
        return None
    profile = PlanningProfile(
        organizations=org,
        production_location=data["target"],
        demand_items=[data["items"][k]["id"] for k in plan["forecast_skus"]],
        publication_scope=odata_report_scope_key(settings),
    )
    signature = checksum(
        f"{settings.endpoint()}/{settings.username.get_secret_value()}/{profile.model_dump_json()}".encode()
    )
    return profile if signature == data["scope_id"] else None


def service_for(run):
    app = AppSettings(
        owner_id="historical-validation",
        memory_db_path=run.folder / "memory.db",
        owner_reports_db_path=run.folder / "owners.db",
    )
    store = hybrid_archive(run.folder / "owners.db", app.owner_id)
    service = working_report_service(app, store)
    if service.inventory_profile_path and not service.inventory_profile_path.is_file():
        profile = recover(service.onec, Path("data/production-plans.sqlite3"))
        if profile:
            local = run.folder / "inventory.json"
            local.write_text(profile.model_dump_json(), encoding="utf8")
            service.inventory_profile_path = local
    return service


async def retry_catalogs(run, service):
    """Сохранить новую версию при технической ошибке, исходная остаётся для сверки."""
    for key in PERIODS:
        if key not in run.meta["files"] or "retry-" + key in run.meta["files"]:
            continue
        data = run.read(key)
        if any("HTTP" in w for w in data["catalog"]["warnings"]):
            cat = await collect_catalog(service.store, data["report"]["id"])
            if not any("HTTP" in w for w in cat.warnings):
                run.put("retry-" + key, cat.model_dump(mode="json"))
            else:
                run.issue("retry-" + key, "http")


async def reports(run, service, periods=PERIODS):
    for k in periods:
        if k in run.meta["files"]:
            continue
        try:
            ref = await service.resolve_owner_report(request(k))
            report = await service.store.get(ref.id)
            if not report:
                run.issue(k, "report_unavailable")
                continue
            catalog = await latest(service.store, report.id) or await collect_catalog(
                service.store, report.id
            )
            sales = await service.store.products(report.id)
            run.put(
                k,
                {
                    "report": report.model_dump(mode="json"),
                    "catalog": catalog.model_dump(mode="json"),
                    "sales": [s.model_dump(mode="json") for s in sales],
                },
            )
            print(k, len(catalog.rows), len(catalog.incomplete), flush=True)
        except (ValueError, TimeoutError) as e:
            run.issue(k, type(e).__name__)
            print(k, type(e).__name__, flush=True)


async def history(run, service, profile):
    for a, b in reversed(list(slices(START, END))):
        key = "onec-" + str(a)
        if key in run.meta["files"]:
            continue
        period = DateSpan(start=a, end=b)
        if not profile or not service.onec.permits_report(a, b):
            run.issue(key, "scope")
            continue

        async def load(span=period):
            return await read_weekly_products(service.onec, span, profile)

        try:
            async with asyncio.timeout(240):
                data = await cached(
                    service.store.path,
                    service.store.owner_id
                    + profile.model_dump_json()
                    + archive_cache_key(service.onec, period),
                    period,
                    WeeklyProducts,
                    load,
                )
            run.put(
                key,
                {
                    "start": a,
                    "end": b,
                    "sales": [s.model_dump(mode="json") for s in data.sales],
                },
            )
            print(key, len(data.sales), flush=True)
        except (ValueError, TimeoutError) as e:
            run.issue(key, getattr(e, "code", type(e).__name__))


async def markets(run, service, sellers):
    async with LiveRask(service.marketplace.rask_api_key) as api:
        for market, seller in sellers.items():
            key = "rask-" + market
            if key not in run.meta["files"]:
                try:
                    parts = await api.weekly(market, seller, START, END)
                    run.put(
                        key,
                        {
                            str(a): [b, row.model_dump(mode="json")]
                            for a, (b, row) in parts.items()
                        },
                    )
                    print(key, len(parts), flush=True)
                except (ValueError, TimeoutError) as e:
                    run.issue(key, type(e).__name__)


async def collect(run, part="all", periods=None):
    if run.meta.get("sealed"):
        raise ValueError("Набор уже закрыт")
    service = service_for(run)
    profile, *_, ids = service._local_profiles()
    if service.marketplace.rask_mode != "live":
        raise ValueError("Нужен рабочий РАСК")
    sellers = await service._inputs(offline=False)
    scope = checksum(
        json.dumps(
            [
                ids,
                odata_report_scope_key(service.onec),
                sellers,
                service.onec.archive_2025,
            ],
            sort_keys=True,
        ).encode()
    )
    if run.meta.setdefault("scope", scope) != scope:
        raise ValueError("Изменился профиль источников")
    run.update()
    print("inventory", bool(ids[-1]), "sellers", len(sellers), flush=True)
    if part == "reports":
        from src.validation.cache import seed

        seed(service, profile)
        await reports(run, service, periods or PERIODS)
    if part == "series":
        from src.validation.cache import seed

        seed(service, profile)
        await asyncio.gather(
            markets(run, service, sellers), history(run, service, profile)
        )
    if part == "retry":
        await retry_catalogs(run, service)
    if part in ("all", "sources"):
        from src.validation.cache import seed

        seed(service, profile)
        await asyncio.gather(reports(run, service), markets(run, service, sellers))
        await history(run, service, profile)
    if part in ("all", "controls"):
        from src.validation.controls import controls

        await controls(run, service)
    if part in ("all", "stock"):
        from src.validation.stock import stock

        await stock(run, service)
    if part in ("all", "samples"):
        from src.validation.samples import samples

        await samples(run, service, sellers)
