from streamlit.testing.v1 import AppTest

from src.preferences.profile import Profile


def test_working_workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "yandex")
    monkeypatch.setattr(Profile, "values", lambda self: {})
    app = AppTest.from_file("../src/main.py", default_timeout=18).run()
    assert not app.exception
    assert app.chat_input and not app.date_input and not app.radio

    def click(text):
        next(b for b in app.button if b.label == text).click().run()
        assert not app.exception

    click("Настроить подключения")
    assert app.text_input and all(x.type == "text_input" for x in app.text_input)
    click("Сводки")
    assert sum(b.label == "Получить отчёт" for b in app.button) == 4
    click("Новый диалог")
    assert app.chat_input
    app.session_state.dialog.messages.extend(
        [
            {"role": "user", "content": "Вопрос"},
            {
                "role": "assistant",
                "content": "Подтверждённый результат",
                "attachment": True,
                "document_name": "Документ.pdf",
            },
        ]
    )
    app.run().run()
    assert not app.exception and "work" not in app.session_state
    assert "Подтверждённый результат" in [x.value for x in app.markdown]
    click("Отправить")
    assert any(b.label == "Подтвердить отправку PDF" for b in app.button)
