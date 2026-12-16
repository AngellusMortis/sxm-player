import re

import pytest
from typer.testing import CliRunner

from sxm_player import __main__ as sxm_player_main

runner = CliRunner()


def _flat(output: str) -> str:
    # rich (used by typer to render error panels) wraps the message at the
    # terminal width and pads each line with box-drawing characters, so
    # asserted phrases can be split across panel lines; strip the panel art
    # and collapse the rest to single-spaced text before matching on it
    return re.sub(r"[─│╭╮╰╯\s]+", " ", output)


def _set_credentials(monkeypatch):
    # prompts would otherwise fire before the validation errors the CLI
    # tests assert on; a valid-looking env pair skips them without ever
    # reaching `main`'s body
    monkeypatch.setenv("SXM_USERNAME", "u")
    monkeypatch.setenv("SXM_PASSWORD", "p")


def test_help(app):
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "--port" in result.output
    assert "--region" in result.output
    assert "PLAYER_CLASS" in result.output


def test_main_entry_point(monkeypatch):
    # importing the module must register the console entry point without
    # executing the server; the `sxm-player` command dispatches through this wiring
    monkeypatch.setattr("sys.argv", ["sxm-player", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        sxm_player_main.start()

    assert excinfo.value.code == 0


def test_player_help(app, monkeypatch):
    # a PLAYER_CLASS contributes its own CLI options; `sxm-player
    # sxm_player.players.CLIPlayer --help` must show them
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["sxm_player.players.CLIPlayer", "--help"])

    assert result.exit_code == 0
    assert "--channel-id" in result.output
    assert "--filename" in result.output


def test_player_class_missing_module(app, monkeypatch):
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["sxm_player.no_such_module.Foo"])

    assert result.exit_code == 2
    assert "Invalid value for '[PLAYER_CLASS]'" in _flat(result.output)
    assert "is not a Python module" in _flat(result.output)


def test_player_class_unknown_name(app, monkeypatch):
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["Foo"])

    assert result.exit_code == 2
    assert "Foo does not exist in sxm_player.players" in _flat(result.output)


def test_player_class_not_a_class(app, monkeypatch):
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["sxm_player.command.BASE_PLAYER"])

    assert result.exit_code == 2
    assert "BASE_PLAYER is not a class" in _flat(result.output)


def test_player_class_not_a_player(app, monkeypatch):
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["sxm_player.command.ConfigCommandClass"])

    assert result.exit_code == 2
    assert "ConfigCommandClass does not inherit from" in _flat(result.output)
    assert "sxm_player.players.BasePlayer" in _flat(result.output)


def test_cli_player_requires_channel_id(app, monkeypatch):
    # CLIPlayer's params are appended only when the player class is selected;
    # a required option from that set must then abort startup with exit 2
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["sxm_player.players.CLIPlayer"])

    assert result.exit_code == 2
    assert "Missing option '--channel-id'" in result.output


def test_credential_prompts(app, monkeypatch):
    # with no credentials around, the CLI prompts for username and password
    # before validating the other options
    monkeypatch.setenv("SXM_REGION", "not-a-region")

    result = runner.invoke(app, input="myuser\nmypassword\n")

    assert result.exit_code == 2
    assert "Username" in result.output
    assert "--region" in result.output


def test_credentials_from_env_skip_prompts(app, monkeypatch):
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_REGION", "not-a-region")

    result = runner.invoke(app)

    assert result.exit_code == 2
    assert "--region" in result.output
    assert "Username" not in result.output


def test_config_file_feeds_options(app, monkeypatch, tmp_path):
    # options set in the config file are applied like defaults for the CLI
    # options; a bad value surfaces as the normal validation error
    _set_credentials(monkeypatch)

    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text('region = "not-a-region"\n')

    result = runner.invoke(app, ["-c", str(config_file)])

    assert result.exit_code == 2
    assert "--region" in result.output


def test_config_file_missing_is_usage_error(app, monkeypatch, tmp_path):
    # the config load happens before click validates `exists=True`, so a
    # missing file must surface as a usage error, not a raw traceback
    _set_credentials(monkeypatch)

    result = runner.invoke(app, ["-c", str(tmp_path / "missing.toml")])

    assert result.exit_code == 2
    assert "Invalid value for '-c' / '--config-file'" in _flat(result.output)
    assert "No such file or directory" in _flat(result.output)


def test_config_file_bad_toml_is_usage_error(app, monkeypatch, tmp_path):
    _set_credentials(monkeypatch)

    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text("region = [unclosed\n")

    result = runner.invoke(app, ["-c", str(config_file)])

    assert result.exit_code == 2
    assert "Invalid value for '-c' / '--config-file'" in _flat(result.output)
    assert "invalid TOML in config file" in _flat(result.output)


def test_player_class_from_envvar_registers_params(app, monkeypatch):
    # the player's own options must register when the class arrives via
    # SXM_PLAYER_CLASS rather than the positional argument
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_PLAYER_CLASS", "sxm_player.players.CLIPlayer")

    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "--channel-id" in result.output


def test_player_class_from_envvar_accepts_player_options(app, monkeypatch):
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_PLAYER_CLASS", "sxm_player.players.CLIPlayer")
    # a downstream validation error proves parsing got past --channel-id
    monkeypatch.setenv("SXM_REGION", "not-a-region")

    result = runner.invoke(app, ["--channel-id", "octane"])

    assert result.exit_code == 2
    assert "--region" in _flat(result.output)
    assert "No such option" not in _flat(result.output)


def test_player_class_from_config_file_registers_params(app, monkeypatch, tmp_path):
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_REGION", "not-a-region")

    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text('player_class = "sxm_player.players.CLIPlayer"\n')

    result = runner.invoke(app, ["-c", str(config_file), "--channel-id", "octane"])

    assert result.exit_code == 2
    assert "--region" in _flat(result.output)
    assert "No such option" not in _flat(result.output)
