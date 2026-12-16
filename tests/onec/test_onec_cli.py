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


def test_profile_cli_build_get_check_offline(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "OneCSettings", lambda: settings)

    def invoke(*args, expected=0):
        monkeypatch.setattr("sys.argv", ["onec", *args])
        with pytest.raises(SystemExit) as error:
            cli.main()
        assert error.value.code == expected
        return json.loads(capsys.readouterr().out)

    source = invoke(
        "load",
        "--kind",
        "metadata_detail",
        "--filter",
        "Документ.АА_ТестовыеЧеки",
        expected=1,
    )
    settings.enabled = False
    result = invoke("profile-build", "--run-id", source["run_id"])
    assert result["status"] == "synthetic"
    assert "objects" not in result and "spec" not in result
    profile = invoke("profile-get", "--profile-id", result["profile_id"])
    assert profile["objects"][0]["source_run_id"] == source["run_id"]
    checked = invoke(
        "profile-check",
        "--profile-id",
        result["profile_id"],
        "--run-id",
        source["run_id"],
    )
    assert checked["status"] == "compatible_snapshot"
    assert not checked["business_verified"] and not checked["context_checked"]


@pytest.mark.parametrize("content", ["not-json", '{"token":"SECRET"}', "x" * 256001])
def test_profile_cli_safe_spec_errors(settings, monkeypatch, capsys, tmp_path, content):
    monkeypatch.setattr(cli, "OneCSettings", lambda: settings)
    path = tmp_path / "spec.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["onec", "profile-build", "--run-id", "unknown", "--spec-file", str(path)],
    )
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    output = capsys.readouterr().out
    assert "SECRET" not in output and str(path) not in output
