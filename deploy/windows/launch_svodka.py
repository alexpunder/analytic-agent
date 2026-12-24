"""Локальный запуск установленной «Сводки» и команд выпуска."""

import argparse
import os
import sys
from pathlib import Path
from shutil import copyfile

from deploy.windows.profile import migrate_profile
from src.core.config import PROJECT_ROOT, RESOURCE_ROOT


def prepare_profile() -> None:
    """Создать папки пользователя при первом запуске."""
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    migrate_profile(local / "Svodka", PROJECT_ROOT)
    for folder in ("data", "inputs"):
        (PROJECT_ROOT / folder).mkdir(parents=True, exist_ok=True)
    example = PROJECT_ROOT / ".env.example"
    if not example.exists():
        copyfile(RESOURCE_ROOT / "svodka.env.example", example)


def main() -> int:
    action, *args = sys.argv[1:] or ["open"]
    prepare_profile()
    from src.preferences.profile import Profile

    Profile().activate()
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    if action == "report":
        from scripts.weekly_owner_report import main as run_report

        sys.argv = [sys.argv[0], *args]
        return run_report()
    if action == "schedule":
        from scripts.run_weekly_report import main as run_schedule

        sys.argv = [sys.argv[0], *args]
        return run_schedule()
    if action == "profile":
        os.startfile(PROJECT_ROOT)
        return 0

    from streamlit.web import bootstrap

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("open",))
    parser.add_argument("--port", type=int, default=8517)
    parser.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args([action, *args])
    os.chdir(PROJECT_ROOT)
    flags = {
        "global_developmentMode": False,
        "server_address": "127.0.0.1",
        "browser_serverAddress": "127.0.0.1",
        "server_port": options.port,
        "browser_serverPort": options.port,
        "server_headless": options.headless,
        "server_fileWatcherType": "none",
        "browser_gatherUsageStats": False,
        "server_enableStaticServing": False,
    }
    bootstrap.load_config_options(flags)
    bootstrap.run(
        str(RESOURCE_ROOT / "svodka_ui.py"),
        False,
        [],
        flags,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        if Path(sys.executable).stem == "Svodka":
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None, str(exc), "Ошибка запуска «Сводки»", 0x10
            )
        raise
