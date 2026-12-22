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
from src.reports.production_plan import (
    ProductionPlanStore,
    read_calibration_history,
    review_flags,
    summarize_line,
    summarize_validation,
)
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
                    history = (
                        read_calibration_history(
                            settings.resolve_path(settings.production_history_path)
                        )
                        if settings.production_history_path
                        else None
                    )
                    saved = asyncio.run(
                        store.create(forecast, inputs, method, history=history)
                    )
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
    flags = review_flags(plan)
    if flags:
        st.warning("\n\n".join(flags))
    if saved.approved_at:
        st.success(f"План подтверждён локально {saved.approved_at:%d.%m.%Y %H:%M} UTC")
        if saved.review_note:
            st.caption(saved.review_note)
    else:
        with st.form("approve_production_plan"):
            note = st.text_input("Решение по предупреждениям", max_chars=500)
            if st.form_submit_button("Подтвердить версию плана"):
                try:
                    asyncio.run(store.approve(id_, note))
                except ValueError as exc:
                    st.warning(str(exc))
                else:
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
                        "Назначено на понедельник": _show(r.timing.arrivals_by_need)
                        if r.timing
                        else "—",
                        "Дефицит к началу недели": _show(r.timing.early_gap)
                        if r.timing
                        else "—",
                        "Приход позже срока": _show(r.timing.arrivals_later)
                        if r.timing
                        else "—",
                        "Дефицит на складе выпуска": _show(r.timing.target_gap)
                        if r.timing
                        else "—",
                        "Хватит не раньше": r.timing.available_on if r.timing else None,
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
        st.dataframe(
            [
                {
                    "Позиция": plan.items[key].label,
                    "Организация": str(loc.organization),
                    "Склад": loc.warehouse_label or str(loc.warehouse),
                    "Физически": _show(loc.physical),
                    "Открытые обязательства": _show(loc.protected),
                }
                for key, balance in plan.stock.items()
                for loc in balance.locations
            ],
            hide_index=True,
        )
    with st.expander("Сверка выпуска, источники и проверка прогноза"):
        st.markdown(summarize_validation(saved).text)
        if plan.control and plan.control.lines:
            st.dataframe(
                [
                    {
                        "Документ сборки": line.document,
                        "Изделие": plan.items[line.sku].label,
                        "Склад выпуска": str(line.location.warehouse),
                        "По документу": _show(line.document_units),
                        "По регистру": _show(line.register_units),
                    }
                    for line in plan.control.lines
                ],
                hide_index=True,
            )
        st.dataframe(
            [source.model_dump() for source in plan.source_audits], hide_index=True
        )
        if plan.forecast_checks:
            st.caption(
                "P95 рассчитан из прошлых ошибок отдельно по горизонту. Уилсон показывает ориентир при независимости недель. Временная зависимость может изменить фактическое покрытие."
            )
            st.dataframe(
                [
                    {
                        "Изделие": plan.items[check.sku].label,
                        "Неделя": check.week,
                        "Калибровка": check.calibration_weeks,
                        "Контроль": check.holdout_weeks,
                        "Попаданий": check.covered_weeks,
                        "Нижняя P95": _show(check.lower),
                        "Верхняя P95": _show(check.upper),
                        "Покрытие": _show(check.coverage),
                        "Уилсон 95%": f"{_show(check.wilson_lower)} … {_show(check.wilson_upper)}",
                        "Статус": {
                            "evaluated": "Оценено",
                            "insufficient_history": "Мало истории",
                            "coverage_below_target": "Покрытие ниже ориентира",
                        }[check.status],
                    }
                    for check in plan.forecast_checks
                ],
                hide_index=True,
            )
    with st.expander("Обоснование позиции"):
        detail = st.selectbox(
            "Позиция",
            [row.key for row in rows],
            format_func=lambda key: plan.items[key].label,
        )
        st.markdown(summarize_line(saved, detail, week).text)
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
