"""Типовые задачи из общего каталога с явным запуском из формы."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import streamlit as st

from src.agent.runtime import AgentRuntime
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.reports.onec import RetailReportService
from src.reports.owners.constants import TIMEZONE, ScenarioId
from src.reports.owners.entrypoint import invoke_owner_report, weekly_request
from src.reports.owners.mock import load_fixture
from src.reports.owners.scenarios import (
    OwnerReportInvocation,
    RetailInvocation,
    RetailParameters,
    WBInvocation,
    WeeklyParameters,
    available_scenarios,
)
from src.ui.owner_reports import open_owner_report
from src.ui.reports import wb_report_service


def render_task_cards(runtime: AgentRuntime) -> None:
    """Показать доступные сценарии и создать один снимок при отправке формы."""
    scenarios = {s.id: s for s in available_scenarios(frozenset(runtime.tools.names))}
    with st.expander("Типовые задачи"):
        if not scenarios:
            st.caption("В текущей конфигурации типовые задачи недоступны.")
            return
        scenario = st.selectbox(
            "Задача",
            options=list(scenarios),
            format_func=lambda id_: scenarios[id_].title,
        )
        st.caption(scenarios[scenario].description)
        owner_id = runtime.settings.owner_id
        wb = WBSettings() if scenario == ScenarioId.WB_WEEKLY else None
        mode = wb.mode if wb is not None else "mock"
        st.caption(
            "Режим: демонстрация" if mode == "mock" else "Режим: рабочий кабинет WB"
        )
        today = datetime.now(ZoneInfo(TIMEZONE)).date()
        default = (
            load_fixture().anchor
            if mode == "mock"
            else today - timedelta(days=today.weekday() + 7)
        )
        with st.form(f"task-{scenario}"):
            week = st.date_input("Понедельник закрытой недели", value=default)
            yoy = st.checkbox("Сравнить с той же неделей прошлого года", value=True)
            submitted = st.form_submit_button("Сформировать отчёт")
        if not submitted:
            return
        if week is None:
            st.warning("Укажите понедельник завершённой недели.")
            return
        try:
            with st.spinner("Запускается сборка отчёта…"):
                if scenario == ScenarioId.OWNERS_WEEKLY:
                    request = weekly_request(
                        week_start=week, period=None, include_yoy=yoy
                    )
                    invocation = OwnerReportInvocation(
                        origin="task_card", parameters=request
                    )
                    run = asyncio.run(
                        invoke_owner_report(runtime.owner_reports, invocation)
                    )
                    open_owner_report(run.id)
                elif scenario == ScenarioId.WB_WEEKLY:
                    invocation = WBInvocation(
                        origin="task_card",
                        parameters=WeeklyParameters(week_start=week, include_yoy=yoy),
                    )
                    report = asyncio.run(
                        wb_report_service(wb, owner_id).create(
                            invocation.parameters.week_start,
                            include_yoy=invocation.parameters.include_yoy,
                        )
                    )
                    st.session_state["wb_open_report"] = report.report_id
                    st.session_state["requested_section"] = "Отчёты WB"
                else:
                    invocation = RetailInvocation(
                        origin="task_card",
                        parameters=RetailParameters(week_start=week, include_yoy=yoy),
                    )
                    service = RetailReportService(
                        RetailService(OneCSettings(), owner_id)
                    )
                    report = asyncio.run(
                        service.create(
                            invocation.parameters.week_start,
                            include_yoy=invocation.parameters.include_yoy,
                        )
                    )
                    st.session_state["onec_open_report"] = report.report_id
                    st.session_state["requested_section"] = "Отчёты 1С"
        except ValueError:
            st.warning(
                "Запуск недоступен. Проверьте период и состояние предыдущей сборки."
            )
        except Exception:
            st.error(
                "Не удалось запустить отчёт. Проверьте настройки и локальное хранилище."
            )
        else:
            st.rerun()
