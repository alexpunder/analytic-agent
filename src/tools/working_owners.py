"""Рабочий выпуск и чтение агрегатов отчёта для агента AI Studio."""

import sqlite3
from typing import Literal

from src.agent.runtime import AgentRuntime
from src.chat.events import progress
from src.integrations.marketplaces.rask_data import RaskError
from src.reports.owners.base import ID, Date
from src.reports.owners.comparison import (
    Base,
    Detail,
    compare_revenue_facts,
    deviation_facts,
)
from src.reports.owners.constants import SectionId
from src.reports.owners.discussion import TextFilter, snapshot_facts
from src.reports.owners.hybrid import hybrid_archive, working_report_service
from src.reports.owners.periods import Kind, Relative, report_request
from src.reports.owners.store import OwnerReportBusy
from src.reports.owners.summary import OwnerReportView, report_view
from src.skills.catalog import SkillContent, SkillInfo
from src.tools.products import Channel
from src.tools.registry import ToolRegistry


def working_chat_tools(
    runtime: AgentRuntime, focus: tuple[str, ...] = (), active_forecast=None
) -> ToolRegistry:
    """Подключить рабочие снимки, оставив произвольные записи памяти локальными."""
    registry = ToolRegistry()
    for tool in runtime.tools.definitions:
        if not tool.name.startswith(("get_production_plan", "get_demand_forecast")):
            continue
        registry.register(
            tool.function,
            sequential=tool.sequential,
            creates_local_snapshot=tool.creates_local_snapshot,
            idempotent=tool.idempotent,
            open_world=tool.open_world,
        )

    def list_skills() -> list[SkillInfo]:
        """Показать применимые в этом диалоге навыки без запуска источников."""
        return [
            s
            for s in runtime.skills.list()
            if set(s.required_tools) <= set(registry.names)
        ]

    def read_skill(name: str) -> SkillContent:
        """Прочитать порядок действий по имени из list_skills без выдачи новых прав."""
        content = runtime.skills.read(name)
        content.unavailable_tools = [
            t for t in content.info.required_tools if t not in registry.names
        ]
        return content

    registry.register(list_skills)
    registry.register(read_skill)

    def get_capabilities() -> dict[str, list[str]]:
        """Показать инструменты и навыки текущего диалога."""
        return {
            "tools": registry.names,
            "skills": [item.name for item in list_skills()],
        }

    registry.register(get_capabilities)
    register_working_owner_tools(registry, runtime, focus, active_forecast)
    return registry


def register_working_owner_tools(
    registry: ToolRegistry,
    runtime: AgentRuntime,
    focus: tuple[str, ...] = (),
    active_forecast=None,
) -> None:
    """Использовать архив текущего владельца и тот же сборщик, что и на экране."""
    app = runtime.settings
    archive = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)

    from src.chat.intents import current as request_scope
    from src.tools.calendar import PeriodIssue, register_calendar

    register_calendar(registry, archive)

    async def create_owner_report(
        week_start: Date | None = None,
        period: Relative | None = None,
        month_start: Date | None = None,
        calendar_kind: Kind | None = None,
        through: Date | None = None,
        include_yoy: bool = True,
        refresh: bool = False,
        section: SectionId | None = None,
        metric: TextFilter | None = None,
        dimension: TextFilter | None = None,
    ) -> OwnerReportView:
        """Найти отчёт за период или собрать из 1С и площадок с сохранением локальной версии.

        Для отчёта или вопроса за период. Задай одно из week_start, month_start, period.
        Результат может быть частичным. Не додумывай отсутствующие показатели.
        В готовом отчёте факты выбираются по ID через JSON {"fact_ids":[...]}.

        Args:
            week_start: Понедельник конкретной закрытой недели.
            period: last_closed для прошлого или current для текущего календарного периода по Москве.
            month_start: Начало календарного периода. Для полугодия 1 января или 1 июля, для года 1 января.
            calendar_kind: week (по умолчанию), month, half_year или year. Текущая неделя недоступна.
            through: Последний включаемый день календарного отчёта. По умолчанию
                последний доступный день периода.
            include_yoy: По умолчанию сравнивать с прошлым годом. Отключай только по явной просьбе.
            refresh: Только по прямой просьбе обновить. Повторно читает API и создаёт ревизию.
            section: Необязательный раздел отчёта.
            metric: Название или ключ показателя.
            dimension: Название канала, участка или товара.

        Returns:
            ID, статус запуска и ограниченное резюме из готовых показателей.
        """
        if (
            (week_start and month_start)
            or (week_start and calendar_kind not in (None, "week"))
            or (month_start and calendar_kind == "week")
        ):
            return OwnerReportView(notice="Укажите один период и его тип.")
        try:
            service = working_report_service(
                app, archive, database=runtime.memory.database
            )
            task = request_scope.get()
            if task and task.period:
                calendar_kind = task.period.kind
                week_start = task.period.start if calendar_kind == "week" else None
                month_start = task.period.start if calendar_kind != "week" else None
                through = task.period.end if calendar_kind != "week" else None
                period = None
            if task and "refresh" in task.actions:
                refresh = True
                if not task.period:
                    if not focus:
                        return OwnerReportView(
                            notice="Для обновления выберите отчёт или период.",
                            clarification_required=True,
                        )
                    week_start = month_start = period = through = None
            kind = calendar_kind or ("month" if month_start else "week")
            day = week_start or month_start
            if refresh and not day and not period and focus:
                current = await archive.status(focus[0])
                if current and current.period:
                    day = current.period.start
                    kind = getattr(current.period, "kind", "week")
                    through = current.period.end if kind != "week" else None
            request = report_request(
                kind,
                start=day if not period else None,
                period=period,
                through=through,
                available=service.onec.report_through if service.onec.enabled else None,
                include_yoy=include_yoy,
            )
            if (
                day
                and period
                and day
                != (
                    getattr(request, "week_start", None)
                    or getattr(request, "month_start", None)
                )
            ):
                return OwnerReportView(
                    notice="Дата начала не соответствует выбранному периоду."
                )
            if intent := request_scope.get():
                intent.check_request(request, refresh=refresh)
                if "open" in intent.actions:
                    return await get_owner_report(
                        section=section, metric=metric, dimension=dimension
                    )
            if not (
                service.onec.enabled or service.marketplace.rask_mode != "disabled"
            ):
                return OwnerReportView(
                    notice="Подключите источники в настройках приложения."
                )
            run = await service.resolve_owner_report(request, refresh=refresh)
        except PeriodIssue as exc:
            return OwnerReportView(notice=str(exc), clarification_required=True)
        except RaskError:
            return OwnerReportView(
                notice="РАСК недоступен. Проверьте подключение и доступ к кабинетам в настройках.",
                clarification_required=True,
            )
        except OwnerReportBusy:
            return OwnerReportView(
                notice="Сейчас собирается другой отчёт. Повторите запрос после завершения."
            )
        except (ValueError, sqlite3.Error, OSError):
            return OwnerReportView(
                notice="Проверьте даты отчёта и настройки источников."
            )
        if run.status == "ready" and (report := await archive.get(run.id)):
            return snapshot_facts(
                report,
                section
                or (SectionId.SUMMARY if not metric and not dimension else None),
                (metric or "").strip().casefold(),
                (dimension or "").strip().casefold(),
            )
        return report_view(run, None)

    async def get_owner_report(
        report_id: ID | None = None,
        selection: Literal["active", "previous", "latest"] = "active",
        section: SectionId | None = None,
        metric: TextFilter | None = None,
        dimension: TextFilter | None = None,
    ) -> OwnerReportView:
        """Прочитать готовый снимок владельца без запросов к источникам.

        Args:
            report_id: ID известной версии. Для обсуждения опусти.
            selection: active для этой беседы, previous для ранее обсуждавшейся версии,
                latest только для явного запроса последней сводки в архиве.
                Для новой даты вызови create_owner_report.
            section: Раздел, например summary для компании или retail для розницы.
            metric: Определение показателя или часть русской подписи.
            dimension: Название конкретного канала, участка или товара.

        Returns:
            ID, состояние и проверенные факты выбранного снимка.
        """
        intent = request_scope.get()
        if (
            intent
            and selection == "latest"
            and not any(
                k in intent.prompt.lower() for k in ("последн", "архив", "свеж")
            )
        ):
            selection = "active"
        if intent and intent.period:
            versions = await archive.recent_ready(all_versions=True)
            match = next(
                (
                    v
                    for v in versions
                    if intent.period.matches(v.period)
                    and (not report_id or v.id == report_id)
                ),
                None,
            )
            if not match:
                return OwnerReportView(
                    notice="Готовой версии за "
                    + intent.period.label
                    + " нет. Попросите собрать сводку."
                )
            report_id = match.id
        elif (
            intent
            and report_id
            and report_id not in focus
            and report_id not in intent.prompt
        ):
            return OwnerReportView(notice="Уточните версию в этом диалоге.")
        if report_id is None and selection != "latest":
            index = 1 if selection == "previous" else 0
            if len(focus) <= index:
                return OwnerReportView(notice="Уточните период сводки для обсуждения.")
            report_id = focus[index]
        if report_id is None:
            latest = await archive.recent_ready()
            if not latest:
                return OwnerReportView(
                    notice="В локальном архиве ещё нет готового рабочего отчёта."
                )
            report_id = latest[0].id
        progress.get()("Читаю показатели сохранённого отчёта…")
        run = await archive.status(report_id)
        if run is None:
            return OwnerReportView(notice="Отчёт с этим ID недоступен.")
        if run.status == "ready" and (report := await archive.get(report_id)):
            return snapshot_facts(
                report,
                section
                or (SectionId.SUMMARY if not metric and not dimension else None),
                (metric or "").strip().casefold(),
                (dimension or "").strip().casefold(),
            )
        return report_view(run, None)

    async def compare_revenue(
        baseline: Base = "previous",
        detail: Detail = "channels",
        channel: Channel | None = None,
        report_id: ID | None = None,
        reference_id: ID | None = None,
        kind: Kind = "week",
        start: Date | None = None,
        reference_start: Date | None = None,
        period: Relative | None = None,
    ) -> OwnerReportView:
        """Сравнить выручку в рублях и вклад каналов. За даты собирает недостающие версии.

        Для текущей беседы параметры дат опусти. Для двух названных периодов укажи
        kind, start и reference_start. Неполные базы и отсутствующие данные не нули.
        Вклад каналов ранжируется по модулю изменения в рублях. Без периода
        и активного отчёта вернётся period_required, запроси даты у пользователя.
        Может читать источники и сохранять недостающие версии в локальный архив.

        Args:
            detail: channels для вклада каналов, drivers для динамики канала, stores для сопоставимых магазинов с фильтром знака по вопросу или products для топа розницы и ИМ.
            channel: Код канала для drivers. Детализация доступна для previous и year_ago.
            baseline: previous для прошлого периода, year_ago год к году, selected для двух обсуждённых версий.
            report_id: Версия вместо начала периода. По умолчанию активная в чате.
            reference_id: Явная версия базы вместо reference_start.
            kind: Тип периода для обеих дат.
            start: Первый день периода по Москве включительно, YYYY-MM-DD. Для закрытой недели понедельник, конец — воскресенье включительно.
            reference_start: Начало сравниваемого периода.
            period: Относительный основной период вместо start.

        Returns:
            Версия и полнота в run, факты со ссылками, сопоставимый итог, исключения
            и изменения по каналам. При отсутствии общей базы или сбое — пояснение
            в notice. Сравнение не устанавливает причину изменения.
        """
        if (
            (report_id and (start or period))
            or (reference_id and reference_start)
            or (start and period)
        ):
            return OwnerReportView(
                notice="Укажите для каждого периода дату или версию."
            )

        intent = request_scope.get()
        if intent:
            if intent.period:
                start, kind, period, report_id = (
                    intent.period.start,
                    intent.period.kind,
                    None,
                    None,
                )
            elif focus:
                start, period, report_id = None, None, focus[0]
            elif report_id and report_id not in intent.prompt:
                return OwnerReportView(notice="Уточните период сводки.")
            if intent.reference:
                reference_start, reference_id = intent.reference.start, None
            elif (
                "верси" in intent.prompt.lower()
                and baseline == "selected"
                and len(focus) > 1
            ):
                reference_start, reference_id = None, focus[1]
            else:
                reference_start, reference_id, baseline = None, None, intent.baseline
            if intent.channel:
                channel = intent.channel
            if intent.baseline != "previous":
                baseline = intent.baseline

        async def resolve(ident, day, index, relative=None):
            if day or relative:
                service = working_report_service(
                    app, archive, database=runtime.memory.database
                )
                req = report_request(
                    kind,
                    start=day,
                    period=relative,
                    available=service.onec.report_through
                    if service.onec.enabled
                    else None,
                )
                if intent := request_scope.get():
                    intent.check_request(req, reference=bool(index))
                    if "open" in intent.actions:
                        span = intent.reference if index else intent.period
                        match = next(
                            (
                                v
                                for v in await archive.recent_ready(all_versions=True)
                                if span.matches(v.period)
                            ),
                            None,
                        )
                        return await archive.get(match.id) if match else None
                run = await service.resolve_owner_report(req)
                ident = run.id
            elif not ident and index < len(focus):
                ident = focus[index]
            return await archive.get(ident) if ident else None

        try:
            current = await resolve(report_id, start, 0, period)
            if not current:
                if not (report_id or start or period or focus):
                    return OwnerReportView(
                        notice="За какой период сравнить выручку? Например, за прошлую неделю или за июнь.",
                        clarification_required=True,
                        period_required=True,
                    )
                return OwnerReportView(
                    notice="Не удалось открыть выбранную сводку для сравнения. Проверьте период и доступность источников."
                )
            if reference_id or reference_start:
                baseline = "selected"
            base = (
                await resolve(reference_id, reference_start, 1)
                if baseline == "selected"
                else None
            )
            progress.get()("Проверяю сопоставимость периодов и каналов…")
            direction = None
            if intent:
                if intent.detail == "stores":
                    detail = "stores"
                elif (
                    intent.channel
                    and not intent.reference
                    and "почему" in intent.prompt.lower()
                ):
                    detail = "drivers"
                if detail == "stores" or (
                    "каки" in intent.prompt.lower()
                    and "вклад" not in intent.prompt.lower()
                ):
                    direction = intent.direction
            if detail != "channels":
                return deviation_facts(
                    current, baseline, detail, channel, direction=direction
                )
            return compare_revenue_facts(
                current,
                baseline,
                base,
                direction=direction,
                highlight=bool(intent and intent.channel_contribution),
            )
        except PeriodIssue as error:
            return OwnerReportView(notice=str(error), clarification_required=True)
        except RaskError:
            return OwnerReportView(
                notice="РАСК недоступен. Сравнение не выполнено. Проверьте подключение и доступ к кабинетам в настройках."
            )
        except (ValueError, sqlite3.Error, OSError):
            return OwnerReportView(
                notice="Не удалось получить сопоставимые отчёты. Проверьте периоды и подключение."
            )

    registry.register(
        compare_revenue, sequential=True, creates_local_snapshot=True, open_world=True
    )
    registry.register(
        create_owner_report,
        sequential=True,
        creates_local_snapshot=True,
        idempotent=False,
        open_world=True,
    )
    registry.register(get_owner_report)
    from src.tools.products import register_products

    register_products(
        registry,
        archive,
        active_report=focus[0] if focus else None,
        active_forecast=active_forecast,
        resolve=create_owner_report,
    )

    from src.tools.analysis import register_analysis

    register_analysis(
        registry, app, archive, focus, active_forecast, create_owner_report
    )
    if app.production_planning_enabled:
        from src.tools.working_plan import register_working_plan

        register_working_plan(
            registry, app, archive, focus[0] if focus else None, active_forecast
        )
