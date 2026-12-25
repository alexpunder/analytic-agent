"""Выполнение хода независимо от графического интерфейса."""

import asyncio
import re
from dataclasses import dataclass
from time import perf_counter

from pydantic_ai.exceptions import ModelHTTPError

from src.agent.runtime import AgentRuntime
from src.agent.yandex import YandexConfigurationError
from src.chat.charts import illustrate
from src.chat.continuation import Missing, resolve
from src.chat.decision import interpret
from src.chat.dialogue import checkpoint, recalled, restore, return_to, topic
from src.chat.documents import prepare_document
from src.chat.events import progress
from src.chat.intents import current, period_question, understand
from src.chat.mail import mail_request
from src.chat.messages import Message, assistant_message
from src.chat.selection import bind, capture, selection
from src.chat.summaries import run_card
from src.chat.visuals import builders
from src.core.timing import duration, elapsed, record
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.memory.models import Conversation
from src.reports.owners.focus import last_view
from src.reports.owners.grounding import owner_parts
from src.tools.calendar import PeriodIssue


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
        previous = (
            period_question(self.dialog.messages, prompt) if card is None else None
        )
        prior = restore(self.dialog.messages)
        inherited = ()
        history = list(self.dialog.history)
        first = len(history)
        self.dialog.messages.extend(
            [
                Message(role="user", content=prompt).saved(),
                Message(role="assistant", pending=True).saved(),
            ]
        )
        await self.runtime.memory.save_conversation(self.dialog)
        from src.reports.owners.periods import moscow_today, turn_day

        start = perf_counter()
        times = {}
        timer = elapsed.set(times)
        day_token = turn_day.set(moscow_today())
        row_token = selection.set({})
        intent_token = current.set(None)
        recall_token = recalled.set(None)
        token = progress.set(notify)
        charts_token = builders.set([])
        try:
            if card is None and re.fullmatch(
                r"(отмени(?:ть)?|стоп|отмена|забудь)(?: (?:эту |текущую )?(?:задачу|поручение|вопрос))?[.!]?",
                prompt,
                re.I,
            ):
                answer = Message(
                    role="assistant", content="Поручение отменено.", cancelled=True
                )
            elif card is not None:
                notify("Подбираю сводку за выбранный период…")
                answer = await run_card(self.runtime, card, history)
            else:
                from src.chat.actions import archive
                from src.reports.owners.focus import report_focus

                focus = report_focus(history)
                target = topic(self.dialog.messages[:-2], prompt)
                if target and target.report:
                    focus = (target.report,)
                active = (
                    await archive(self.runtime.settings).status(focus[0])
                    if focus
                    else None
                )
                anchor = active.period if active else None
                if (
                    target
                    and target.report
                    and (
                        not active
                        or active.status != "ready"
                        or (target.period and not target.period.matches(anchor))
                    )
                ):
                    raise PeriodIssue(
                        "Прежняя версия недоступна. Выберите сводку заново."
                    )
                intent = understand(prompt, anchor)
                if previous and not prior:
                    if not intent.period:
                        raise PeriodIssue(
                            "Уточните неделю, месяц, полугодие или год для исходного вопроса."
                        )
                    intent = understand(f"{previous['content']} {prompt}", anchor)
                if target and not intent.period:
                    recalled.set(target)
                    prior = target
                    decision_usage = None
                    intent = return_to(intent, target)
                    inherited = ("topic",)
                    notify("Возвращаюсь к выбранной задаче…")
                else:
                    if (
                        intent.article
                        and not intent.channels
                        and not target
                        and (
                            "forecast" in intent.actions
                            or re.search("хватит ли", prompt, re.I)
                        )
                        and "refresh" not in intent.actions
                    ):
                        from src.chat.continuation import catalog_channel

                        intent = await catalog_channel(
                            archive(self.runtime.settings), intent, focus
                        )
                    intent, decision_usage = await interpret(intent, prior)
                    intent, inherited = resolve(
                        intent, prior, prompt, anchored=bool(focus)
                    )
                if (
                    intent.period
                    and intent.period.kind != "week"
                    and "open" not in intent.actions
                ):
                    from src.chat.intents import available_period
                    from src.integrations.onec.odata import ODataSettings

                    cfg = ODataSettings()
                    if cfg.enabled and cfg.report_through:
                        intent = available_period(
                            intent, cfg.report_through, moscow_today()
                        )
                if target and recalled.get():
                    if target.choice.plan and "plan" in intent.actions:
                        from dataclasses import replace

                        intent = replace(intent, plan_id=target.choice.plan)
                else:
                    intent = bind(intent, self.dialog.messages, focus)
                if (
                    prior
                    and not target
                    and prior.report
                    and focus
                    and prior.report == focus[0]
                    and not prior.choice.forecast
                    and not prior.pending
                    and not intent.period
                ):
                    # При смене товара не подхватывать прежний прогноз из полной истории.
                    if (
                        "plan" in intent.actions
                        and "forecast" in intent.actions
                        and not intent.article
                        and not intent.plan_id
                    ):
                        raise Missing(
                            intent,
                            "object",
                            "Укажите товар и канал для прогноза перед расчётом выпуска.",
                        )
                    recalled.set(prior)
                current.set(intent)
                record("parse", start)
                prompt = intent.prompt
                requested = intent.period
                notify(
                    f"Период запроса · {requested.label}"
                    if requested
                    else "Анализирую запрос…"
                )
                status = ReplyStatus()
                text = []
                # Обычный разговор можно показывать сразу. Результат аналитики
                # ждёт сверки периода, версии и ссылок.
                stream_text = not (
                    focus
                    or requested
                    or intent.actions
                    or intent.metrics
                    or intent.channels
                    or intent.article
                )
                async for part in stream_reply(
                    prompt, history, ChatSettings(), status=status, runtime=self.runtime
                ):
                    text.append(part)
                    if stream_text:
                        chunk(part)
                rendering = perf_counter()
                view = last_view(history[first:])
                issue = view
                if (
                    status.execution
                    and status.execution["completed"]
                    and view
                    and not view.run
                ):
                    view = next(
                        (
                            v
                            for msg in reversed(history[first:])
                            if (v := last_view([msg])) and v.run
                        ),
                        view,
                    )
                if (
                    requested
                    and view
                    and view.run
                    and view.run.status == "ready"
                    and not requested.matches(view.run.period)
                ):
                    raise PeriodIssue(
                        f"Нужен период {requested.label}. Полученная версия относится к другим датам, выводы не показаны."
                    )
                answer = assistant_message("".join(text), status, view)
                if status.execution:
                    answer.execution = status.execution
                    if (
                        "analyze_products" in status.execution["steps"]
                        and answer.owner_report_id
                        and "forecast" in intent.actions
                    ):
                        from src.reports.owners.focus import forecast_focus

                        answer.forecast_ref = forecast_focus(
                            history[first:], answer.owner_report_id
                        )
                if decision_usage:
                    usage = answer.model_usage or {}
                    answer.model_usage = {
                        k: usage.get(k, 0) + decision_usage.get(k, 0)
                        for k in usage.keys() | decision_usage.keys()
                    }
                if issue and issue.period_required:
                    answer.period_question_id = self.dialog.messages[-2]["id"]
                capture(answer, view, intent, focus, history, self.dialog.messages)
                parts = owner_parts(history[first:])
                from src.chat.dialogue import observed_steps
                from src.chat.evidence import trace, verify_steps

                await trace(self.runtime.settings, answer, parts)
                verify_steps(answer, parts, intent)
                checkpoint(
                    self.dialog.messages[:-1],
                    answer,
                    observed_steps(answer, intent),
                    view,
                    inherited=inherited,
                    previous=prior,
                    pending="object"
                    if issue
                    and issue.clarification_required
                    and not intent.drill
                    and intent.subject in ("forecast", "product")
                    and not issue.period_required
                    else None,
                )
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
                if (
                    answer.owner_report_id
                    and not answer.product_action
                    and "report" in intent.actions
                    and re.search("собери|подготовь|сформируй|pdf|пдф", prompt, re.I)
                    and not re.search("без (?:pdf|пдф)", prompt, re.I)
                ):
                    answer.attachment = True
                if intent.study_action:
                    answer.attachment = intent.delivery == "pdf" and bool(
                        getattr(answer, "selection", {}).get("study_id")
                    )
                if intent.delivery == "text":
                    answer.attachment = False
                if answer.owner_report_id:
                    notify("Готовлю показатели для чата…")
                    await illustrate(self.runtime.settings, answer, prompt, view)
                record("render", rendering)
                if not stream_text:
                    chunk(answer.content)
            if answer.attachment:
                with duration("pdf"):
                    await prepare_document(self.runtime.settings, answer, notify)
            self.dialog.history = history
        except Missing as exc:
            answer = Message(role="assistant", content=str(exc))
            checkpoint(
                self.dialog.messages[:-1],
                answer,
                exc.task,
                None,
                pending=exc.slot,
                inherited=inherited,
            )
        except PeriodIssue as exc:
            answer = Message(
                role="assistant",
                content=str(exc),
                period_question_id=previous["id"] if previous else None,
            )
            if prior and prior.pending and previous:
                answer.dialogue = prior.model_dump(mode="json")
        except asyncio.CancelledError:
            answer = Message(
                role="assistant",
                failed=True,
                interrupted=True,
                content="Выполнение отменено.",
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
            record("total", start)
            elapsed.reset(timer)
            selection.reset(row_token)
            current.reset(intent_token)
            recalled.reset(recall_token)
            turn_day.reset(day_token)
            builders.reset(charts_token)
            progress.reset(token)
        answer.timings_ms = times
        self.dialog.messages[-1] = answer.saved()
        await self.runtime.memory.save_conversation(self.dialog)
        return answer


def recover_interrupted(dialog):
    if dialog.messages and dialog.messages[-1].get("pending"):
        dialog.messages[-1] = Message(
            role="assistant",
            failed=True,
            content="Предыдущий запрос был прерван. Можно повторить.",
            interrupted=True,
        ).saved()
        return True
    return False
