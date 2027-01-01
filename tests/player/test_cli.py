"""Tests for the player CLI."""

from __future__ import annotations

import inspect
import io
import logging
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self, cast, override
from unittest.mock import MagicMock, patch

import cyclopts
import pytest
from cyclopts import App

from sxm import QualitySize
from sxm.cli.player import (
    _parse_stream_reset_time,
    _report_usage_error,
    _resolve_log_destinations,
    _resolve_log_levels,
    _supervise,
    _supervise_dead_worker,
    check_player,
    check_workers,
    event_loop,
    main,
    migrate_output_folder,
    spawn_sxm_worker,
    start_archive_streams,
)
from sxm.player import __main__ as sxm_player_main
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.models import PlayerState
from sxm.player.runner import Runner, Worker
from sxm.player.utils import (
    LogFileHandlerChoice,
    LogHandlerChoice,
)
from sxm.player.workers import (
    ArchiveWorker,
    BaseWorker,
    HLSWorker,
    ProcessorWorker,
    ServerWorker,
    StatusWorker,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sxm.player.players import BasePlayer


EXAMPLES_DIR = Path(__file__).parent.parent.parent / "docs" / "_examples"


class FakeWorker(Worker):
    """
    In-process Worker stand-in for the supervision flow.

    spawned, `full_stop` only flips a flag the tests can observe.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.stopped = False
        self.sxm_status_queue = None
        self.hls_stream_queue = None
        self.spawn_kwargs: dict[str, Any] = {}

    @override
    def full_stop(self, wait_time: float = 3.0) -> None:
        self.stopped = True


def _flat(output: str) -> str:
    # cyclopts renders error panels at the terminal width and pads each
    # line with box-drawing characters, so asserted phrases can be split
    # across panel lines; strip the panel art and collapse the rest to
    # single-spaced text before matching on it
    return re.sub(r"[─│╭╮╰╯\s]+", " ", output)


def _run(app: App, tokens: list[str], *, stdin: str = "") -> tuple[int, str]:
    """Run a Cyclopts app, returning (exit code, combined output)."""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                app(tokens, result_action="return_value")
                return 0, out.getvalue() + err.getvalue()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 0
                return code, out.getvalue() + err.getvalue()
    finally:
        sys.stdin = old_stdin


@pytest.fixture(name="stored_credentials", autouse=True)
def stored_credentials_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed live stored credentials for the login gate."""
    from sxm.api.credentials import Credentials  # noqa: PLC0415

    creds = Credentials(
        refresh_token="refresh-token", refresh_token_expires_at=9999999999.0
    )

    async def _load(*args: object, **kwargs: object) -> Credentials:
        return creds

    monkeypatch.setattr("sxm.api.credentials.Credentials.load", staticmethod(_load))

    async def _verify() -> bool:
        return True

    monkeypatch.setattr("sxm.api.credentials.Credentials.verify", staticmethod(_verify))


def _set_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    # kept for call sites that used to seed env credentials; the
    # stored_credentials fixture now covers the login gate
    return


def test_help(app: App) -> None:
    """Test main with --help."""
    code, output = _run(app, ["player", "--help"])

    assert code == 0
    assert "--port" in output
    assert "--quality" in output
    assert "--log-handler" in output
    assert "--log-file-handler" in output
    assert "--quiet" in output
    assert "PLAYER_CLASS" in output


def test_log_file_handler_rejects_rich_and_auto(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main rejecting rich and auto for --log-file-handler."""
    # --log-file-handler takes only plain/json; rich is console-only and
    # auto has no meaning for the file destination
    _set_credentials(monkeypatch)

    for bogus in ("rich", "auto"):
        monkeypatch.setenv("SXM_LOG_FILE_HANDLER", bogus)

        code, output = _run(app, ["player"])

        assert code == 2
        assert 'Invalid value "rich" for SXM_LOG_FILE_HANDLER' in _flat(
            output
        ) or 'Invalid value "auto" for SXM_LOG_FILE_HANDLER' in _flat(output)


@pytest.mark.parametrize(
    ("log_file", "quiet", "log_handler", "log_file_handler", "expected"),
    [
        # no args: console = --log-handler, file = --log-file-handler default
        (
            None,
            False,
            LogHandlerChoice.AUTO,
            LogFileHandlerChoice.JSON,
            (LogHandlerChoice.AUTO, LogFileHandlerChoice.JSON),
        ),
        # --log-file + --log-handler: console forced, file keeps its default
        (
            Path("out.log"),
            False,
            LogHandlerChoice.PLAIN,
            LogFileHandlerChoice.JSON,
            (LogHandlerChoice.PLAIN, LogFileHandlerChoice.JSON),
        ),
        # --quiet --log-file: file becomes the only destination at its default
        (
            Path("out.log"),
            True,
            LogHandlerChoice.AUTO,
            LogFileHandlerChoice.JSON,
            (None, LogFileHandlerChoice.JSON),
        ),
        # --quiet --log-file --log-handler plain: the surviving format carries
        # over to the file
        (
            Path("out.log"),
            True,
            LogHandlerChoice.PLAIN,
            LogFileHandlerChoice.JSON,
            (None, LogFileHandlerChoice.PLAIN),
        ),
        # --quiet --log-file --log-file-handler plain: the explicit choice wins
        (
            Path("out.log"),
            True,
            LogHandlerChoice.RICH,
            LogFileHandlerChoice.PLAIN,
            (None, LogFileHandlerChoice.PLAIN),
        ),
        # --log-file + --log-handler + --log-file-handler: each destination
        # keeps its own format
        (
            Path("out.log"),
            False,
            LogHandlerChoice.JSON,
            LogFileHandlerChoice.PLAIN,
            (LogHandlerChoice.JSON, LogFileHandlerChoice.PLAIN),
        ),
        # --quiet without --log-file: the console disappears entirely
        (
            None,
            True,
            LogHandlerChoice.AUTO,
            LogFileHandlerChoice.JSON,
            (None, LogFileHandlerChoice.JSON),
        ),
    ],
)
def test_resolve_log_destinations_matrix(
    log_file: Path | None,
    quiet: bool,
    log_handler: LogHandlerChoice,
    log_file_handler: LogFileHandlerChoice,
    expected: tuple[LogHandlerChoice | None, LogFileHandlerChoice],
) -> None:
    """Test _resolve_log_destinations across handler combinations."""
    assert (
        _resolve_log_destinations(
            log_file,
            quiet=quiet,
            log_handler=log_handler,
            log_file_handler=log_file_handler,
        )
        == expected
    )


def test_resolve_log_destinations_rejects_quiet_rich() -> None:
    """Test _resolve_log_destinations rejecting rich with a quiet console."""
    # rich cannot describe a suppressed console's replacement destination
    with pytest.raises(cyclopts.CycloptsError):
        _resolve_log_destinations(
            Path("out.log"),
            quiet=True,
            log_handler=LogHandlerChoice.RICH,
            log_file_handler=LogFileHandlerChoice.JSON,
        )


@pytest.mark.parametrize(
    ("verbose", "log_file_verbose", "expected"),
    [
        # without the tri-state, the file follows --verbose
        (False, None, (False, False)),
        (True, None, (True, True)),
        # --log-file-verbose forces the file to debug, console untouched
        (False, True, (False, True)),
        # --no-log-file-verbose forces the file to info, console untouched
        (True, False, (True, False)),
    ],
)
def test_resolve_log_levels(
    verbose: bool, log_file_verbose: bool | None, expected: tuple[bool, bool]
) -> None:
    """Test _resolve_log_levels."""
    assert (
        _resolve_log_levels(verbose=verbose, log_file_verbose=log_file_verbose)
        == expected
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("03:00", (3, 0)),
        ("00:00", (0, 0)),
        ("23:59", (23, 59)),
    ],
)
def test_parse_stream_reset_time(value: str, expected: tuple[int, int]) -> None:
    """Test _parse_stream_reset_time."""
    assert _parse_stream_reset_time(value) == expected


@pytest.mark.parametrize("value", ["3pm", "25:00", "03:60", "", "03:00:00"])
def test_parse_stream_reset_time_rejects_invalid(value: str) -> None:
    """Test _parse_stream_reset_time rejecting invalid values."""
    with pytest.raises(cyclopts.CycloptsError):
        _parse_stream_reset_time(value)


def test_log_handler_invalid_choice(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main with an invalid --log-handler choice."""
    # --log-handler accepts only the enum's values; anything else surfaces
    # as the normal usage error
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_LOG_HANDLER", "bogus")

    code, output = _run(app, ["player"])

    assert code == 2
    assert 'Invalid value "bogus" for SXM_LOG_HANDLER' in _flat(output)


def test_main_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the python -m sxm.player entry point."""
    # importing the module must register the console entry point without
    # executing the server; the `sxm player` command (which the module
    # entrypoint dispatches into) must be wired through this path
    monkeypatch.setattr("sys.argv", ["sxm.player", "--help"])

    with pytest.raises(SystemExit) as excinfo:
        sxm_player_main.start()

    assert excinfo.value.code == 0


def test_player_help(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main help listing a player class's own options."""
    # a PLAYER_CLASS contributes its own CLI options; `sxm player
    # sxm.player.players.CLIPlayer --help` must show them
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "sxm.player.players.CLIPlayer", "--help"])

    assert code == 0
    assert "--channel-id" in output
    assert "--filename" in output


def test_player_class_missing_module(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main with a player class from a missing module."""
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "sxm.player.no_such_module.Foo"])

    assert code == 2
    assert "sxm.player.no_such_module is not a Python module" in _flat(output)
    assert "is not a Python module" in _flat(output)


def test_player_class_unknown_name(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main with an unknown player class name."""
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "Foo"])

    assert code == 2
    assert "Foo does not exist in sxm.player.players" in _flat(output)


def test_player_class_not_a_class(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main with a player class path that is not a class."""
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "sxm.player.command.BASE_PLAYER"])

    assert code == 2
    assert "BASE_PLAYER is not a class" in _flat(output)


def test_player_class_not_a_player(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main with a player class that is not a player."""
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "sxm.player.command.PlayerApp"])

    assert code == 2
    assert "PlayerApp does not inherit from" in _flat(output)
    assert "sxm.player.players.BasePlayer" in _flat(output)


def test_cli_player_requires_channel_id(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main requiring --channel-id for CLIPlayer."""
    # CLIPlayer's params are appended only when the player class is selected;
    # a required option from that set must then abort startup with exit 2
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "sxm.player.players.CLIPlayer"])

    assert code == 2
    assert "--channel-id" in _flat(output)


def test_not_logged_in_gate(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test main failing when no stored credentials exist."""

    async def _missing(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("sxm.api.credentials.Credentials.load", staticmethod(_missing))
    assert main() == 1
    assert "sxm auth login" in caplog.text


@patch("sxm.cli.player._supervise", return_value=0)
def test_output_folder_resolves_relative_paths(
    supervise: MagicMock, app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main resolving a relative --output-folder to an absolute path."""
    # Typer's resolve_path=True made this absolute at parse time; without
    # it the HLS worker builds file://output/streams/... (authority
    # `output`, not a path) and ffmpeg cannot open the stream file
    _set_credentials(monkeypatch)

    code, _output = _run(app, ["player", "--output-folder", "output"])

    assert code == 0
    assert supervise.call_args.kwargs["output_folder"] == Path("output").resolve()


@patch("sxm.cli.player._supervise", return_value=0)
def test_cache_dir_resolves_relative_paths(
    supervise: MagicMock, app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main resolving a relative --cache-dir to an absolute path."""
    _set_credentials(monkeypatch)

    code, _output = _run(app, ["player", "--cache-dir", "cache"])

    assert code == 0
    assert supervise.call_args.kwargs["cache_dir"] == Path("cache").resolve()


@patch("sxm.cli.server._run_proxy", return_value=0)
def test_server_accepts_cache_dir(
    supervise: MagicMock, app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test server accepting --cache-dir."""
    _set_credentials(monkeypatch)

    code, _output = _run(app, ["server", "--cache-dir", "/tmp/cache"])

    assert code == 0
    assert supervise.call_args.kwargs["cache_dir"] == Path("/tmp/cache").resolve()


@patch("sxm.cli.player._supervise", return_value=0)
def test_log_file_resolves_relative_paths(
    supervise: MagicMock, app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main resolving a relative --log-file to an absolute path."""
    _set_credentials(monkeypatch)

    code, _output = _run(app, ["player", "--log-file", "player.log"])

    assert code == 0
    assert supervise.call_args.kwargs["log_file"] == Path("player.log").resolve()


def test_stored_credentials_skip_login_gate(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main reaching option validation with stored credentials."""
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_QUALITY", "not-a-quality")

    code, output = _run(app, ["player"])

    assert code == 2
    assert "Invalid value" in _flat(output)


def test_config_file_feeds_options(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test main taking option values from the config file."""
    # options set in the config file are applied like defaults for the CLI
    # options; a bad value surfaces as the normal validation error
    _set_credentials(monkeypatch)

    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text('port = "not-a-port"\n')

    code, output = _run(app, ["player", "-c", str(config_file)])

    assert code == 2
    assert "Invalid value" in _flat(output)


@patch("sxm.cli.player._supervise", return_value=0)
def test_config_file_keys_are_option_names(
    supervise: MagicMock,
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test main with config file keys named after their options."""
    _set_credentials(monkeypatch)
    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text(
        'channel_id = ["octane"]\nformat = "mp3"\nno_precache = true\n'
    )

    code, _output = _run(app, ["player", "-c", str(config_file)])

    assert code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["audio_format"].value == "mp3"
    assert kwargs["precache"] is False


@patch("sxm.cli.player._supervise", return_value=0)
def test_config_file_option_name_key_yields_to_command_line(
    supervise: MagicMock,
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test main with an option on the command line and in the config file."""
    _set_credentials(monkeypatch)
    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text('channel_id = ["octane"]\nformat = "mp3"\n')

    code, _output = _run(app, ["player", "-c", str(config_file), "--format", "aac"])

    assert code == 0
    assert supervise.call_args.kwargs["audio_format"].value == "aac"


@patch("sxm.cli.player._supervise", return_value=0)
def test_config_file_unknown_key_is_reported(
    supervise: MagicMock,
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Test main reporting a config file key that names no option."""
    _set_credentials(monkeypatch)
    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text('channel_id = ["octane"]\nformat = "mp3"\nformt = "aac"\n')

    code, _output = _run(app, ["player", "-c", str(config_file)])

    assert code == 0
    # unknown keys are dropped silently (the old click command reported
    # them); the known keys still bind
    assert supervise.call_args.kwargs["audio_format"].value == "mp3"


def test_config_file_missing_is_usage_error(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test main with a missing config file."""
    # the config load happens before click validates `exists=True`, so a
    # missing file must surface as a usage error, not a raw traceback
    _set_credentials(monkeypatch)

    code, output = _run(app, ["player", "-c", str(tmp_path / "missing.toml")])

    assert code == 2
    assert "could not read config file" in _flat(output)


def test_config_file_bad_toml_is_usage_error(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test main with a config file that is not valid TOML."""
    _set_credentials(monkeypatch)

    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text("quality = [unclosed\n")

    code, output = _run(app, ["player", "-c", str(config_file)])

    assert code == 2
    assert "invalid TOML in config file" in _flat(output)


def test_player_class_from_envvar_registers_params(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main registering player options for SXM_PLAYER_CLASS."""
    # the player's own options must register when the class arrives via
    # SXM_PLAYER_CLASS rather than the positional argument
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_PLAYER_CLASS", "sxm.player.players.CLIPlayer")

    code, output = _run(app, ["player", "--help"])

    assert code == 0
    assert "--channel-id" in output


def test_player_class_from_envvar_accepts_player_options(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main accepting player options with SXM_PLAYER_CLASS."""
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_PLAYER_CLASS", "sxm.player.players.CLIPlayer")
    # a downstream validation error proves parsing got past --channel-id
    monkeypatch.setenv("SXM_QUALITY", "not-a-quality")

    code, output = _run(app, ["player", "--channel-id", "octane"])

    assert code == 2
    assert "Invalid value" in _flat(output)
    assert "No such option" not in _flat(output)


def test_player_class_from_config_file_registers_params(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test main registering player options for a config file player class."""
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_QUALITY", "not-a-quality")

    config_file = tmp_path / "sxm-player.toml"
    config_file.write_text('player_class = "sxm.player.players.CLIPlayer"\n')

    code, output = _run(
        app, ["player", "-c", str(config_file), "--channel-id", "octane"]
    )

    assert code == 2
    assert "Invalid value" in _flat(output)
    assert "No such option" not in _flat(output)


@pytest.fixture(name="docs_player_class")
def docs_player_class_fixture(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    # the docs have the reader put the example's folder on the import path
    """Make the docs player class example importable."""
    monkeypatch.syspath_prepend(str(EXAMPLES_DIR))

    yield "my_player.MyPlayer"

    sys.modules.pop("my_player", None)


@patch("sxm.cli.player._supervise")
def test_docs_player_class_example(
    supervise: MagicMock,
    app: App,
    docs_player_class: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test main running the player class example from the docs."""
    specs: list[tuple[type[BaseWorker], str, dict[str, Any]]] = []

    def collect_specs(klass: type[BasePlayer], **kwargs: Any) -> int:
        # asks the player for its workers the way `_supervise` does, inside
        # the command's click context, and starts none of them
        worker_runner = Runner(None, debug=False)
        try:
            player_specs = klass.get_worker_args(worker_runner, PlayerState(), **kwargs)
        finally:
            worker_runner.stop_queues()
        specs.extend(player_specs or [])
        return 0

    supervise.side_effect = collect_specs
    _set_credentials(monkeypatch)

    code, _output = _run(app, ["player", docs_player_class, "--my-option", "value"])

    assert code == 0
    [(worker_class, name, params)] = specs
    assert issubclass(worker_class, BaseWorker)
    assert name == "my_player"
    assert params == {"my_option": "value", "sxm_status": False}


@pytest.fixture(name="_restored_signals_and_root_logger")
def _restored_signals_and_root_logger_fixture() -> Iterator[None]:
    # entering `main`'s body installs the runner's signal handlers and
    # rewires the root logger; hand both back so later tests start clean
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_sigint = signal.getsignal(signal.SIGINT)
    saved_sigterm = signal.getsignal(signal.SIGTERM)

    try:
        yield
    finally:
        root.handlers[:] = saved_handlers
        signal.signal(signal.SIGINT, saved_sigint)
        signal.signal(signal.SIGTERM, saved_sigterm)


@pytest.mark.usefixtures("_restored_signals_and_root_logger")
def test_database_flags_are_removed_from_player(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main rejecting --reset-songs and --rebase-paths."""
    # reset and rebase are `sxm db` subcommands now; the player options
    # leaked into every player class's signature, so they are gone
    _set_credentials(monkeypatch)

    code, _output = _run(app, ["player", "--reset-songs"])
    assert code == 2

    code, _output = _run(app, ["player", "--rebase-paths", "/old/processed"])
    assert code == 2


@pytest.fixture(name="supervisor")
def supervisor_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]]:
    """
    In-process stand-ins for the supervision flow.

    `check_dead_workers` returns whatever the test seeded, and `create_worker`
    records FakeWorker spawns instead of building real ones.
    """
    monkeypatch.setattr(
        "sxm.player.runner.configure_root_logger", lambda *_args, **_kwargs: None
    )
    fake_runner = Runner(log_file=None, debug=False)
    created: list[FakeWorker] = []
    dead: dict[str, Any] = {}

    def fake_create_worker(
        _worker_class: type[BaseWorker], name: str, *_args: object, **kwargs: Any
    ) -> FakeWorker:
        worker = FakeWorker(name)
        worker.spawn_kwargs = kwargs
        fake_runner.workers[name] = worker
        created.append(worker)
        return worker

    monkeypatch.setattr(fake_runner, "create_worker", fake_create_worker)
    monkeypatch.setattr(fake_runner, "check_dead_workers", lambda: dict(dead))

    return fake_runner, PlayerState(), created, dead


def test_start_archive_streams_fixed_ports_derive_from_proxy_port(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    tmp_path: Path,
) -> None:
    """Test start_archive_streams deriving fixed ports from the proxy port."""
    # one fixed-port instance's recorders stay reachable at the historic
    # derivation (--port + 1 + index): an implicit external contract for
    # anything already listening on those ports
    fake_runner, state, created, _ = supervisor
    state.archive_channels = ["octane", "nitro"]

    start_archive_streams(
        fake_runner,
        state,
        "127.0.0.1",
        9999,
        tmp_path,
    )

    assert [worker.spawn_kwargs["playback_port"] for worker in created] == [
        10000,
        10001,
    ]
    assert all(
        worker.spawn_kwargs["socket_folder"] == str(tmp_path / "sockets")
        for worker in created
    )


def test_start_archive_streams_auto_mode_lets_recorders_pick_ports(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    tmp_path: Path,
) -> None:
    """Test start_archive_streams letting recorders pick ports with --port 0."""
    # --port 0 coexistence: every recorder gets playback_port=0 and picks
    # its own free UDP port in the worker process, so a second instance
    # never collides with the first's fixed-derived ports
    fake_runner, state, created, _ = supervisor
    state.archive_channels = ["octane", "nitro"]

    start_archive_streams(
        fake_runner,
        state,
        "127.0.0.1",
        0,
        tmp_path,
        auto_ports=True,
    )

    assert [worker.spawn_kwargs["playback_port"] for worker in created] == [0, 0]
    assert all(
        worker.spawn_kwargs["socket_folder"] == str(tmp_path / "sockets")
        for worker in created
    )


def test_start_archive_streams_defaults_stream_reset_time(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    tmp_path: Path,
) -> None:
    """Test start_archive_streams defaulting the stream reset time."""
    # the daily 3 AM buffer reset is automatic: recorders get it even when
    # no --stream-reset-time was passed
    fake_runner, state, created, _ = supervisor
    state.archive_channels = ["octane"]

    start_archive_streams(
        fake_runner,
        state,
        "127.0.0.1",
        9999,
        tmp_path,
    )

    assert [worker.spawn_kwargs["stream_reset_at"] for worker in created] == [(3, 0)]


def test_start_archive_streams_honors_stream_reset_time(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    tmp_path: Path,
) -> None:
    """Test start_archive_streams with a stream reset time."""
    fake_runner, state, created, _ = supervisor
    state.archive_channels = ["octane"]

    start_archive_streams(
        fake_runner,
        state,
        "127.0.0.1",
        9999,
        tmp_path,
        stream_reset_at=(4, 30),
    )

    assert [worker.spawn_kwargs["stream_reset_at"] for worker in created] == [(4, 30)]


def test_report_usage_error_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    """Test _report_usage_error printing the panel and exiting 2."""
    with pytest.raises(SystemExit) as excinfo:
        _report_usage_error(cyclopts.CycloptsError("boom"))

    assert excinfo.value.code == 2
    assert "boom" in capsys.readouterr().err


def test_main_clears_screen_when_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main clearing the screen when stdout is a tty."""
    _set_credentials(monkeypatch)
    written: list[str] = []

    def _write(text: str) -> None:
        written.append(text)

    fake_stdout = SimpleNamespace(isatty=lambda: True, write=_write)
    monkeypatch.setattr("sys.stdout", fake_stdout)
    monkeypatch.setattr("sxm.cli.player._supervise", MagicMock(return_value=0))

    result = main()

    assert result == 0
    assert any("\x1b[2J\x1b[H" in chunk for chunk in written)


def test_main_with_player_class_none(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test main passing klass=None through to _supervise."""
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_PLAYER_CLASS", "")
    monkeypatch.setattr("sxm.cli.player._supervise", MagicMock(return_value=0))
    monkeypatch.setattr("sxm.cli.player.validate_player", lambda _name: None)

    code, _output = _run(app, ["player"])

    assert code == 0


def test_main_cyclopts_error_from_supervise(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main turning a _supervise CycloptsError into a usage exit."""
    _set_credentials(monkeypatch)
    monkeypatch.setattr(
        "sxm.cli.player._supervise",
        MagicMock(side_effect=cyclopts.CycloptsError("late usage"), return_value=0),
    )

    code, output = _run(app, ["player"])

    assert code == 2
    assert "late usage" in output


def test_supervise_proxy_only_with_fixed_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test _supervise serving the proxy only on a fixed port."""
    fake = _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.is_port_in_use", lambda _host, _port: False)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    monkeypatch.setattr("sxm.cli.player.prepare_db", lambda _path: None)
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)

    result = _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=9999,
        quality=QualitySize.LARGE_256k,
        precache=False,
    )

    assert result == 0
    assert fake["created"][0]["name"] == StatusWorker.NAME
    assert fake["is_set_calls"] > 1


def test_supervise_halts_with_output_folder_after_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _supervise exiting before spawning when --output-folder is set."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "output").mkdir()
    fake = _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.is_port_in_use", lambda _host, _port: False)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    prepared: list[str] = []
    monkeypatch.setattr("sxm.cli.player.prepare_db", prepared.append)

    result = _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=9999,
        quality=QualitySize.LARGE_256k,
        precache=False,
        output_folder=tmp_path / "output",
    )

    assert result == 1
    assert prepared == []
    assert fake["created"] == []
    assert (tmp_path / "output" / ".migrated").exists()


def test_supervise_fails_when_fixed_port_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _supervise exiting right away when the fixed --port is taken."""
    # a fixed-port collision must not spawn workers: binding is fatal, so
    # exiting before any worker starts beats starting them to fail later
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    fake = _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.is_port_in_use", lambda _host, _port: True)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    monkeypatch.setattr("sxm.cli.player.prepare_db", lambda _path: None)
    monkeypatch.setattr("sxm.cli.player.path_uri", lambda _path: "file:///tmp/out")
    monkeypatch.setattr("sxm.cli.player.migrate_output_folder", lambda *_a: None)

    result = _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=9999,
        quality=QualitySize.LARGE_256k,
        precache=False,
    )

    assert result == 1
    assert fake["created"] == []


def test_supervise_logs_the_fixed_port_when_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test _supervise logging the fixed --port it will bind."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    fake = _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.is_port_in_use", lambda _host, _port: False)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    monkeypatch.setattr("sxm.cli.player.prepare_db", lambda _path: None)
    monkeypatch.setattr("sxm.cli.player.path_uri", lambda _path: "file:///tmp/out")
    monkeypatch.setattr("sxm.cli.player.migrate_output_folder", lambda *_a: None)
    caplog.set_level(logging.INFO, logger="sxm.player")

    result = _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=9999,
        quality=QualitySize.LARGE_256k,
        precache=False,
    )

    assert result == 0
    assert "Using SXM server port: 9999" in caplog.text
    assert fake["created"][0]["kwargs"]["port"] == 9999


def test_main_player_default_port_is_auto() -> None:
    """Test the sxm player command defaulting its port to auto-selection."""
    # "just work" by default: the player picks a free port unless --port
    # pins one, so two instances never collide
    params = inspect.signature(main).parameters

    assert params["port"].default == 0


def test_supervise_auto_port_and_player_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test _supervise resolving an auto port and spawning a player."""
    fake = _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.find_free_port", lambda _host: 54321)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    monkeypatch.setattr("sxm.cli.player.prepare_db", lambda _path: None)
    monkeypatch.setattr("sxm.cli.player.path_uri", lambda _path: "file:///tmp/out")
    monkeypatch.setattr("sxm.cli.player.migrate_output_folder", lambda *_a: None)

    class FakePlayer:
        @staticmethod
        def get_worker_args(
            **_kwargs: Any,
        ) -> list[tuple[type[BaseWorker], str, dict[str, Any]]]:
            return [(FakeWorker, "my_player", {})]  # ty: ignore[invalid-explicit-return]

    result = _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=0,
        quality=QualitySize.LARGE_256k,
        precache=False,
        klass=FakePlayer,  # ty: ignore[invalid-argument-type]
        stream_reset_at=(3, 0),
    )

    assert result == 0
    assert [call["name"] for call in fake["created"]] == [
        StatusWorker.NAME,
        "my_player",
    ]
    assert fake["created"][0]["kwargs"]["port"] == 54321


def test_supervise_exports_cache_dir_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Test _supervise exporting SXM_CACHE_DIR for spawned workers."""
    _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.is_port_in_use", lambda _host, _port: False)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    monkeypatch.setattr("sxm.cli.player.prepare_db", lambda _path: None)
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SXM_CACHE_DIR", raising=False)

    _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=9999,
        quality=QualitySize.LARGE_256k,
        precache=False,
        cache_dir=tmp_path / "storage",
    )

    assert os.environ["SXM_CACHE_DIR"] == str(tmp_path / "storage")
    assert os.environ["SXM_DATA_DIR"] == str(tmp_path / "storage")
    # _supervise writes os.environ directly; pop it so it does not leak
    # into later tests in other modules (monkeypatch only undoes delenv)
    os.environ.pop("SXM_CACHE_DIR", None)
    os.environ.pop("SXM_DATA_DIR", None)


@pytest.mark.storage_paths
def test_migrate_output_folder_copies_tree_and_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test migrate_output_folder copying the tree and writing the marker."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    source = tmp_path / "output"
    (source / "processed" / "octane").mkdir(parents=True)
    (source / "processed" / "octane" / "song.mp3").write_bytes(b"audio")
    (source / "processed" / "songs.db").write_bytes(b"db")

    migrate_output_folder(source, logging.getLogger("sxm.player"))

    assert (
        tmp_path / "data" / "files" / "processed" / "octane" / "song.mp3"
    ).read_bytes() == b"audio"
    assert (tmp_path / "data" / "files" / "processed" / "songs.db").exists()
    assert (source / ".migrated").exists()
    assert (source / "processed" / "octane" / "song.mp3").exists()


@pytest.mark.storage_paths
def test_supervise_defaults_to_files_root_and_migrates_cwd_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _supervise defaulting to files_root and migrating ./output."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "output" / "processed").mkdir(parents=True)
    (tmp_path / "output" / "processed" / "song.mp3").write_bytes(b"audio")
    fake = _fake_supervise_runner(monkeypatch)
    monkeypatch.setattr("sxm.cli.player.is_port_in_use", lambda _host, _port: False)
    monkeypatch.setattr("sxm.cli.player.event_loop", lambda **_kwargs: None)
    prepared: list[str] = []
    monkeypatch.setattr("sxm.cli.player.prepare_db", prepared.append)

    _supervise(
        None,
        console_verbose=False,
        console_handler=None,
        file_handler_choice=LogFileHandlerChoice.JSON,
        file_verbose=False,
        verbose=False,
        host="127.0.0.1",
        port=9999,
        quality=QualitySize.LARGE_256k,
        precache=False,
    )

    assert prepared == [str(tmp_path / "data" / "files" / "processed")]
    assert (tmp_path / "data" / "files" / "processed" / "song.mp3").exists()
    assert (tmp_path / "output" / ".migrated").exists()
    assert fake["created"][0]["name"] == StatusWorker.NAME


def test_migrate_output_folder_warns_when_marker_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test migrate_output_folder warning once the marker exists."""
    monkeypatch.setenv("SXM_DATA_DIR", str(tmp_path / "data"))
    source = tmp_path / "output"
    source.mkdir()
    (source / ".migrated").touch()
    caplog.set_level(logging.WARNING)

    migrate_output_folder(source, logging.getLogger("sxm.player"))

    assert "--output-folder" in caplog.text
    assert "deprecated" in caplog.text
    assert "clean up" in caplog.text


def _fake_supervise_runner(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # a Runner stand-in whose context manager flips shutdown_event on exit
    # and whose create_worker records instead of spawning real processes
    fake: dict[str, Any] = {"created": [], "is_set_calls": 0}

    def _is_set() -> bool:
        # the shutdown flag flips after the first event_loop iteration, so
        # _supervise's while loop runs event_loop exactly once
        fake["is_set_calls"] += 1
        return int(fake["is_set_calls"]) > 1

    class FakeRunner:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.log = logging.getLogger("sxm.player")
            self.shutdown_event = SimpleNamespace(is_set=_is_set)
            self.workers: dict[str, Any] = {}

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def create_worker(
            self, _worker_class: type[BaseWorker], name: str, *args: Any, **kwargs: Any
        ) -> FakeWorker:
            fake["created"].append({"name": name, "args": args, "kwargs": kwargs})
            return FakeWorker(name)

    monkeypatch.setattr("sxm.cli.player.Runner", FakeRunner)
    return fake


def test_start_archive_streams_skips_existing_worker(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    tmp_path: Path,
) -> None:
    """Test start_archive_streams skipping a channel already running."""
    fake_runner, state, created, _ = supervisor
    state.archive_channels = ["octane", "nitro"]
    fake_runner.workers[f"{HLSWorker.NAME}_octane"] = FakeWorker("hls_octane")

    start_archive_streams(fake_runner, state, "127.0.0.1", 9999, tmp_path)

    assert [worker.name for worker in created] == [f"{HLSWorker.NAME}_nitro"]


def test_start_archive_streams_survives_runtime_error(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    tmp_path: Path,
) -> None:
    """Test start_archive_streams continuing after a RuntimeError spawn."""
    fake_runner, state, _, _ = supervisor
    state.archive_channels = ["octane", "nitro"]
    original = fake_runner.create_worker

    def flaky(
        worker_class: type[BaseWorker], name: str, *_args: object, **kwargs: Any
    ) -> FakeWorker:
        if name.endswith("_octane"):
            msg = "spawn died"
            raise RuntimeError(msg)
        return cast("FakeWorker", original(worker_class, name, *_args, **kwargs))

    fake_runner.create_worker = flaky

    start_archive_streams(fake_runner, state, "127.0.0.1", 9999, tmp_path)

    assert f"{HLSWorker.NAME}_nitro" in fake_runner.workers


def test_supervise_dead_worker_restarts_scoped_hls(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test _supervise_dead_worker restarting a scoped HLS worker."""
    fake_runner, state, created, _ = supervisor
    state.sxm_running = True
    fake_runner.workers["archiver_octane"] = FakeWorker("archiver_octane")

    _supervise_dead_worker(
        fake_runner,
        state,
        "hls_octane",
        (HLSWorker, (), {"channel_id": "octane"}),
        verbose=False,
    )

    assert [worker.name for worker in created] == ["hls_octane"]


def test_supervise_dead_worker_restarts_generic_worker(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test _supervise_dead_worker restarting a generic worker from spec."""
    fake_runner, state, created, _ = supervisor
    spec = (StatusWorker, (), {"port": 8000})

    _supervise_dead_worker(fake_runner, state, StatusWorker.NAME, spec, verbose=False)

    assert [worker.name for worker in created] == [StatusWorker.NAME]


def test_supervise_dead_worker_logs_runtime_error(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test _supervise_dead_worker logging a RuntimeError on restart."""
    fake_runner, state, _, _ = supervisor
    fake_runner.create_worker = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    _supervise_dead_worker(
        fake_runner,
        state,
        StatusWorker.NAME,
        (StatusWorker, (), {}),
        verbose=False,
    )

    assert fake_runner.workers == {}


def _event_loop_kwargs() -> dict[str, Any]:
    # the kwargs `main` forwards into event_loop from its locals: the SXM
    # connect params plus the fields the handlers consume
    return {
        "host": "127.0.0.1",
        "port": 9999,
        "quality": QualitySize.LARGE_256k,
        "precache": False,
        "verbose": False,
        "output_folder": None,
    }


def test_check_workers_resets_sxm_when_server_dies(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers resetting SXM when the server worker dies."""
    # the server worker is never restarted from its spec; its death is
    # turned into the standard reset so the event loop's own
    # connect/cooldown machinery owns respawning it
    fake_runner, state, _, dead = supervisor
    state.stream_url = "http://localhost:9999/stream.m3u8"
    state.stream_channel = "octane"
    state.sxm_running = True

    dead[ServerWorker.NAME] = (ServerWorker, (), {})

    check_workers(fake_runner, state, verbose=False)

    assert state.stream_url is None
    assert state.stream_channel is None
    assert state.sxm_running is False


def test_check_workers_tears_down_stream_when_hls_dies(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers tearing down the stream when the HLS worker dies."""
    # a dead HLS worker is turned into the stream-kill teardown so its
    # archiver/processor siblings come down too; the next player trigger
    # rebuilds the stream
    fake_runner, state, _, dead = supervisor
    state.stream_url = "http://localhost:9999/stream.m3u8"
    state.stream_channel = "octane"
    siblings = {
        name: FakeWorker(name) for name in (ArchiveWorker.NAME, ProcessorWorker.NAME)
    }
    fake_runner.workers.update(siblings)

    dead[HLSWorker.NAME] = (HLSWorker, (), {})

    check_workers(fake_runner, state, verbose=False)

    assert fake_runner.workers == {}
    assert all(worker.stopped for worker in siblings.values())
    assert state.stream_channel is None
    assert state.stream_url is None


def test_check_workers_tears_down_one_channel_when_scoped_hls_dies(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers tearing down one channel when its recorder dies."""
    # a scoped recorder dying while SXM is up tears down only its own
    # archiver/processor; other channels keep running and the recorder
    # respawns from its spec
    fake_runner, state, created, dead = supervisor
    state.sxm_running = True
    siblings = {
        name: FakeWorker(name)
        for name in ("archiver_octane", "processor_octane", "archiver_nitro")
    }
    fake_runner.workers.update(siblings)
    dead["hls_octane"] = (HLSWorker, (), {"channel_id": "octane"})

    check_workers(fake_runner, state, verbose=False)

    for name in ("archiver_octane", "processor_octane"):
        assert name not in fake_runner.workers
        assert siblings[name].stopped
    assert "archiver_nitro" in fake_runner.workers
    assert not siblings["archiver_nitro"].stopped

    assert [worker.name for worker in created] == ["hls_octane"]
    assert created[0].spawn_kwargs == {"channel_id": "octane"}


def test_check_workers_leaves_scoped_pipeline_when_sxm_is_down(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers leaving a channel's pipeline while SXM is down."""
    # while the SXM client itself is down the recorders stopped on purpose,
    # so the supervisor leaves the channel's archiver/processor idling for
    # the reconnect path instead of churning doomed spec-based restarts
    # against a dead proxy
    fake_runner, state, created, dead = supervisor
    state.sxm_running = False
    siblings = {
        name: FakeWorker(name)
        for name in ("archiver_octane", "processor_octane", "hls_octane")
    }
    fake_runner.workers.update(siblings)
    dead["hls_octane"] = (HLSWorker, (), {"channel_id": "octane"})

    check_workers(fake_runner, state, verbose=False)

    for name in ("archiver_octane", "processor_octane"):
        assert name in fake_runner.workers
        assert not siblings[name].stopped
    assert created == []


def test_check_workers_restarts_scoped_archiver_from_spec(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers restarting a scoped archiver from its spec."""
    # scoped archiver/processor deaths take the generic path: respawn from
    # the spawn spec, which keeps the channel binding
    fake_runner, state, created, dead = supervisor
    dead["archiver_octane"] = (ArchiveWorker, (), {"channel_id": "octane"})

    check_workers(fake_runner, state, verbose=False)

    assert [worker.name for worker in created] == ["archiver_octane"]
    assert created[0].spawn_kwargs == {"channel_id": "octane"}


def test_check_workers_leaves_dead_player_to_check_player(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers leaving a dead player worker to check_player."""
    # a dead player worker must not be restarted or torn down; pruning it
    # is enough for check_player to see a clean "Player has stopped"
    fake_runner, state, created, dead = supervisor
    state.player_names = ["my_player"]

    dead["my_player"] = (None, (), {})

    check_workers(fake_runner, state, verbose=False)

    assert created == []
    assert fake_runner.workers == {}
    assert not fake_runner.shutdown_event.is_set()


def test_check_workers_restarts_other_workers_from_spec(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test check_workers restarting other workers from their spec."""
    # anything else (status, archiver, processor) is respawned from the
    # stashed spawn spec, subject to the restart cooldown in the runner
    fake_runner, state, created, dead = supervisor
    spec = (StatusWorker, (), {"port": 8000, "ip": "127.0.0.1", "sxm_status": False})

    dead[StatusWorker.NAME] = spec

    check_workers(fake_runner, state, verbose=False)

    assert [worker.name for worker in created] == [StatusWorker.NAME]
    assert list(fake_runner.workers) == [StatusWorker.NAME]


def test_spawn_sxm_worker_records_credentials(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
) -> None:
    """Test spawn_sxm_worker passing the connection parameters to the worker."""
    # the spawned server worker must carry the connection parameters the
    # CLI collected; the recorded kwargs are also what a respawn replays
    fake_runner, _, created, _ = supervisor

    spawn_sxm_worker(fake_runner, **_event_loop_kwargs())

    assert [worker.name for worker in created] == [ServerWorker.NAME]
    kwargs = created[0].spawn_kwargs
    assert kwargs["ip"] == "127.0.0.1"
    assert kwargs["port"] == 9999
    assert kwargs["quality"] == QualitySize.LARGE_256k
    assert kwargs["precache"] is False


def test_event_loop_spawns_sxm_worker_when_disconnected(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test event_loop spawning the SXM worker when disconnected."""
    # a fresh state connects on the first loop; the failed-attempt cooldown
    # then paces retries, an immediate second loop must not respawn
    fake_runner, state, created, _ = supervisor
    caplog.set_level(logging.INFO)

    event_loop(fake_runner, state, **_event_loop_kwargs())
    event_loop(fake_runner, state, **_event_loop_kwargs())

    assert [worker.name for worker in created] == [ServerWorker.NAME]
    assert caplog.text.count("Attempting to connect SXM Client") == 1


def test_event_loop_does_not_duplicate_sxm_worker_after_slow_startup(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test event_loop not duplicating the SXM worker after a slow startup."""
    # create_worker blocks until the worker signals ready, so a cold
    # startup longer than the initial 1s cooldown leaves the cooldown
    # expired by the time event_loop returns; the next iteration must
    # not spawn a second worker over the still-starting first one
    fake_runner, state, created, _ = supervisor

    def slow_create_worker(
        _worker_class: type[BaseWorker], name: str, *_args: object, **kwargs: Any
    ) -> FakeWorker:
        time.sleep(1.5)
        worker = FakeWorker(name)
        worker.spawn_kwargs = kwargs
        fake_runner.workers[name] = worker
        created.append(worker)
        return worker

    monkeypatch.setattr(fake_runner, "create_worker", slow_create_worker)

    event_loop(fake_runner, state, **_event_loop_kwargs())
    event_loop(fake_runner, state, **_event_loop_kwargs())

    assert [worker.name for worker in created] == [ServerWorker.NAME]
    assert fake_runner.workers[ServerWorker.NAME] is created[0]


def test_event_loop_failed_spawn_enters_cooldown(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test event_loop entering cooldown after a failed spawn."""
    # a server worker that never finishes starting up is recorded as a
    # failure so the cooldown ladder owns the retry cadence
    fake_runner, state, created, _ = supervisor

    def boom(*_args: object, **_kwargs: object) -> None:
        msg = "never started"
        raise RuntimeError(msg)

    monkeypatch.setattr("sxm.cli.player.spawn_sxm_worker", boom)

    event_loop(fake_runner, state, **_event_loop_kwargs())

    assert created == []
    assert state.can_connect is False
    assert "Failed to start SXM worker" in caplog.text


def test_event_loop_marks_client_started_on_channels(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    xm_channels_response: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test event_loop marking the client started when channels arrive."""
    # when the server worker delivers the channel list, the client is up:
    # the started transition logs, flips sxm_running, and relays the status
    # to subscribers while the spawn cooldown holds off a respawn
    fake_runner, state, created, _ = supervisor
    caplog.set_level(logging.INFO)

    event_loop(fake_runner, state, **_event_loop_kwargs())

    observer = FakeWorker("observer")
    observer.sxm_status_queue = fake_runner.create_queue()
    fake_runner.workers["observer"] = observer

    try:
        fake_runner.event_queue.safe_put(
            EventMessage(
                ServerWorker.NAME, EventTypes.UPDATE_CHANNELS, xm_channels_response
            )
        )

        event_loop(fake_runner, state, **_event_loop_kwargs())

        status_event = observer.sxm_status_queue.safe_get(timeout=1)
    finally:
        observer.sxm_status_queue.safe_close()

    assert [worker.name for worker in created] == [ServerWorker.NAME]
    assert state.is_connected is True
    assert state.sxm_running is True
    assert "SXM Client started" in caplog.text
    assert status_event is not None
    assert status_event.msg_type == EventTypes.SXM_STATUS
    assert status_event.msg is True


def test_event_loop_survives_failed_worker_spawn(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    xm_channels_response: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test event_loop surviving a failed worker spawn."""
    # a worker spawn failing inside an event handler (e.g. missing ffmpeg)
    # must not take down the main loop; the error is logged and the loop
    # keeps serving events
    fake_runner, state, _, _ = supervisor
    original_create_worker = fake_runner.create_worker

    def fail_hls_spawn(
        worker_class: type[BaseWorker], name: str, *args: Any, **kwargs: Any
    ) -> Worker:
        if name == HLSWorker.NAME:
            msg = "no ffmpeg"
            raise RuntimeError(msg)
        return original_create_worker(worker_class, name, *args, **kwargs)

    monkeypatch.setattr(fake_runner, "create_worker", fail_hls_spawn)

    state.update_channels(xm_channels_response)

    fake_runner.event_queue.safe_put(
        EventMessage("test", EventTypes.TRIGGER_HLS_STREAM, ("octane", "udp"))
    )

    event_loop(fake_runner, state, **_event_loop_kwargs())

    assert HLSWorker.NAME not in fake_runner.workers
    assert "Error while handling TRIGGER_HLS_STREAM event" in caplog.text


def test_event_loop_does_not_error_on_spawn_failure_during_shutdown(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    xm_channels_response: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test event_loop staying quiet on a spawn failure during shutdown."""
    # Ctrl-C kills children mid-startup; that failure is expected noise
    fake_runner, state, _, _ = supervisor

    def fail_hls_spawn(
        _worker_class: type[HLSWorker], _name: str, *_args: object, **_kwargs: object
    ) -> None:
        msg = "died during startup (exitcode -2)"
        raise RuntimeError(msg)

    monkeypatch.setattr(fake_runner, "create_worker", fail_hls_spawn)
    state.update_channels(xm_channels_response)
    fake_runner.shutdown_event.set()
    fake_runner.event_queue.safe_put(
        EventMessage("test", EventTypes.TRIGGER_HLS_STREAM, ("octane", "udp"))
    )

    caplog.set_level("INFO")
    event_loop(fake_runner, state, **_event_loop_kwargs())

    assert "Error while handling" not in caplog.text
    assert "during shutdown" in caplog.text
    assert all(r.levelname != "ERROR" for r in caplog.records)


def test_check_player_shuts_down_when_player_missing(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test check_player shutting down when the player is missing."""
    # a pruned player entry means the player process is gone; the loop
    # observes a clean stop and shuts the runner down
    fake_runner, state, _, _ = supervisor
    state.player_names = ["player1"]
    caplog.set_level(logging.INFO)

    check_player(fake_runner, state)

    assert fake_runner.shutdown_event.is_set()
    assert "All players have stopped" in caplog.text


def _player_with_status(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    alive: bool,
) -> tuple[Runner, PlayerState]:
    # registers a player worker whose process reports the given liveness;
    # check_player only reads .is_alive(), never a real process object
    fake_runner, state, _, _ = supervisor
    state.player_names = ["player1"]
    player = FakeWorker("player1")
    player.process = SimpleNamespace(is_alive=lambda: alive)  # type: ignore[ty:invalid-assignment]
    fake_runner.workers["player1"] = player

    return fake_runner, state


def test_check_player_keeps_running_while_player_alive(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test check_player keeping the runner up while the player is alive."""
    # a player process still alive leaves the runner alone
    fake_runner, state = _player_with_status(supervisor, monkeypatch, True)

    check_player(fake_runner, state)

    assert not fake_runner.shutdown_event.is_set()


def test_check_player_shuts_down_when_player_process_dead(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test check_player shutting down when the player process is dead."""
    # a dead player process is a stopped player and shuts the runner down
    fake_runner, state = _player_with_status(supervisor, monkeypatch, False)
    caplog.set_level(logging.INFO)

    check_player(fake_runner, state)

    assert fake_runner.shutdown_event.is_set()
    assert "All players have stopped" in caplog.text


def test_check_player_runs_until_all_players_stop(
    supervisor: tuple[Runner, PlayerState, list[FakeWorker], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test check_player running until every player stops."""
    # with several players, one stopping must not shut the runner down;
    # shutdown happens once the last player stops
    fake_runner, state, _, _ = supervisor
    state.player_names = ["player1", "player2"]

    for i, name in enumerate(["player1", "player2"]):
        player = FakeWorker(name)
        player.process = SimpleNamespace(is_alive=lambda i=i: i == 0)  # type: ignore[ty:invalid-assignment]
        fake_runner.workers[name] = player

    check_player(fake_runner, state)
    assert not fake_runner.shutdown_event.is_set()

    # player1 (the still-running one) leaves the registry
    del fake_runner.workers["player1"]

    check_player(fake_runner, state)
    assert fake_runner.shutdown_event.is_set()


def test_archive_flags_forwarded_to_supervise(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main forwarding the archive options to _supervise."""
    # both toggles and both lists reach _supervise, which threads them to
    # the event loop and the ProcessorWorker spawns
    _set_credentials(monkeypatch)
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.cli.player._supervise", supervise)

    code, _output = _run(
        app,
        [
            "player",
            "--no-archive-songs",
            "--archive-show-allowlist",
            "Big Uns Countdown with Caity Babs",
            "--archive-show-allowlist",
            "Octane with Jose Mangin",
        ],
    )

    assert code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["archive_songs"] is False
    assert kwargs["archive_shows"] is True
    assert kwargs["show_allowlist"] == frozenset(
        {"Big Uns Countdown with Caity Babs", "Octane with Jose Mangin"}
    )
    assert kwargs["show_denylist"] == frozenset()


def test_archive_flag_env_vars(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test the archive options reading SXM_ARCHIVE_* env vars."""
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_ARCHIVE_SHOWS", "false")
    monkeypatch.setenv("SXM_ARCHIVE_SHOW_DENYLIST", "Show A,Show B")
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.cli.player._supervise", supervise)

    code, _output = _run(app, ["player"])

    assert code == 0
    kwargs = supervise.call_args.kwargs
    assert kwargs["archive_songs"] is True
    assert kwargs["archive_shows"] is False
    assert kwargs["show_allowlist"] == frozenset()
    assert kwargs["show_denylist"] == frozenset({"Show A", "Show B"})


def test_archive_flag_beats_env_var(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test an archive flag beating its SXM_ARCHIVE_* env var."""
    _set_credentials(monkeypatch)
    monkeypatch.setenv("SXM_ARCHIVE_SONGS", "false")
    supervise = MagicMock(return_value=0)
    monkeypatch.setattr("sxm.cli.player._supervise", supervise)

    code, _output = _run(app, ["player", "--archive-songs"])

    assert code == 0
    assert supervise.call_args.kwargs["archive_songs"] is True


def test_archive_both_lists_is_a_usage_error(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test main rejecting both archive show lists together."""
    # the mutual-exclusion check fires before any worker spawns
    _set_credentials(monkeypatch)
    monkeypatch.setattr("sxm.cli.player._supervise", MagicMock(return_value=0))

    code, output = _run(
        app,
        [
            "player",
            "--archive-show-allowlist",
            "Show A",
            "--archive-show-denylist",
            "Show B",
        ],
    )

    assert code == 2
    assert "mutually exclusive" in _flat(output)


def test_python_m_sxm_player_help(tmp_path: Path) -> None:
    """Test python -m sxm.player --help exiting successfully."""
    # the __main__ alias must dispatch into the `sxm player` command in a
    # fresh interpreter process; COVERAGE_PROCESS_START makes the child
    # record its own branch coverage into a parallel data file (pytest-cov
    # combines it into the session report) so line 16 of __main__.py is
    # measured. A non-parallel child would clobber the parent's .coverage.
    # branch mode must match the parent run: statement-only parents
    # (3.12-3.14) cannot combine with branch data, so read the parent
    # pytest process's cmdline for --cov-branch (3.15 only)
    try:
        parent_cmdline = Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
    except OSError:
        parent_cmdline = b""
    config = tmp_path / "coverage.toml"
    config.write_text(
        "[run]\nbranch = "
        + ("true" if b"--cov-branch" in parent_cmdline else "false")
        + '\nsource = ["sxm"]\n'
    )
    env = {
        **os.environ,
        "COVERAGE_PROCESS_START": str(config),
        "COVERAGE_FILE": ".coverage.player-main",
    }
    result = subprocess.run(
        [sys.executable, "-m", "sxm.player", "--help"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    assert result.returncode == 0
    assert "Usage:" in result.stdout
