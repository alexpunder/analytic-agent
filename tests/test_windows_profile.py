"""Перенос старого профиля без перезаписи архива новой установки."""

import sqlite3
from contextlib import closing

from deploy.windows.migrate import migrate_profile


def test_profile_migration_backups_the_active_database_and_preserves_settings(tmp_path):
    old = tmp_path / "legacy"
    installed = tmp_path / "Svodka"
    (old / "data").mkdir(parents=True)
    (old / "inputs").mkdir()
    installed.mkdir()
    (old / ".env").write_text("ACTIVE=old", encoding="utf-8")
    (installed / ".env").write_text("ACTIVE=new", encoding="utf-8")
    (old / "inputs" / "file.xlsx").write_bytes(b"synthetic")

    with closing(sqlite3.connect(old / "data" / "archive.sqlite3")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE reports (id TEXT)")
        db.execute("INSERT INTO reports VALUES ('working-report')")
        db.commit()
        migrate_profile(old, installed)
        with closing(sqlite3.connect(installed / "data" / "archive.sqlite3")) as copied:
            assert copied.execute("SELECT id FROM reports").fetchall() == [
                ("working-report",)
            ]
        assert (installed / "inputs" / "file.xlsx").read_bytes() == b"synthetic"
        assert (installed / ".env").read_text(encoding="utf-8") == "ACTIVE=new"
        assert (old / ".env").read_text(encoding="utf-8") == "ACTIVE=old"


def test_repeat_migration_preserves_installed_documents_and_revisions(tmp_path):
    old = tmp_path / "legacy"
    app = tmp_path / "Сводка"
    for folder in ("inputs", "config", "data/reports/key"):
        (app / folder).mkdir(parents=True, exist_ok=True)
        (old / folder).mkdir(parents=True, exist_ok=True)
    for name in (
        "config/settings.dpapi",
        "inputs/Табель.xlsx",
        "data/reports/key/Отчёт.pdf",
    ):
        (app / name).write_bytes(b"installed")
        (old / name).write_bytes(b"old")
    with closing(sqlite3.connect(app / "data/owners.sqlite3")) as db:
        db.execute("create table versions(kind text)")
        db.executemany(
            "insert into versions values (?)",
            [(x,) for x in ("report", "forecast", "chat")],
        )
        db.commit()
    migrate_profile(old, app)
    migrate_profile(old, app)
    with closing(sqlite3.connect(app / "data/owners.sqlite3")) as db:
        assert db.execute("select count(*) from versions").fetchone() == (3,)
    assert all(
        (app / name).read_bytes() == b"installed"
        for name in (
            "config/settings.dpapi",
            "inputs/Табель.xlsx",
            "data/reports/key/Отчёт.pdf",
        )
    )
