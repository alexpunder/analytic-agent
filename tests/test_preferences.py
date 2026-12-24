import os

import pytest

from src.preferences.profile import Profile

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")


def test_protected_roundtrip_and_env_migration(tmp_path, monkeypatch):
    cfg = Profile(tmp_path)
    cfg.env.write_text(
        "# legacy\nPASSORD_1C=fixture\nOTHER=keep\nRASK_API_KEY=synthetic-key\n",
        encoding="utf-8",
    )
    cfg.save({"RASK_MODE": "live"}, migrate=True)
    assert b"synthetic-key" not in cfg.path.read_bytes()
    assert cfg.env.read_text() == "# legacy\nOTHER=keep\n"
    assert cfg.values()["ONEC_ODATA_PASSWORD"] == "fixture"
    monkeypatch.setattr(os, "environ", {})
    cfg.activate()
    assert os.environ["RASK_API_KEY"] == "synthetic-key"
    with pytest.raises(ValueError):
        cfg.save({"PATH": "bad"})


def test_failed_profile_save_keeps_previous(tmp_path, monkeypatch):
    cfg = Profile(tmp_path)
    cfg.save({"SMTP_API_KEY": "old"})
    cfg.env.write_text("SMTP_API_KEY=new")
    original = cfg.path.read_bytes()
    monkeypatch.setattr("src.preferences.profile.protect", lambda *a, **kw: b"{}")
    with pytest.raises(ValueError):
        cfg.save({"RASK_MODE": "disabled"}, migrate=True)
    assert (
        cfg.path.read_bytes() == original and cfg.env.read_text() == "SMTP_API_KEY=new"
    )


@pytest.mark.anyio
async def test_paid_check_is_explicit_and_bounded():
    import httpx2

    from src.preferences.checks import AI_WARNING, check_model

    seen = []

    def handler(request):
        seen.append(request)
        return httpx2.Response(429, json={"error": {"message": "secret"}})

    values = {
        "YANDEX_AISTUDIO_API_KEY": "fixture",
        "YANDEX_AISTUDIO_FOLDER_ID": "a" * 20,
    }
    assert await check_model(values) == AI_WARNING and not seen
    assert "лимиты" in await check_model(
        values, paid=True, transport=httpx2.MockTransport(handler)
    )
    assert len(seen) == 1 and seen[0].method == "POST"


@pytest.mark.anyio
async def test_onec_only_bounded_reads():
    import httpx

    from src.preferences.checks import check_onec

    seen = []

    def handler(request):
        assert request.method == "GET" and request.url.params["$top"] == "1"
        seen.append(request.url.path)
        return httpx.Response(200, json={"value": []})

    settings = {
        "ONEC_ODATA_WEB_URL": "https://example.test/base",
        "ONEC_ODATA_USERNAME": "abc",
        "ONEC_ODATA_PASSWORD": "abc",
    }
    assert "доступна" in await check_onec(
        settings, transport=httpx.MockTransport(handler)
    )
    assert len(set(seen)) == 4
    with pytest.raises(ValueError):
        await check_onec(
            settings | {"ONEC_ODATA_WEB_URL": "http://example.test/base"},
            transport=httpx.MockTransport(handler),
        )


@pytest.mark.anyio
async def test_marketplace_scope_has_no_seller_ids():
    import httpx

    from src.preferences.checks import check_rask

    def handler(request):
        assert request.method == "GET" and request.url.path.endswith("/sellers")
        return httpx.Response(
            200, json={"sellers": [{"foreignSellerId": "987", "marketplaceId": 2}]}
        )

    message = await check_rask(
        {"RASK_API_KEY": "fixture"}, transport=httpx.MockTransport(handler)
    )
    assert (
        "WB — доступен" in message
        and "Ozon — нет доступа" in message
        and "987" not in message
    )


def test_bad_workbook_never_replaces_input(tmp_path):
    from src.preferences.documents import install_document

    cfg = Profile(tmp_path)
    (tmp_path / "inputs").mkdir()
    path = tmp_path / "inputs" / "Табель.xlsx"
    path.write_bytes(b"previous")
    with pytest.raises(ValueError):
        install_document(cfg, "AGENT_OWNER_TIMESHEET_PATH", b"bad")
    assert path.read_bytes() == b"previous"


def test_smtp_check_does_not_send(monkeypatch):
    from unittest.mock import Mock

    from src.preferences.checks import check_smtp

    server = Mock()
    monkeypatch.setattr("src.reports.owners.smtp.smtplib.SMTP", lambda *a, **kw: server)
    values = {
        "SMTP_HOSTNAME": "test.local",
        "SMTP_SECURITY": "starttls",
        "SMTP_FROM": "x@test.local",
        "SMTP_LOGIN": "fixture",
        "SMTP_API_KEY": "fixture",
    }
    assert "не отправлялось" in check_smtp(values)
    server.starttls.assert_called_once()
    server.login.assert_called_once()
    server.mail.assert_not_called()
    server.data.assert_not_called()


def test_custom_schedule_without_credentials_in_command(tmp_path):
    import xml.etree.ElementTree as ET
    from datetime import datetime

    from src.preferences.schedule import (
        MOSCOW,
        plan_weekly_report,
        schedule_from,
        task_xml,
    )

    values = {
        "SVODKA_WEEKDAY": "2",
        "SVODKA_TIME": "11:10",
        "SMTP_RECIPIENT": "test@example.test",
    }
    xml = task_xml(tmp_path / "Мой & путь", values)
    ET.fromstring(xml)
    assert "Wednesday" in xml and "test@example" not in xml
    slot = plan_weekly_report(
        datetime(2026, 12, 23, 11, 11, tzinfo=MOSCOW), schedule_from(values)
    )
    assert slot.phase == "due" and str(slot.period.start) == "2026-12-14"
    assert schedule_from({}).ready_by.isoformat() == "12:00:00"


def test_setup_preserves_masked_fields(tmp_path, monkeypatch):
    from src.preferences.checks import RASK
    from src.preferences.profile import Profile
    from src.preferences.setup import DEFAULTS, overview, save_section

    monkeypatch.setattr(Profile, "activate", lambda self: None)
    monkeypatch.setattr("src.preferences.profile.protect", lambda data, **kw: data)
    profile = Profile(tmp_path)
    assert "Нужно заполнить" in overview(DEFAULTS).values()
    save_section(profile, RASK, {"RASK_API_KEY": "synthetic"})
    save_section(Profile(tmp_path), RASK, {"RASK_API_KEY": ""})
    assert Profile(tmp_path).values()["RASK_API_KEY"] == "synthetic"
    assert Profile(tmp_path).values()["RASK_MODE"] == "live"


def test_saved_password_cannot_follow_changed_address(tmp_path):
    from src.preferences.checks import ONEC
    from src.preferences.setup import values_for

    profile = Profile(tmp_path)
    profile.env.write_text("LINK_1C=https://old.local/\nPASSWORD_1C=demo\n")
    new = values_for(
        profile,
        ONEC,
        {"ONEC_ODATA_WEB_URL": "https://other.local/", "ONEC_ODATA_PASSWORD": ""},
    )
    assert new["ONEC_ODATA_PASSWORD"] == ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "message"),
    [
        (401, "ключ"),
        (403, "ключ"),
        (402, "баланс"),
        (429, "лимит"),
        (503, "недоступен"),
    ],
)
async def test_model_failure_codes(code, message):
    import httpx2

    from src.preferences.checks import check_model

    def handler(request):
        return httpx2.Response(code, json={"error": {"message": "private response"}})

    values = {
        "YANDEX_AISTUDIO_API_KEY": "fixture",
        "YANDEX_AISTUDIO_FOLDER_ID": "a" * 20,
    }
    actual = await check_model(
        values, paid=True, transport=httpx2.MockTransport(handler)
    )
    assert message in actual and "private" not in actual


@pytest.mark.anyio
async def test_sources_fail_independently():
    import httpx

    from src.preferences.checks import check_onec, check_rask

    values = {
        "ONEC_ODATA_WEB_URL": "https://example.test/base",
        "ONEC_ODATA_USERNAME": "demo",
        "ONEC_ODATA_PASSWORD": "demo",
        "RASK_API_KEY": "fixture",
    }

    def denied(request):
        assert request.method == "GET"
        return httpx.Response(403, text="private")

    assert "отклонён" in await check_onec(values, transport=httpx.MockTransport(denied))
    assert "отклонил" in await check_rask(values, transport=httpx.MockTransport(denied))

    def no_network(request):
        raise httpx.ConnectError("private")

    assert "сеть" in await check_rask(values, transport=httpx.MockTransport(no_network))


@pytest.mark.parametrize(
    "field", ["AGENT_OWNER_TIMESHEET_PATH", "AGENT_OWNER_COST_BOOK_PATH"]
)
def test_missing_and_corrupt_books(field, tmp_path):
    from src.preferences.documents import BOOKS, document_status, install_document

    profile = Profile(tmp_path)
    assert "не выбран" in document_status(profile, field)
    with pytest.raises(ValueError):
        install_document(profile, field, b"broken")
    assert not (tmp_path / "inputs" / BOOKS[field]).exists()
