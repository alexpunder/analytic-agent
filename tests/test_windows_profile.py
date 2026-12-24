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
