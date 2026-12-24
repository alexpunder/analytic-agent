"""Повторное использование только закрытых архивных месяцев рабочего профиля."""

import sqlite3
from datetime import datetime
from pathlib import Path

from src.core.config import AppSettings
from src.integrations.onec.odata import MOSCOW
from src.integrations.onec.odata_products import WeeklyProducts
from src.integrations.onec.odata_week import ODataWeekSnapshot
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.calendar_data import archive_cache_key
from src.reports.owners.models import DateSpan
from src.validation.archive import checksum
from src.validation.collect import END, START, archive, slices


def seed(service, profile):
    if not profile:
        return 0
    source_owner = AppSettings().owner_id
    target = service.store.path
    found = {}
    for file in ("verified-yoy.sqlite3", "accepted-v2.sqlite3"):
        path = Path("data") / file
        if not path.is_file():
            continue
        with archive(path) as old:
            for a, b in slices(START, END):
                if not service.onec.permits_report(a, b):
                    continue
                suffix = archive_cache_key(service.onec, DateSpan(start=a, end=b))
                for model, scope in [
                    (ODataWeekSnapshot, odata_report_scope_key(service.onec)),
                    (WeeklyProducts, profile.model_dump_json()),
                ]:
                    tail = f"{scope}{suffix}/{model.__name__}/{a}/{b}"
                    key = checksum(f"v2/{source_owner}{tail}".encode())
                    row = old.execute(
                        "select captured,payload from owner_month_cache where key=?",
                        (key,),
                    ).fetchone()
                    if (
                        not row
                        or datetime.fromisoformat(row[0])
                        .astimezone(MOSCOW)
                        .date()
                        .replace(day=1)
                        <= b
                    ):
                        continue
                    data = model.model_validate_json(row[1])
                    if isinstance(data, ODataWeekSnapshot) and not data.audit.candidate:
                        continue
                    new = checksum(f"v2/{service.store.owner_id}{tail}".encode())
                    if new not in found or found[new][0] < row[0]:
                        found[new] = row
    with sqlite3.connect(target, timeout=10) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS owner_month_cache(key TEXT PRIMARY KEY, captured TEXT NOT NULL, payload TEXT NOT NULL)"
        )
        db.executemany(
            "INSERT OR IGNORE INTO owner_month_cache VALUES(?,?,?)",
            [(key, *value) for key, value in found.items()],
        )
    return len(found)
