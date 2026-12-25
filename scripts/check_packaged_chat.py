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
    parser.add_argument("--migration", choices=("create", "reopen"))
    parser.add_argument("--paid", action="store_true")
    parser.add_argument("--paid-dialogue", action="store_true")
    parser.add_argument("--pilot-series")
    parser.add_argument("--cases", type=int, nargs="+")
    args = parser.parse_args()
    if args.pilot_series is not None:
        import re

        if not (
            args.paid_dialogue
            and not args.paid
            and not args.migration
            and re.fullmatch("pilot09-msi-[a-z0-9-]{1,40}", args.pilot_series)
        ):
            parser.error("Нужна новая серия pilot09-msi-* и --paid-dialogue.")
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
    from unittest.mock import patch

    from scripts.check_agent_matrix import seed
    from src.chat.turn import Chat

    if args.migration:
        from src.chat.documents import document_path
        from src.chat.history import open_dialog
        from src.chat.messages import Message, new_dialog

        profile = (base if args.migration == "create" else base / "previous") / "sample"
        info = profile / "ids.txt"

        async def migrate():
            runtime = src.agent.runtime.create_runtime()
            if args.migration == "create":
                profile.mkdir(exist_ok=False)
                chat = Chat(runtime, new_dialog())
                await chat.ask("Какие каналы сильнее всего повлияли на выручку?")
                answer = await chat.ask("на первую неделю июня")
                if not answer.owner_report_id or not answer.evidence or answer.failed:
                    raise RuntimeError("В старом пакете не создан тестовый отчёт.")
                info.write_text(
                    chat.dialog.id + "\n" + answer.owner_report_id, encoding="utf-8"
                )
                return
            dialog, report = info.read_text(encoding="utf-8").splitlines()
            chat = Chat(runtime, await open_dialog(runtime.memory, dialog))
            answer = await chat.ask("А теперь только Ozon")
            if (
                answer.owner_report_id != report
                or not answer.evidence
                or answer.model_usage
                or "Ozon" not in answer.content
            ):
                raise RuntimeError("Обновление нарушило привязку диалога.")
            message = Message(
                role="assistant", content="", owner_report_id=report, attachment=True
            )
            path = await document_path(
                runtime.settings, message, directory=profile / "documents"
            )
            if not path.read_bytes().startswith(b"%PDF-"):
                raise RuntimeError("Архив не открывается в новой версии.")
            print("Previous chat, selected report and offline PDF verified")

        with (
            synthetic(fixed=True),
            patch.dict(
                os.environ,
                {
                    "AGENT_MEMORY_DB_PATH": str(profile / "memory"),
                    "AGENT_OWNER_REPORTS_DB_PATH": str(profile / "owners"),
                },
            ),
            patch("httpx.AsyncClient.send", side_effect=AssertionError),
            patch("httpx.Client.send", side_effect=AssertionError),
        ):
            with patch("httpx2.AsyncClient.send", side_effect=AssertionError):
                asyncio.run(migrate())
        for handle in dll:
            handle.close()
        return

    async def offline():
        runtime = src.agent.runtime.create_runtime()
        if len(runtime.skills.list()) != 24 or not any(
            s.name == "business_decisions" for s in runtime.skills.list()
        ):
            raise RuntimeError("Неполный комплект навыков.")
        base, forecast = await seed(runtime)
        for dialog, query, expected in [
            (base, "Покажи ABC WB", "TEA6"),
            (base, "Сценарий TEA6 WB цена +10%", "48,40"),
            (forecast, "Сравни методы прогноза", "MAE"),
        ]:
            answer = await Chat(runtime, dialog).ask(query)
            if answer.failed or expected not in answer.content or not answer.evidence:
                raise RuntimeError(
                    f"Packaged tool failed ({expected!r}, failed={answer.failed}, evidence={len(answer.evidence)})"
                )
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
        for question, expected in [
            ("А теперь только Ozon", "Ozon · Выручка"),
            ("Топ-3 товаров WB по штукам", "TEA6"),
            ("А второй?", "TEA5"),
            ("Покажи выручку этого товара", "40 ₽"),
            ("Вернёмся к анализу каналов", "01.06.2026"),
            ("А теперь только WB", "Wildberries · Выручка"),
        ]:
            chat.dialog = await open_dialog(runtime.memory, chat.dialog.id)
            answer = await chat.ask(question)
            if (
                answer.failed
                or expected not in answer.content
                or answer.model_usage
                or not answer.evidence
                or answer.owner_report_id != comparison.owner_report_id
            ):
                raise RuntimeError("Нарушена привязка диалога в поставке.")
        print("Eight continuous turns with saved selections verified")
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
            "24 procedures, summary PDF, ABC, forecast, scenario, dates and metrics verified"
        )

    with (
        synthetic(fixed=True),
        patch("httpx2.AsyncClient.send", side_effect=AssertionError),
    ):
        asyncio.run(offline())
        tools = working_chat_tools(src.agent.runtime.create_runtime()).agent_tools(
            reuse_results=True
        )
        if not any(t.name == "create_owner_report" for t in tools):
            raise RuntimeError("В пакете не найдены инструменты.")
    if args.paid_dialogue:
        from src.agent.budget import evaluation
        from src.chat.messages import new_dialog

        values = dotenv_values(root / ".env")
        for key in ("YANDEX_AISTUDIO_API_KEY", "YANDEX_AISTUDIO_FOLDER_ID"):
            os.environ[key] = values.get(key) or os.getenv(key, "")

        async def paid_dialogue():
            chat = Chat(src.agent.runtime.create_runtime(), new_dialog())
            for question, expected in [
                ("Сколько выручки у WB?", "период"),
                ("За прошлую неделю", "200 ₽"),
                ("Сколько наторговали на Озоне?", "100 ₽"),
                ("А теперь только WB", "200 ₽"),
                ("Покажи топ-3 товаров WB по штукам", "TEA6"),
                ("А второй?", "TEA5"),
            ]:
                answer = await chat.ask(question)
                if (
                    answer.failed
                    or expected not in answer.content
                    or ("наторговали" in question and not answer.model_usage)
                ):
                    raise RuntimeError("Не пройдена проверка Qwen4 в пакете.")

        with (
            synthetic(fixed=True),
            evaluation(
                root / "data/ag-budget.sqlite3",
                args.pilot_series or "mt-package-" + args.release,
            ) as budget,
        ):
            if args.pilot_series and any(
                x[0] == args.pilot_series for x in budget.totals()
            ):
                parser.error("Серия уже запускалась")
            asyncio.run(paid_dialogue())
            if args.pilot_series and [
                x[1] for x in budget.totals() if x[0] == args.pilot_series
            ] != ["counted"]:
                raise RuntimeError("Нет подтверждённого учёта запросов из пакета")
        print("Packaged Qwen dialogue verified")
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
