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

from src.llm import ChatSettings, ReplyStatus, stream_reply, stream_reply_sync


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


if __name__ == "__main__":
    unittest.main()
