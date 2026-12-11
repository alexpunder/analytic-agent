"""Ручные команды используют только синтетический транспорт и свою область SQLite."""

import json

import pytest

from src.integrations.onec import __main__ as cli


def test_load_and_get_cli_do_not_print_source_preview(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "OneCSettings", lambda: settings)
    monkeypatch.setattr(
        "sys.argv",
        ["onec", "load", "--kind", "query", "--template-id", "numeric_probe_v1"],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 0
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["status"] == "complete" and result["mode"] == "mock"
    assert "preview" not in result and "123456789012345678.91" not in output
    settings.enabled = False
    monkeypatch.setattr("sys.argv", ["onec", "get", "--run-id", result["run_id"]])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == result["run_id"]


@pytest.mark.parametrize(
    "scenario,exit_code", [("forbidden", 1), ("truncated", 1), ("normal", 0)]
)
def test_cli_exit_codes(settings, monkeypatch, capsys, scenario, exit_code):
    settings.mock_scenario = scenario
    monkeypatch.setattr(cli, "OneCSettings", lambda: settings)
    monkeypatch.setattr(
        "sys.argv",
        ["onec", "load", "--kind", "query", "--template-id", "connection_probe_v1"],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == exit_code
    assert "private" not in capsys.readouterr().out


def test_cli_validation_does_not_echo_input(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "OneCSettings", lambda: settings)
    monkeypatch.setattr(
        "sys.argv",
        ["onec", "load", "--kind", "metadata_detail", "--filter", "SECRET INPUT"],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert "SECRET INPUT" not in capsys.readouterr().out
