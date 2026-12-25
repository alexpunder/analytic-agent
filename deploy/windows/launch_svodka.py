"""Локальный запуск установленной «Сводки» и команд выпуска."""

import os
import sys
from pathlib import Path
from shutil import copyfile

from deploy.windows.migrate import migrate_profile
from src.core.config import PROJECT_ROOT, RESOURCE_ROOT


def prepare_profile() -> None:
    """Создать папки пользователя при первом запуске."""
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    migrate_profile(local / "Svodka", PROJECT_ROOT)
    for folder in ("data", "inputs", "config"):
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

    if action == "self-test":
        from deploy.windows.verify import verify

        return verify()
    if action != "open":
        raise ValueError("Неизвестная команда Сводки.")
    from src.desktop.window import main as launch

    return launch()


if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    try:
        raise SystemExit(main())
    except Exception:
        if Path(sys.executable).stem == "Svodka":
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None,
                "Проверьте доступ к папке установки и настройки профиля.",
                "Ошибка запуска «Сводки»",
                0x10,
            )
        raise
