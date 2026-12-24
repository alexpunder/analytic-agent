"""Внешний стенд для кода из административно распакованного MSI.

Запускать только для проверенного локального пакета с Python 3.12 -I -S.
Используются синтетические сценарии из репозитория и зависимости из пакета.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--paid", action="store_true")
    parser.add_argument("--cases", type=int, nargs="+")
    args = parser.parse_args()
    base = args.folder.resolve()
    lib = base / "lib"
    if (
        not sys.flags.isolated
        or not sys.flags.no_site
        or not (lib / "src/desktop/window.pyc").exists()
    ):
        parser.error("Нужны python -I -S и распакованная Сводка.")
    sys.path[:0] = [str(lib), str(lib / "library.zip")]
    os.environ["AGENT_WEASYPRINT_EXE"] = str(base / "renderer" / "weasyprint.exe")
    os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
    dll = [
        os.add_dll_directory(str(d))
        for d in (base, lib, lib / "PySide6", lib / "shiboken6")
    ]
    root = Path(__file__).resolve().parents[1]
    sys.path.append(str(root))
    from dotenv import dotenv_values

    import src.agent.runtime
    from scripts.check_desktop_agent import run
    from scripts.desktop_cases import synthetic
    from src.tools.working_owners import working_chat_tools

    if not Path(src.agent.runtime.__file__).is_relative_to(lib):
        parser.error("Не удалось загрузить код из пакета.")
    with synthetic():
        tools = working_chat_tools(src.agent.runtime.create_runtime()).agent_tools(
            reuse_results=True
        )
        if not any(t.name == "create_owner_report" for t in tools):
            raise RuntimeError("В пакете не найдены инструменты.")
    if args.paid:
        values = dotenv_values(root / ".env")
        for key in ("YANDEX_AISTUDIO_API_KEY", "YANDEX_AISTUDIO_FOLDER_ID"):
            os.environ[key] = values.get(key) or os.getenv(key, "")
        asyncio.run(run(args.cases or range(1, 31)))
    for handle in dll:
        handle.close()


if __name__ == "__main__":
    main()
