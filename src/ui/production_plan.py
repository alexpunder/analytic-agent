"""Рабочий экран локальных версий плана производства и закупок."""

import asyncio
import sqlite3
from decimal import Decimal, InvalidOperation

import streamlit as st

from src.analytics.demand_forecast import METHODS, DemandForecast
from src.analytics.production_plan import Adjustment
from src.core.config import AppSettings
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_planning import (
    PlanningProfile,
    capture_planning_inputs,
    forecast_from_onec,
)
from src.reports.demand_forecast import METHOD_LABELS, read_forecast_snapshot
from src.reports.production_plan import ProductionPlanStore
from src.storage.sqlite import SQLiteDatabase

PAGE = "Выпуск и закупки"


def _show(value):
    return "—" if value is None else format(value, "f")


def render_production_plan(settings: AppSettings) -> None:
    st.title(PAGE)
    store = ProductionPlanStore(
        SQLiteDatabase(settings.resolve_path(settings.production_plan_db_path)),
        settings.owner_id,
    )
    if settings.production_profile_path:
        with st.form("create_production_plan"):
            method = st.selectbox(
                "Метод прогноза",
                METHODS,
                index=1,
                format_func=METHOD_LABELS.__getitem__,
            )
            weeks = st.number_input(
                "Горизонт, недель", min_value=1, max_value=12, value=4
            )
            collect = st.form_submit_button("Собрать проект из 1С")
        if collect:
            try:
                profile = PlanningProfile.model_validate_json(
                    settings.resolve_path(settings.production_profile_path).read_bytes()
                )
                with st.spinner("Читаем остатки, спецификации и открытые заказы…"):
                    odata = ODataSettings()
                    if settings.demand_forecast_path and (
                        not profile.demand_items or method == "seasonal_naive"
                    ):
                        forecast = read_forecast_snapshot(
                            settings.resolve_path(settings.demand_forecast_path)
                        )
                    else:
                        forecast = asyncio.run(
                            forecast_from_onec(odata, profile, method, int(weeks))
                        )
                    if not isinstance(forecast, DemandForecast):
                        raise ValueError("Для плана нужен одиночный рабочий прогноз")
                    inputs = asyncio.run(
                        capture_planning_inputs(odata, forecast, method, profile)
                    )
                    saved = asyncio.run(store.create(forecast, inputs, method))
            except ODataIssue as exc:
                st.warning(f"Источники плана недоступны ({exc.code}).")
            except (OSError, sqlite3.Error, ValueError):
                st.warning("Проверьте конфигурацию плана и сохранённый прогноз.")
            else:
                st.session_state["open_production_plan"] = saved.plan.id
                st.rerun()
    choices = {saved.plan.id: saved for saved in asyncio.run(store.recent())}
    if not choices:
        st.info("Сохранённых планов пока нет.")
        return
    target = st.session_state.pop("open_production_plan", None)
    if target in choices:
        st.session_state["production_plan_archive"] = target
    id_ = st.selectbox(
        "Версия плана",
        list(choices),
        format_func=lambda key: (
            f"{choices[key].created_at:%d.%m.%Y %H:%M} · {key[:10]}"
        ),
        key="production_plan_archive",
    )
    saved = choices[id_]
    plan = saved.plan
    st.caption(
        f"Остатки на {plan.stock_at:%d.%m.%Y} · считано {plan.observed_at:%d.%m.%Y %H:%M} UTC · {METHOD_LABELS[plan.method]}"
    )
    st.code(plan.id, language=None)
    if saved.approved_at:
        st.success(f"План подтверждён локально {saved.approved_at:%d.%m.%Y %H:%M} UTC")
    elif st.button("Подтвердить версию плана"):
        asyncio.run(store.approve(id_))
        st.rerun()
    dates = sorted({row.week for row in plan.rows})
    week = st.selectbox("Неделя", dates, format_func=lambda day: f"{day:%d.%m.%Y}")
    rows = [r for r in plan.rows if r.week == week]
    for role, name in (("manufacture", "Выпуск"), ("purchase", "Сырьё и упаковка")):
        with st.expander(name, expanded=True):
            st.dataframe(
                [
                    {
                        "Позиция": plan.items[r.key].label,
                        "Ед.": plan.items[r.key].unit,
                        "Потребность": _show(r.demand),
                        "Доступно к началу": _show(r.opening),
                        "Подтверждённый приход": _show(r.receipts),
                        "Дефицит": _show(r.shortage),
                        "Плановое количество": _show(r.quantity),
                        "Заказать к": _show(r.order_by),
                        "Условный остаток": _show(r.expected_end),
                        "Ограничения": "; ".join(r.issues),
                    }
                    for r in rows
                    if r.role == role
                ],
                hide_index=True,
            )
    with st.expander("Потребность по спецификациям"):
        st.dataframe(
            [
                {
                    "Материал": plan.items[r.key].label,
                    "Изделие": plan.items[source.parent].label,
                    "Нужно": _show(source.quantity),
                    "Версия спецификации": source.recipe_id,
                }
                for r in rows
                for source in r.requirements
            ],
            hide_index=True,
        )
    with st.expander("Исходные остатки и ограничения"):
        for issue in plan.issues:
            st.caption(issue)
        st.dataframe(
            [
                {
                    "Позиция": plan.items[key].label,
                    "Физический остаток": _show(balance.physical),
                    "Открытая потребность": _show(balance.protected),
                }
                for key, balance in plan.stock.items()
            ],
            hide_index=True,
        )
    with st.form("revise_production_plan"):
        sku = st.selectbox(
            "Изделие для корректировки спроса",
            plan.forecast_skus,
            format_func=lambda key: plan.items[key].label,
        )
        delta = st.text_input("Изменение спроса, шт.", value="0")
        reason = st.text_input("Причина", max_chars=500)
        if st.form_submit_button("Сохранить новую версию"):
            try:
                revised = asyncio.run(
                    store.revise(
                        id_,
                        Adjustment(
                            key=sku,
                            week=week,
                            demand_delta=Decimal(delta),
                            reason=reason,
                        ),
                    )
                )
            except (InvalidOperation, ValueError):
                st.warning("Укажите числовую корректировку и причину.")
            else:
                st.session_state["open_production_plan"] = revised.plan.id
                st.rerun()
