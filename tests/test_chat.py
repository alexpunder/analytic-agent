"""Проверки чата без подключения к реальной модели и внешним сервисам."""

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch

from pydantic_ai.exceptions import OutputTokenLimitExceeded
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.result import StreamedRunResult
from streamlit.testing.v1 import AppTest

from src.llm import ChatSettings, ReplyStatus, stream_reply, stream_reply_sync

APP_PATH = Path(__file__).resolve().parents[1] / "src" / "main.py"


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_window_does_not_discard_full_history(self):
        from src.agent.runtime import create_runtime

        runtime = create_runtime()
        runtime.settings.history_turns = 1
        requests = []

        async def generate(messages, info):
            requests.append(list(messages))
            yield "Ответ"

        history = []
        with (
            patch("src.llm.create_runtime", return_value=runtime),
            patch(
                "src.llm.OpenAIChatModel",
                return_value=FunctionModel(stream_function=generate),
            ),
        ):
            for question in ("Первый", "Второй", "Третий"):
                _ = [
                    chunk
                    async for chunk in stream_reply(
                        question, history, ChatSettings(_env_file=None)
                    )
                ]
        prompts = [
            part.content
            for message in requests[-1]
            for part in message.parts
            if isinstance(part, UserPromptPart)
        ]
        self.assertEqual(prompts, ["Второй", "Третий"])
        self.assertEqual(len(history), 6)

    async def test_stream_and_follow_up_keep_completed_context(self):
        requests = []

        async def generate(messages, info):
            requests.append(list(messages))
            yield "Привет"
            await asyncio.sleep(0.15)
            yield ", мир!"

        history = []
        settings = ChatSettings(_env_file=None)
        with patch(
            "src.llm.OpenAIChatModel",
            return_value=FunctionModel(stream_function=generate),
        ):
            chunks = [
                chunk async for chunk in stream_reply("Первый", history, settings)
            ]
            self.assertEqual("".join(chunks), "Привет, мир!")
            self.assertGreaterEqual(len(chunks), 2)
            self.assertTrue(history)
            _ = [chunk async for chunk in stream_reply("Второй", history, settings)]

        prompts = [
            part.content
            for message in requests[1]
            for part in message.parts
            if isinstance(part, UserPromptPart)
        ]
        self.assertEqual(prompts, ["Первый", "Второй"])

    async def test_interrupted_stream_does_not_commit_history(self):
        async def generate(messages, info):
            yield "Частичный ответ"
            raise RuntimeError("Connection lost")

        history = []
        settings = ChatSettings(_env_file=None)
        with patch(
            "src.llm.OpenAIChatModel",
            return_value=FunctionModel(stream_function=generate),
        ):
            with self.assertRaises(RuntimeError):
                _ = [chunk async for chunk in stream_reply("Вопрос", history, settings)]
        self.assertEqual(history, [])

    async def test_token_limit_preserves_text_and_history(self):
        async def generate(messages, info):
            yield "Ответ остановлен посередине"

        history = []
        status = ReplyStatus()
        with (
            patch(
                "src.llm.OpenAIChatModel",
                return_value=FunctionModel(stream_function=generate),
            ),
            patch.object(
                StreamedRunResult,
                "response",
                new_callable=PropertyMock,
                return_value=ModelResponse(
                    parts=[TextPart("Ответ остановлен посередине")],
                    finish_reason="length",
                ),
            ),
        ):
            chunks = [
                chunk
                async for chunk in stream_reply(
                    "Вопрос", history, ChatSettings(_env_file=None), status=status
                )
            ]
        self.assertEqual("".join(chunks), "Ответ остановлен посередине")
        self.assertEqual(status.finish_reason, "length")
        self.assertTrue(history)


class ChatUITests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(
            os.environ,
            {"AGENT_MEMORY_DB_PATH": str(Path(directory.name) / "test.sqlite3")},
        )
        environment.start()
        self.addCleanup(environment.stop)

    def test_ui_consumes_real_agent_in_one_async_context(self):
        async def generate(messages, info):
            yield "Начало "
            await asyncio.sleep(0.15)
            yield "и конец"

        with patch(
            "src.llm.OpenAIChatModel",
            return_value=FunctionModel(stream_function=generate),
        ):
            app = AppTest.from_file(APP_PATH).run()
            app.chat_input[0].set_value("Вопрос").run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertEqual(len(app.session_state["model_history"]), 2)
            self.assertEqual(
                app.session_state["messages"][-1]["content"], "Начало и конец"
            )

    def test_cancelled_ui_stream_closes_in_its_original_task(self):
        tasks = []

        async def reply(prompt, history, settings, *, status=None):
            original_task = asyncio.current_task()
            try:
                for _ in range(50):
                    yield "часть"
            finally:
                tasks.append((original_task, asyncio.current_task()))

        with patch("src.llm.stream_reply", reply):
            stream = stream_reply_sync("Вопрос", [], ChatSettings(_env_file=None))
            next(stream)
            stream.close()
        self.assertEqual(len(tasks), 1)
        self.assertIs(tasks[0][0], tasks[0][1])

    def test_submit_rerun_follow_up_and_clear(self):
        calls = []

        async def reply(prompt, history, settings, *, status=None):
            calls.append((prompt, len(history)))
            yield "Ответ "
            yield "модели"
            history.append(ModelResponse(parts=[TextPart("Ответ модели")]))

        with patch("src.llm.stream_reply", reply):
            app = AppTest.from_file(APP_PATH).run()
            self.assertEqual(calls, [])
            app.chat_input[0].set_value("Первый вопрос").run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.chat_message), 2)
            app.run()
            self.assertEqual(len(calls), 1)
            app.chat_input[0].set_value("Второй вопрос").run()
            self.assertEqual(calls, [("Первый вопрос", 0), ("Второй вопрос", 1)])
            app.sidebar.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertEqual(len(app.chat_message), 0)
            self.assertEqual(app.session_state["model_history"], [])

    def test_saved_conversation_reopens_without_calling_model(self):
        calls = []

        async def reply(prompt, history, settings, *, status=None):
            calls.append(prompt)
            yield "Сохранённый ответ"
            history.append(ModelResponse(parts=[TextPart("Сохранённый ответ")]))

        with patch("src.llm.stream_reply", reply):
            app = AppTest.from_file(APP_PATH).run()
            app.chat_input[0].set_value("Сохранить диалог").run()
            conversation_id = app.session_state["conversation_id"]
            restored = AppTest.from_file(APP_PATH).run()
            restored.selectbox(key="saved_conversation").select(conversation_id).run()
            restored.button(key="open_conversation").click().run()
            self.assertFalse(restored.exception)
            self.assertEqual(len(restored.chat_message), 2)
            self.assertEqual(len(restored.session_state["model_history"]), 1)
            self.assertEqual(calls, ["Сохранить диалог"])
            restored.button(key="delete_conversation").click().run()
            self.assertFalse(restored.exception)
            self.assertEqual(len(restored.chat_message), 0)
            self.assertEqual(restored.session_state["model_history"], [])

    def test_explicit_memory_form_save_and_delete(self):
        from src.agent.runtime import create_runtime

        app = AppTest.from_file(APP_PATH).run()
        next(
            field for field in app.text_input if field.label == "Название факта"
        ).set_value("currency")
        app.text_area[0].set_value("RUB")
        next(
            button for button in app.button if button.label == "Запомнить"
        ).click().run()
        self.assertFalse(app.exception)
        facts = asyncio.run(create_runtime().memory.search_facts("currency"))
        self.assertEqual(facts[0].value, "RUB")
        app.button(key="delete_memory").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(asyncio.run(create_runtime().memory.search_facts()), [])

    def test_partial_failure_is_visible_and_excluded_from_context(self):
        async def reply(prompt, history, settings, *, status=None):
            yield "Начало ответа"
            raise RuntimeError("Sensitive server error")

        with patch("src.llm.stream_reply", reply):
            app = AppTest.from_file(APP_PATH).run()
            app.chat_input[0].set_value("Вопрос").run()
            self.assertFalse(app.exception)
            self.assertTrue(app.error)
            self.assertNotIn("Sensitive server error", app.error[0].value)
            self.assertEqual(app.session_state["model_history"], [])
            self.assertTrue(app.session_state["messages"][-1]["failed"])
            self.assertEqual(
                app.session_state["messages"][-1]["content"], "Начало ответа"
            )
            app.run()
            self.assertTrue(app.error)

    def test_limit_shows_warning_and_continue_uses_previous_response(self):
        calls = []

        async def reply(prompt, history, settings, *, status=None):
            calls.append((prompt, len(history)))
            yield "Часть ответа" if len(calls) == 1 else "Продолжение"
            history.append(ModelResponse(parts=[TextPart("Часть ответа")]))
            status.finish_reason = "length" if len(calls) == 1 else "stop"

        with patch("src.llm.stream_reply", reply):
            app = AppTest.from_file(APP_PATH).run()
            app.chat_input[0].set_value("Вопрос").run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertTrue(app.warning)
            self.assertEqual(len(app.session_state["model_history"]), 1)
            next(
                button for button in app.button if button.label == "Продолжить ответ"
            ).click().run()
            self.assertFalse(app.exception)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][1], 1)
            self.assertIn("Продолжи", calls[1][0])
            self.assertFalse(app.session_state["messages"][-1]["limited"])

    def test_thinking_only_limit_is_not_a_connection_error(self):
        async def reply(prompt, history, settings, *, status=None):
            raise OutputTokenLimitExceeded("token budget consumed by thinking")
            yield  # pragma: no cover

        with patch("src.llm.stream_reply", reply):
            app = AppTest.from_file(APP_PATH).run()
            app.chat_input[0].set_value("Вопрос").run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertIn("Лимит включает размышления", app.warning[0].value)
            self.assertEqual(app.session_state["model_history"], [])


if __name__ == "__main__":
    unittest.main()
