"""Временное окно настроек рабочего профиля."""

import asyncio

import streamlit as st

from src.preferences.checks import AI, AI_WARNING, FIELDS, SMTP
from src.preferences.documents import DOCUMENTS, LABELS, document_status
from src.preferences.profile import Profile
from src.preferences.schedule import DAYS, schedule_status
from src.preferences.setup import (
    DEFAULTS,
    MASKED,
    SECTIONS,
    add_document,
    overview,
    probe,
    save_section,
    values_for,
)


@st.dialog("Настройки", width="large")
def preferences(initial=AI):
    try:
        profile = Profile()
        values = DEFAULTS | profile.values()
        st.caption(" · ".join(f"{k} — {v}" for k, v in overview(values).items()))
        section = st.selectbox(
            "Раздел настроек", SECTIONS, index=SECTIONS.index(initial)
        )
        inputs = {}
        if section == DOCUMENTS:
            field = st.selectbox("Документ", list(LABELS), format_func=LABELS.get)
            try:
                st.caption(document_status(profile, field))
            except Exception:
                st.warning("Проверьте выбранный документ.")
            upload = st.file_uploader(
                "Заменить после проверки", type=["xlsx", "json"], key=field
            )
            if upload and st.button("Проверить и сохранить"):
                st.success(add_document(profile, field, upload.getvalue()))
            return
        if section in FIELDS:
            for key, label in FIELDS[section].items():
                masked = key in MASKED
                inputs[key] = st.text_input(
                    label,
                    value="" if masked else values.get(key, ""),
                    type="password" if masked else "default",
                    placeholder="Сохранён" if masked and values.get(key) else "",
                )
            if section == AI:
                st.info(AI_WARNING)
            if section == SMTP:
                st.caption("Защита соединения — ssl или starttls")
            check = st.button(
                "Проверить платным запросом"
                if section == AI
                else "Проверить подключение"
            )
            send = (
                section == SMTP
                and st.checkbox("Разрешаю тестовое письмо получателю")
                and st.button("Отправить тестовое письмо")
            )
            if check or send:
                st.info(
                    asyncio.run(
                        probe(
                            section,
                            values_for(profile, section, inputs),
                            paid=check,
                            test_mail=send,
                        )
                    )
                )
        else:
            st.caption(schedule_status(profile.root, values))
            enabled = st.checkbox(
                "Выпускать еженедельный отчёт", values.get("SVODKA_SCHEDULE") == "true"
            )
            day = st.selectbox("День", DAYS, index=int(values["SVODKA_WEEKDAY"]))
            clock = st.text_input("Время МСК", values["SVODKA_TIME"])
            auto = st.checkbox(
                "Отправлять на адрес по умолчанию",
                values.get("SVODKA_AUTO_SEND") == "true",
                disabled=not enabled,
            )
            inputs = {
                "SVODKA_SCHEDULE": str(enabled).lower(),
                "SVODKA_WEEKDAY": str(DAYS.index(day)),
                "SVODKA_TIME": clock,
                "SVODKA_AUTO_SEND": str(auto).lower(),
            }
        if st.button("Сохранить настройки", type="primary"):
            save_section(profile, section, inputs)
            st.success("Настройки сохранены.")
    except Exception:
        st.error("Проверьте поля и доступ к выбранному разделу.")
