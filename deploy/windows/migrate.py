"""Однократный перенос профиля предыдущих версий в папку установки."""

import sqlite3
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile

DATABASE_SUFFIXES = {".sqlite3", ".sqlite", ".db"}
DATABASE_JOURNALS = ("-wal", "-shm", "-journal")
MIGRATION_MARKER = ".profile-migrated"


def _copy_input(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        dir=destination.parent, prefix=".svodka-", delete=False
    ) as file:
        temporary = Path(file.name)
    try:
        if source.suffix.lower() in DATABASE_SUFFIXES:
            sqlite_backup(source, temporary)
        else:
            copyfile(source, temporary)
        # Windows rename leaves an existing destination intact.
        try:
            if not destination.exists():
                temporary.rename(destination)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def sqlite_backup(source: Path, destination: Path) -> None:
    """Включить подтверждённые записи из WAL и оставить старую базу доступной."""
    origin = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    target = sqlite3.connect(destination)
    try:
        origin.backup(target)
    finally:
        target.close()
        origin.close()


def migrate_profile(legacy: Path, installation: Path) -> None:
    """Перенести профиль без замены готовых настроек и архивов новой установки."""
    legacy, installation = legacy.resolve(), installation.resolve()
    marker = installation / MIGRATION_MARKER
    if legacy == installation or not legacy.is_dir() or marker.exists():
        return
    files = [legacy / ".env"]
    for folder in ("data", "inputs", "skills"):
        files.extend((legacy / folder).rglob("*"))
    for source in files:
        if not source.is_file() or source.name.endswith(DATABASE_JOURNALS):
            continue
        destination = installation / source.relative_to(legacy)
        if (
            destination.exists()
            or not source.resolve().is_relative_to(legacy)
            or not destination.resolve().is_relative_to(installation)
        ):
            continue
        _copy_input(source, destination)
    marker.touch(exist_ok=True)
