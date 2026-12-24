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
