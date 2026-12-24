"""Обновление локальной конфигурации после установки MSI."""

import pytest
from dotenv import dotenv_values

from deploy.windows.activate_live import activate


def test_upgrade_only_after_install_and_for_same_user(tmp_path):
    installation = tmp_path / "app"
    installation.mkdir()
    original = "ONEC_ODATA_WEB_URL=https://example.test/\nONEC_ODATA_USERNAME=user\nSMTP_LOGIN=previous\nRASK_MODE=workbook\n"
    env = installation / ".env"
    env.write_text(original, encoding="utf-8")
    config = tmp_path / ".env"
    config.write_text(
        "ONEC_ODATA_ARCHIVE_2025=true\nONEC_ODATA_REPORT_FROM=2025-01-01\nRASK_MODE=live\nRASK_API_KEY=fixture\nLINK_1C=https://example.test/\nLOGIN_1C=user\nSMTP_LOGIN=new\nOTHER=private\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        activate(tmp_path, installation)
    assert env.read_text() == original
    marker = installation / "lib/src/integrations/marketplaces/rask_live.pyc"
    marker.parent.mkdir(parents=True)
    marker.touch()
    env.write_text(original.replace("=user", "=other"), encoding="utf-8")
    with pytest.raises(ValueError):
        activate(tmp_path, installation)
    env.write_text(original, encoding="utf-8")
    for _ in range(2):
        activate(tmp_path, installation)
    values = dotenv_values(env)
    assert values["RASK_MODE"] == "live" and values["RASK_API_KEY"] == "fixture"
    assert values["ONEC_ODATA_ARCHIVE_2025"] == "true"
    assert values["ONEC_ODATA_REPORT_FROM"] == "2025-01-01"
    assert values["SMTP_LOGIN"] == "previous" and "OTHER" not in values
    env.write_text(original + "RASK_API_KEY=custom\n", encoding="utf-8")
    with pytest.raises(ValueError):
        activate(tmp_path, installation)
    assert dotenv_values(env)["RASK_API_KEY"] == "custom"


def test_sync_pilot_dates_does_not_replace_changed_prices(tmp_path):
    import json

    from deploy.windows.activate_live import sync_pilot_dates

    local = tmp_path / "inputs/owner-cost-profile.json"
    installed = tmp_path / "app/inputs/owner-cost-profile.json"
    for path in (local, installed):
        path.parent.mkdir(parents=True)
    profile = {"valid_from": "2026-11-01", "pilot_through": "2026-12-20", "links": []}
    local.write_text(json.dumps(profile | {"pilot_through": "2026-12-31"}))
    installed.write_text(json.dumps(profile | {"links": [1]}))
    sync_pilot_dates(tmp_path, tmp_path / "app")
    assert json.loads(installed.read_text())["pilot_through"] == "2026-12-20"
    installed.write_text(json.dumps(profile))
    sync_pilot_dates(tmp_path, tmp_path / "app")
    assert json.loads(installed.read_text())["pilot_through"] == "2026-12-31"
