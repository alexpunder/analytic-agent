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
    parser.add_argument("--release", default="local")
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
    from scripts.check_agent_matrix import seed
    from src.chat.turn import Chat

    async def offline():
        runtime = src.agent.runtime.create_runtime()
        if len(runtime.skills.list()) != 23:
            raise RuntimeError("Неполный комплект навыков.")
        base, forecast = await seed(runtime)
        for dialog, query, expected in [
            (base, "Покажи ABC WB", "TEA6"),
            (base, "Сценарий TEA6 WB цена +10%", "48,40"),
            (forecast, "Сравни методы прогноза", "MAE"),
        ]:
            answer = await Chat(runtime, dialog).ask(query)
            if answer.failed or expected not in answer.content or not answer.evidence:
                raise RuntimeError("Не прошла проверка инструментов из пакета.")
        from src.chat.history import open_dialog
        from src.chat.intents import understand
        from src.chat.messages import new_dialog
        from src.tools.calendar import parse_period

        chat = Chat(runtime, new_dialog())
        pending = await chat.ask("Какие каналы сильнее всего повлияли на выручку?")
        if not pending.period_question_id or pending.model_usage:
            raise RuntimeError("Чат не запросил период для сравнения каналов.")
        chat.dialog = await open_dialog(runtime.memory, chat.dialog.id)
        comparison = await chat.ask("на первую неделю июня")
        if (
            comparison.failed
            or comparison.attachment
            or comparison.model_usage
            or not comparison.evidence
            or not comparison.plots
            or not all(
                value in comparison.content
                for value in (
                    "01.06.2026–07.06.2026",
                    "25.05.2026–31.05.2026",
                    "Wildberries (-25 ₽), Ozon (-25 ₽)",
                )
            )
        ):
            raise RuntimeError("Не выполнено сравнение каналов после уточнения недели.")
        print("Channel contribution verified after reopening and supplying the week")
        anchor = parse_period("за прошлую неделю")
        intent = understand("Сравни с аналогичным периодом прошлого года", anchor)
        if intent.period is not None or intent.baseline != "year_ago":
            raise RuntimeError("Не сохранён период сравнения.")
        for query, required in [
            ("Какая выручка в этой версии?", ("только по доступным каналам", "300 ₽")),
            (
                "Сопоставь маржу WB и порекомендуй что проверить",
                ("Маржинальность", "Рекомендация"),
            ),
        ]:
            answer = await Chat(runtime, base).ask(query)
            text = answer.content.replace("\xa0", " ")
            if (
                answer.failed
                or not answer.evidence
                or answer.model_usage
                or not all(value in text for value in required)
            ):
                raise RuntimeError("Не прошла локальная проверка показателей.")
        print(
            "23 procedures, summary PDF, ABC, forecast, scenario, dates and metrics verified"
        )

    with synthetic(fixed=True):
        asyncio.run(offline())
        tools = working_chat_tools(src.agent.runtime.create_runtime()).agent_tools(
            reuse_results=True
        )
        if not any(t.name == "create_owner_report" for t in tools):
            raise RuntimeError("В пакете не найдены инструменты.")
    if args.paid:
        values = dotenv_values(root / ".env")
        for key in ("YANDEX_AISTUDIO_API_KEY", "YANDEX_AISTUDIO_FOLDER_ID"):
            os.environ[key] = values.get(key) or os.getenv(key, "")
        import io
        import json
        from contextlib import redirect_stdout

        from scripts.desktop_score import valid

        selected = args.cases or range(1, 31)
        with redirect_stdout(io.StringIO()) as buffer:
            asyncio.run(run(selected, series="packaged-" + args.release))
        records = [json.loads(line) for line in buffer.getvalue().splitlines()]
        failed = [r["case"] for r in records if not valid(r)]
        print(f"Packaged chat: {len(records)} runs, failed IDs {failed}")
        if failed or len(records) != len(selected):
            raise RuntimeError("Packaged chat did not match reference cases.")
    for handle in dll:
        handle.close()


if __name__ == "__main__":
    main()
