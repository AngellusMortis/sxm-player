"""
Live end-to-end pipeline checks (opt-in; hits the real SXM API).

Opt in with `./.bin/test.sh --e2e` (or `SXM_E2E=1`); each check spawns a
real `sxm player` subprocess with real credentials (~15s per test), so the
suite stays fast and offline by default. The checks assert the observable
behavior of the recording pipeline: the HLS recorders grow their rolling
stream buffers, the proxy tracks external clients, archiver/processor
workers fan out per channel, and a SIGTERM brings the whole process tree
down without orphaning ffmpeg.

The full-pipeline check (`SXM_E2E_FULL_PIPELINE=1`, on top of the opt-in)
additionally waits for the first ten-minute archive chunk, verifies it with
ffprobe, and drives the real processor against the real recording to splice
and catalog a song deterministically.

Skipped unless SXM credentials are available (environment or the repo's
`.env`; the values themselves never enter pytest's fixture display).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import timedelta
from multiprocessing import Event
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import psutil
import pytest

from sxm.player.db import init_db
from sxm.player.event_queue import Queue
from sxm.player.models import DBSong
from sxm.player.utils import (
    CUT_PADDING,
    CUT_TAIL_PADDING,
    from_fs_datetime,
)
from sxm.player.workers.processor import ProcessorWorker
from tests.player.test_metronome_baseline import E2E_PROFILE, _find_credentials

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

# budgets tuned from live runs: channel catalog fetch plus first HLS
# segment delivery land well inside these windows
CONNECT_TIMEOUT = 120.0
GROWTH_TIMEOUT = 120.0
SHUTDOWN_TIMEOUT = 30.0
GROWTH_MIN_BYTES = 200_000
FULL_PIPELINE_TIMEOUT = 15 * 60.0
LOG_TAIL_LINES = 40

# the splice window the full-pipeline check drives through the processor:
# a cut anchored 60s into the chunk leaves room for the metadata lead plus
# the 20s head pad / 60s tail pad and keeps the window far from the edges
SYNTHETIC_CUT_OFFSET = 60
SYNTHETIC_CUT_MS = 120_000

pytestmark = [
    pytest.mark.live,
    pytest.mark.timeout(0),
    pytest.mark.skipif(
        os.environ.get("SXM_E2E") != "1",
        reason="opt-in: run with ./.bin/test.sh --e2e (hits the real SXM API)",
    ),
    pytest.mark.usefixtures("live_credentials"),
]


# The live pipeline needs real credentials from the environment or the
# repo's `.env`, so shadow the conftest scrub for this module only.
@pytest.fixture(name="clean_sxm_env", autouse=True)
def clean_sxm_env_fixture() -> None:
    """Shadow the hermetic scrub: live pipeline reads the real store."""
    return


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _PlayerRun:
    """One running `sxm player` subprocess plus its combined log file."""

    def __init__(self, args: list[Any], output_folder: Path) -> None:
        creds = _find_credentials()
        assert creds, "credentials vanished after module import"

        self.output_folder = Path(output_folder)
        self.log_path = self.output_folder.parent / "player.log"

        env = os.environ.copy()
        # the e2e store holds the test credentials; the player subprocess
        # reads them through this profile, never the default auth store
        env["SXM_PROFILE"] = E2E_PROFILE

        # the handle lives as long as the child's stdout; every read reopens
        # by path so appended log lines are always visible
        self._log_file = self.log_path.open("w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "sxm.player", *args],
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            env=env,
        )

    def read_log(self) -> str:
        return self.log_path.read_text()

    def tail(self, lines: int) -> list[Any]:
        return self.read_log().splitlines()[-lines:]

    def stop(self, strict: bool = True) -> int | None:
        """SIGTERMs the player and waits for a graceful exit."""
        if self.proc.poll() is not None:
            return self.proc.returncode  # type: ignore[ty:unsound-return]  # poll() != None implies returncode is int

        self.proc.terminate()
        try:
            self.proc.wait(SHUTDOWN_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(SHUTDOWN_TIMEOUT)
            if strict:
                _fail(
                    self,
                    f"player did not exit {SHUTDOWN_TIMEOUT:.0f}s after SIGTERM",
                )
        return self.proc.returncode  # type: ignore[ty:unsound-return]  # Popen.returncode is int | None after wait

    def close(self) -> None:
        self._log_file.close()


@contextlib.contextmanager
def _player_run(args: list[Any], output_folder: Path) -> Generator[_PlayerRun]:
    run = _PlayerRun(args, output_folder)
    try:
        yield run
    finally:
        # strict=False keeps a hard cleanup from masking the test's own
        # failure with a second one out of the teardown
        run.stop(strict=False)
        run.close()


def _fail(run: _PlayerRun, message: str) -> None:
    tail = "\n".join(run.tail(LOG_TAIL_LINES))
    msg = f"{message}\n--- player log tail ---\n{tail}"
    raise AssertionError(msg)


def _wait_until(
    run: _PlayerRun, predicate: Callable[[], bool], timeout: float, description: str
) -> None:
    """Poll until `predicate` holds, failing fast if the player dies."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if run.proc.poll() is not None:
            _fail(
                run,
                f"player exited early with code {run.proc.returncode}: {description}",
            )
        if predicate():
            return
        time.sleep(1.0)
    _fail(run, f"gave up after {timeout:.0f}s waiting for {description}")


def _stream_grew(run: _PlayerRun, channel: str, ext: str) -> Callable[[], bool]:
    path = run.output_folder / "streams" / f"{channel}.{ext}"

    def predicate() -> bool:
        return path.exists() and path.stat().st_size >= GROWTH_MIN_BYTES

    return predicate


def _ffmpeg_leftovers(folder: Path, port: int) -> list[Any]:
    """Any ffmpeg still writing into this run's folders or proxy port."""
    needles = (str(folder), f":{port}/")
    leftovers = []
    for proc in psutil.process_iter(["cmdline"]):
        cmdline = proc.info.get("cmdline") or []
        if not cmdline or Path(cmdline[0]).name != "ffmpeg":
            continue
        joined = " ".join(cmdline)
        if any(needle in joined for needle in needles):
            leftovers.append(cmdline)
    return leftovers


def _record_args(
    output: Path, port: int, channels: list[Any], extra: tuple[Any, ...] = ()
) -> list[Any]:
    args = [
        "CLIPlayer",
        "--output-folder",
        str(output),
        "--port",
        str(port),
        "--log-handler",
        "plain",
        *extra,
    ]
    for channel in channels:
        args.extend(["--channel-id", channel])
    return args


def _assert_worker_fanout(log: str, channels: list[Any]) -> None:
    """Each archived channel gets its own recorder, archiver, processor."""
    for channel in channels:
        assert f"Starting archive stream for channel {channel}" in log
        for prefix in ("hls", "archiver", "processor"):
            assert f"{prefix}_{channel} " in log, f"no {prefix} worker for {channel}"


def _ffprobe(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return cast("dict[str, Any]", json.loads(result.stdout))


def _splice_catalog_song(output: Path, chunk: Path) -> Path:
    """
    Drive the real processor over the real chunk.

    song, with a cut anchored safely inside the chunk's time window.
    """
    parts = chunk.name.split(".")
    channel = parts[0]
    chunk_start = from_fs_datetime(parts[1])

    guid = "e2e-0001"
    title = "E2E Pipeline Song"
    marker = {
        "id": guid,
        "timestamp": (chunk_start + timedelta(seconds=SYNTHETIC_CUT_OFFSET)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        ),
        "duration": SYNTHETIC_CUT_MS,
        "name": title,
        "artistName": "E2E Artist",
        "albumName": "E2E Album",
        "cutFlags": ["NAVIGABLE", "SONG"],
    }

    worker = ProcessorWorker(
        processed_folder=str(output / "processed"),
        archive_folder=str(output / "archive"),
        hls_stream_queue=Queue(),
        stream_data=(channel, "http://127.0.0.1/stream.m3u8"),
        channels=[],
        raw_live_data=(None, None, {"id": "e2e", "items": [marker]}, None),
        startup_event=Event(),
        shutdown_event=Event(),
        local_shutdown_event=Event(),
        event_queue=Queue(),
        name="processor_e2e",
        channel_id=channel,
    )
    worker.loop()

    song = (
        output
        / "processed"
        / channel
        / "songs"
        / "E2E Artist"
        / "E2E Album"
        / f"{title}.{guid}.m4a"
    )
    assert song.is_file(), f"processor did not splice {song}"
    assert song.stat().st_size > 1000, f"spliced song is too small: {song}"
    return song


def test_live_record_stream_and_shut_down(tmp_path: Path, socket_enabled: None) -> None:
    """Test sxm player recording a live channel and shutting down cleanly."""
    output = tmp_path / "output"
    port = _free_port()
    args = _record_args(output, port, ["octane"])

    with _player_run(args, output) as run:
        _wait_until(
            run,
            lambda: "SXM Client started" in run.read_log(),
            CONNECT_TIMEOUT,
            "the SXM client to come up",
        )
        _wait_until(
            run,
            _stream_grew(run, "octane", "aac"),
            GROWTH_TIMEOUT,
            "the octane stream buffer to grow",
        )
        assert (output / "processed" / "songs.db").is_file()
        assert run.stop() == 0

    log = run.read_log()
    assert "started streaming channel octane" in log
    _assert_worker_fanout(log, ["octane"])

    # no `--filename` passed: the archive layout is the only output
    assert not list(output.rglob("player.*"))
    assert not _ffmpeg_leftovers(output, port)


def test_live_auto_selects_free_proxy_port(
    tmp_path: Path, socket_enabled: None
) -> None:
    """Test sxm player picking a free proxy port with --port 0."""
    # --port 0 coexistence: the instance picks its own proxy port (logged
    # at startup) and records through it like a fixed-port run
    output = tmp_path / "output"
    args = _record_args(output, 0, ["octane"])

    with _player_run(args, output) as run:
        _wait_until(
            run,
            lambda: "Auto-selected SXM server port: " in run.read_log(),
            CONNECT_TIMEOUT,
            "the auto-selected proxy port to be logged",
        )
        _wait_until(
            run,
            lambda: "SXM Client started" in run.read_log(),
            CONNECT_TIMEOUT,
            "the SXM client to come up",
        )
        _wait_until(
            run,
            _stream_grew(run, "octane", "aac"),
            GROWTH_TIMEOUT,
            "the octane stream buffer to grow",
        )
        assert run.stop() == 0

    log = run.read_log()
    match = re.search(r"Auto-selected SXM server port: (\d+)", log)
    assert match is not None
    port = int(match.group(1))
    assert port != 9999
    assert not _ffmpeg_leftovers(output, port)


def test_live_record_multiple_channels(tmp_path: Path, socket_enabled: None) -> None:
    """Test sxm player recording several live channels at once."""
    channels = ["octane", "nitro"]
    output = tmp_path / "output"
    port = _free_port()
    args = _record_args(output, port, channels)

    with _player_run(args, output) as run:
        _wait_until(
            run,
            lambda: "SXM Client started" in run.read_log(),
            CONNECT_TIMEOUT,
            "the SXM client to come up",
        )
        for channel in channels:
            _wait_until(
                run,
                _stream_grew(run, channel, "aac"),
                GROWTH_TIMEOUT,
                f"the {channel} stream buffer to grow",
            )
        assert run.stop() == 0

    log = run.read_log()
    _assert_worker_fanout(log, channels)

    for channel in channels:
        assert (output / "streams" / f"{channel}.aac").is_file()
    assert not _ffmpeg_leftovers(output, port)


def test_live_mp3_format(tmp_path: Path, socket_enabled: None) -> None:
    """Test sxm player recording a live channel with --format mp3."""
    output = tmp_path / "output"
    port = _free_port()
    args = _record_args(output, port, ["octane"], extra=("--format", "mp3"))

    with _player_run(args, output) as run:
        _wait_until(
            run,
            lambda: "SXM Client started" in run.read_log(),
            CONNECT_TIMEOUT,
            "the SXM client to come up",
        )
        _wait_until(
            run,
            _stream_grew(run, "octane", "mp3"),
            GROWTH_TIMEOUT,
            "the octane MP3 stream buffer to grow",
        )
        assert run.stop() == 0

    # the mp3 format swaps the whole chain over to MP3; no half-converted
    # AAC buffer may linger
    assert not (output / "streams" / "octane.aac").exists()
    assert not _ffmpeg_leftovers(output, port)


@pytest.mark.skipif(
    os.environ.get("SXM_E2E_FULL_PIPELINE") != "1",
    reason="opt-in: waits ~11 minutes for the first archive chunk",
)
def test_live_full_pipeline(tmp_path: Path, socket_enabled: None) -> None:
    """Test sxm player archiving a chunk the processor splices and catalogs."""
    output = tmp_path / "output"
    port = _free_port()
    args = _record_args(output, port, ["octane"])

    with _player_run(args, output) as run:
        _wait_until(
            run,
            lambda: "SXM Client started" in run.read_log(),
            CONNECT_TIMEOUT,
            "the SXM client to come up",
        )
        _wait_until(
            run,
            _stream_grew(run, "octane", "aac"),
            GROWTH_TIMEOUT,
            "the octane stream buffer to grow",
        )
        # the archiver reports the chunks each pass spliced, none before
        # the first ten-minute chunk exists; the m4a is only probeable
        # once ffmpeg has closed it
        _wait_until(
            run,
            lambda: re.search(r"archived files: [1-9]", run.read_log()) is not None,
            FULL_PIPELINE_TIMEOUT,
            "the first ten-minute archive chunk to splice",
        )
        assert run.stop() == 0

    chunks = sorted((output / "archive").glob("*/*.m4a"))
    assert len(chunks) >= 1
    chunk = chunks[0]

    chunk_probe = _ffprobe(chunk)
    assert chunk_probe["streams"][0]["codec_name"] == "aac"
    assert "mov" in chunk_probe["format"]["format_name"]
    chunk_duration = float(chunk_probe["format"]["duration"])
    assert 550 <= chunk_duration <= 650, f"chunk duration {chunk_duration}s"

    song = _splice_catalog_song(output, chunk)

    song_probe = _ffprobe(song)
    assert song_probe["streams"][0]["codec_name"] == "aac"
    song_duration = float(song_probe["format"]["duration"])
    expected = (
        (SYNTHETIC_CUT_MS / 1000)
        + CUT_PADDING.total_seconds()
        + CUT_TAIL_PADDING.total_seconds()
    )
    assert expected - 5 <= song_duration <= expected + 5, (
        f"spliced song duration {song_duration}s"
    )

    # the catalog row stores a path relative to the processed folder
    session = init_db(str(output / "processed"), cleanup=False)
    try:
        row = session.query(DBSong).filter_by(guid="e2e-0001").one()
        stored = Path(cast("str", row.file_path))
    finally:
        session.close()
    assert not stored.is_absolute()
    assert (output / "processed" / stored).is_file()
