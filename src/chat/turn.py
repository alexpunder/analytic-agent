"""Выполнение хода независимо от графического интерфейса."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass

from pydantic_ai.exceptions import ModelHTTPError

from src.agent.runtime import AgentRuntime
from src.agent.yandex import YandexConfigurationError
from src.chat.charts import illustrate
from src.chat.documents import prepare_document
from src.chat.events import progress
from src.chat.mail import mail_request
from src.chat.messages import Message, assistant_message
from src.chat.summaries import run_card
from src.chat.visuals import builders
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.memory.models import Conversation
from src.reports.owners.focus import last_view
from src.reports.owners.grounding import owner_parts


@dataclass
class Chat:
    runtime: AgentRuntime
    dialog: Conversation

    async def ask(
        self, prompt: str, notify=lambda _: None, chunk=lambda _: None, *, card=None
    ):
        prompt = prompt.strip()
        if not prompt or (
            self.dialog.messages and self.dialog.messages[-1].get("pending")
        ):
            raise ValueError("Уже выполняется запрос или сообщение пустое.")
        if not self.dialog.messages:
            self.dialog.title = prompt[:80]
        if mail := mail_request(prompt, self.dialog):
            self.dialog.messages.extend(
                [Message(role="user", content=prompt).saved(), mail.saved()]
            )
            await self.runtime.memory.save_conversation(self.dialog)
            return mail
        history = list(self.dialog.history)
        first = len(history)
        self.dialog.messages.extend(
            [
                Message(role="user", content=prompt).saved(),
                Message(role="assistant", pending=True).saved(),
            ]
        )
        await self.runtime.memory.save_conversation(self.dialog)
        token = progress.set(notify)
        charts_token = builders.set([])
        try:
            if card is not None:
                notify("Подбираю сводку за выбранный период…")
                answer = await run_card(self.runtime, card, history)
            else:
                notify("Анализирую запрос…")
                status = ReplyStatus()
                text = []
                async for part in stream_reply(
                    prompt, history, ChatSettings(), status=status, runtime=self.runtime
                ):
                    chunk(part)
                    text.append(part)
                view = last_view(history[first:])
                answer = assistant_message("".join(text), status, view)
                parts = owner_parts(history[first:])
                if (
                    answer.owner_report_id
                    and not answer.product_action
                    and parts
                    and (
                        parts[-1].tool_name == "create_owner_report"
                        or (
                            parts[-1].tool_name == "get_owner_report"
                            and re.search(r"сводк|отч[её]т|pdf|пдф", prompt, re.I)
                        )
                    )
                ):
                    answer.attachment = True
                if answer.owner_report_id:
                    notify("Готовлю показатели для чата…")
                    await illustrate(self.runtime.settings, answer, prompt, view)
            if answer.attachment:
                await prepare_document(self.runtime.settings, answer, notify)
            self.dialog.history = history
        except asyncio.CancelledError:
            answer = Message(
                role="assistant", failed=True, content="Выполнение отменено."
            )
        except YandexConfigurationError:
            answer = Message(
                role="assistant",
                failed=True,
                content="Укажите ключ и каталог Yandex AI Studio в настройках ИИ-ассистента. Сводки и архив доступны без модели.",
            )
        except ModelHTTPError as exc:
            if exc.status_code in (401, 403):
                reason = "Проверьте ключ, каталог и права доступа к модели."
            elif exc.status_code in (402, 429):
                reason = "Проверьте баланс и лимиты запросов."
            else:
                reason = "Сервис модели временно недоступен."
            answer = Message(
                role="assistant", failed=True, content="Yandex AI Studio. " + reason
            )
        except Exception:
            answer = Message(
                role="assistant",
                failed=True,
                content="Не удалось завершить запрос. Проверьте подключения в настройках и повторите.",
            )
        finally:
            builders.reset(charts_token)
            progress.reset(token)
        self.dialog.messages[-1] = answer.saved()
        await self.runtime.memory.save_conversation(self.dialog)
        return answer


def recover_interrupted(dialog):
    if dialog.messages and dialog.messages[-1].get("pending"):
        dialog.messages[-1] = Message(
            role="assistant",
            failed=True,
            content="Предыдущий запрос был прерван. Можно повторить.",
        ).saved()
        return True
    return False
