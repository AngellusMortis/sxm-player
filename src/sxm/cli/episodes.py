"""sxm episodes commands."""

from __future__ import annotations

import logging
import pathlib
import textwrap
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING, Annotated, Self, override

import av
from cyclopts import Parameter
from rich.progress import (
    BarColumn,
    Progress,
    ProgressColumn,
    Task,
    TaskID,
    TimeElapsedColumn,
)
from rich.text import Text

from sxm import QualitySize, SXMClient
from sxm.api import (
    StreamSegment,
    decrypt_segment,
    episode_filename,
    episode_payload,
    filter_items_by_channel,
    mp3_bitrate,
    parse_stream_playlist,
)
from sxm.api.av import remux_m4a, split_adts, transcode_mp3
from sxm.cli import (
    CONTEXT,
    OPTION_DOWNLOAD_FORMAT,
    OPTION_QUALITY,
    OPTION_QUIET,
    OPTION_VERBOSE,
    DownloadFormat,
    GroupApp,
    OutputChoice,
    _emit_json,
    _fail,
    _require_login,
    _resolve_channel_filter,
    _setup_logging,
    _wants_json,
    _warning,
)
from sxm.cli.common import print_episode_table, print_record, stderr_console

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import TracebackType

episodes_app = GroupApp(name="episodes")

OPTION_EPISODES_EPISODE_ID = Annotated[
    str | None, Parameter(help="SXM episode to show")
]
OPTION_EPISODES_SHOW = Annotated[
    str | None, Parameter(help="Lists one show's episodes")
]
OPTION_EPISODES_CHANNEL_ID = Annotated[
    str | None,
    Parameter(
        help=(
            "Only list episodes for this channel (with `--show`), or "
            "list the channel's episodes on its own"
        )
    ),
]
OPTION_EPISODES_SEARCH_QUERY = Annotated[str, Parameter(help="Search query")]
OPTION_EPISODES_SEARCH_CHANNEL_ID = Annotated[
    str | None,
    Parameter(help="Only list episodes for this channel (name, id, number, or GUID)"),
]
OPTION_EPISODES_DOWNLOAD_EPISODE_ID = Annotated[
    str, Parameter(help="SXM episode to download")
]
OPTION_EPISODES_DOWNLOAD_OUTPUT_FILE = Annotated[
    str | None,
    Parameter(help="Write to this path (default: a filename from the episode title)"),
]


@episodes_app.default
def episodes(
    episode_id: OPTION_EPISODES_EPISODE_ID = None,
    *,
    show: OPTION_EPISODES_SHOW = None,
    channel_id: OPTION_EPISODES_CHANNEL_ID = None,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[OutputChoice, Parameter(alias="-o")] = OutputChoice.AUTO,
    cache_dir: Annotated[pathlib.Path | None, Parameter()] = None,
) -> None:
    """Show one on-demand episode, or lists a show's or channel's episodes."""
    _setup_logging(verbose=verbose, quiet=quiet)
    CONTEXT.output = output
    CONTEXT.cache_dir = cache_dir
    if episode_id is None and show is None and channel_id is None:
        _fail(
            "Provide an episode id, `--show <show_id>`, `--channel-id <channel>` "
            "or use `sxm episodes search <query>`",
            CONTEXT.output,
        )

    _require_login(CONTEXT.output)
    sxm = SXMClient(quality=quality, channel_cache=True)

    if episode_id is not None:
        data = sxm.get_episode(episode_id)
        if data is None:
            _fail(f"No episode found for '{episode_id}'", CONTEXT.output)
        payload = episode_payload(data)
        if _wants_json(CONTEXT.output):
            _emit_json(payload)
        else:
            print_record(payload)
        return

    if show is None:
        channel = _resolve_channel_filter(sxm, channel_id, CONTEXT.output)
        if channel is None:
            _fail(f"No channel found for '{channel_id}'", CONTEXT.output)
        items = sxm.get_channel_episodes(channel)
        if items is None:
            _fail(f"Could not get episodes for channel '{channel_id}'", CONTEXT.output)
        payloads = [episode_payload(item) for item in items]
        if _wants_json(CONTEXT.output):
            _emit_json(payloads)
            return
        print_episode_table(payloads)
        return

    channel = _resolve_channel_filter(sxm, channel_id, CONTEXT.output)
    items = sxm.get_show_episodes(show)
    if items is None:
        _fail(f"Could not get episodes for show '{show}'", CONTEXT.output)
    if channel is not None:
        items = filter_items_by_channel(items, channel)
    payloads = [episode_payload(item) for item in items]
    if _wants_json(CONTEXT.output):
        _emit_json(payloads)
        return
    print_episode_table(payloads)


@episodes_app.command(name="search")
def episodes_search(
    query: OPTION_EPISODES_SEARCH_QUERY,
    *,
    channel_id: OPTION_EPISODES_SEARCH_CHANNEL_ID = None,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[OutputChoice, Parameter(alias="-o")] = OutputChoice.AUTO,
    cache_dir: Annotated[pathlib.Path | None, Parameter()] = None,
) -> None:
    """Search SXM's on-demand catalog for episodes."""
    _setup_logging(verbose=verbose, quiet=quiet)
    CONTEXT.output = output
    CONTEXT.cache_dir = cache_dir
    _require_login(CONTEXT.output)
    sxm = SXMClient(quality=quality, channel_cache=True)
    channel = _resolve_channel_filter(sxm, channel_id, CONTEXT.output)

    items = sxm.search_episodes(query)
    if items is None:
        _fail("Could not search SXM for episodes", CONTEXT.output)
    if channel is not None:
        items = filter_items_by_channel(items, channel)
    payloads = [episode_payload(item) for item in items]
    if _wants_json(CONTEXT.output):
        _emit_json(payloads)
        return
    print_episode_table(payloads)


class _EpisodeDownloadError(Exception):
    """Raised when an episode's audio cannot be fully downloaded."""


def _warn_download(message: str) -> None:
    """Print a loud warning to stderr without polluting piped CONTEXT.output."""
    border = "!" * 78
    body = "\n".join(f"!! {line}" for line in textwrap.wrap(message, 74))
    _warning(f"\n{border}\n{body}\n{border}")


def _warn_download_extension(path: pathlib.Path, audio_format: DownloadFormat) -> None:
    """Warns loudly when an explicit path's extension fights the chosen format."""
    ext = path.suffix.lower()
    if not ext or ext == f".{audio_format.value}":
        return
    _warn_download(
        f'--output-file "{path}" ends in "{ext}", but the download is '
        f'"{audio_format.value}"; the file will still contain '
        f"{audio_format.value.upper()} audio, so players may not recognise it "
        "from its name."
    )


def _remove_partial_download(path: pathlib.Path) -> None:
    """Delete a partially written download so no truncated file lingers."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as ex:
        logging.getLogger(__name__).warning(
            "Could not remove partial download %s: %s", path, ex
        )


def _format_seconds(seconds: float | None) -> str:
    """Format an audio time in seconds as `m:ss` or `h:mm:ss`."""
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# one kibibyte: the divisor between binary rate units
_BYTES_PER_KIB = 1024

_RATE_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def _format_rate(bytes_per_second: float) -> str:
    """Format a transfer rate in binary units, e.g. `1.5 MiB/s`."""
    value = max(bytes_per_second, 0.0)
    unit = _RATE_UNITS[0]
    for unit in _RATE_UNITS:
        if value < _BYTES_PER_KIB or unit == _RATE_UNITS[-1]:
            break
        value /= _BYTES_PER_KIB
    if unit == "B":
        return f"{value:.0f} B/s"
    return f"{value:.1f} {unit}/s"


class _AudioTimeColumn(ProgressColumn):
    """Progress column showing elapsed and total audio time."""

    @override
    def render(self, task: Task) -> Text:
        completed = _format_seconds(task.completed)
        if task.total is None:
            return Text(completed)
        return Text(f"{completed} / {_format_seconds(task.total)}")


class _DownloadSpeedColumn(ProgressColumn):
    """Progress column showing the average download speed."""

    def __init__(self, progress: _DownloadProgress) -> None:
        super().__init__()
        self._progress = progress

    @override
    def render(self, task: Task) -> Text:
        return Text(self._progress.speed_text())


class _DownloadProgress:
    """
    Rich progress bar for one episode download.

    Tracks seconds of audio and bytes written; the bar is only rendered
    when enabled, so piped or JSON CONTEXT.output is left untouched.
    """

    def __init__(self, *, enabled: bool, total: float | None, description: str) -> None:
        self._enabled = enabled
        self._total = total
        self._description = description
        self._progress: Progress | None = None
        self._task_id: TaskID | None = None
        self._completed = 0.0
        self._bytes = 0
        self._started_at: float | None = None

    def __enter__(self) -> Self:
        if self._enabled:
            console = stderr_console()
            console.print(self._description)
            self._started_at = time.monotonic()
            self._progress = Progress(
                BarColumn(),
                _AudioTimeColumn(),
                _DownloadSpeedColumn(self),
                TimeElapsedColumn(),
                console=console,
                transient=True,
            )
            self._progress.__enter__()
            self._task_id = self._progress.add_task("", total=self._total)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._progress is not None:
            self._progress.__exit__(exc_type, exc, tb)

    def advance(self, amount: float) -> None:
        """Move the bar forward by a number of audio seconds."""
        self.set_completed(self._completed + amount)

    def add_bytes(self, count: int) -> None:
        """Count written bytes toward the displayed download speed."""
        if not self._enabled:
            return
        self._bytes += count

    def speed_text(self) -> str:
        """Average download speed since the bar opened, e.g. `2.1 MiB/s`."""
        if not self._enabled or self._started_at is None or self._bytes <= 0:
            return "-- B/s"
        elapsed = time.monotonic() - self._started_at
        if elapsed <= 0:
            return "-- B/s"
        return _format_rate(self._bytes / elapsed)

    def set_completed(self, value: float) -> None:
        """Set elapsed audio seconds, clamped to the total and monotonic."""
        if not self._enabled:
            return
        value = max(value, self._completed)
        if self._total is not None and value > self._total:
            value = self._total
        self._completed = value
        if self._progress is not None and self._task_id is not None:
            self._progress.update(self._task_id, completed=value)

    def finish(self) -> None:
        """Jumps the bar to the known total once the download completes."""
        if self._total is not None:
            self.set_completed(self._total)


def _episode_audio_seconds(
    segments: list[StreamSegment], duration_ms: int | None
) -> float | None:
    """
    Total audio seconds of an episode's segments.

    Sums the playlist's `#EXTINF` durations when every segment has one,
    falling back to the episode payload's `duration_ms`; returns None when
    neither is available.
    """
    durations = [segment.duration for segment in segments]

    if durations and all(d is not None and d > 0 for d in durations):
        return sum(d for d in durations if d is not None)
    if duration_ms is not None and duration_ms > 0:
        return duration_ms / 1000
    return None


def _download_segment(
    sxm: SXMClient, episode_id: str, segment: StreamSegment, fallback: float
) -> tuple[bytes, float]:
    """Fetch and decrypts one episode segment with its audio seconds."""
    if segment.key_id is None:
        msg = f"segment '{segment.uri}' has no playback key"
        raise _EpisodeDownloadError(msg)
    data = sxm.get_episode_segment(episode_id, segment.uri)
    if data is None:
        msg = f"could not fetch segment '{segment.uri}'"
        raise _EpisodeDownloadError(msg)
    key = sxm.get_playback_key(segment.key_id)
    if key is None:
        msg = "could not fetch the playback key"
        raise _EpisodeDownloadError(msg)
    try:
        audio = decrypt_segment(segment, data, key)
    except ValueError:
        msg = f"segment '{segment.uri}' could not be decrypted"
        raise _EpisodeDownloadError(msg) from None
    seconds = fallback
    if segment.duration is not None and segment.duration > 0:
        seconds = segment.duration
    return audio, seconds


# segments fetched ahead of the writer so downloads overlap network latency
DOWNLOAD_PREFETCH = 4


def _iter_download_audio(
    sxm: SXMClient,
    episode_id: str,
    segments: list[StreamSegment],
    total_seconds: float | None = None,
) -> Iterator[tuple[bytes, float]]:
    """
    Yield an episode's decrypted audio with its duration in seconds.

    Each item is the raw ADTS audio of one segment plus that segment's
    audio length: its `#EXTINF` duration when the playlist has one, else an
    even share of `total_seconds` (zero when the total is unknown).

    Segments are fetched up to `DOWNLOAD_PREFETCH` at a time in worker
    threads, which then share the sync client's event loop and HTTP
    connections, while results are still yielded in playlist order.
    """
    if not segments:
        return
    fallback = total_seconds / len(segments) if total_seconds is not None else 0.0
    source = iter(segments)
    with ThreadPoolExecutor(max_workers=DOWNLOAD_PREFETCH) as executor:
        pending: deque[Future[tuple[bytes, float]]] = deque()

        def submit_next() -> None:
            segment = next(source, None)
            if segment is not None:
                pending.append(
                    executor.submit(
                        _download_segment, sxm, episode_id, segment, fallback
                    )
                )

        for _ in range(DOWNLOAD_PREFETCH):
            submit_next()
        while pending:
            audio, seconds = pending.popleft().result()
            submit_next()
            yield audio, seconds


def _write_audio_file(
    path: pathlib.Path,
    kind: str | None,
    audio_chunks: Iterator[tuple[bytes, float]],
    bitrate: str = "",
    progress: _DownloadProgress | None = None,
) -> None:
    """
    Write an episode's decrypted audio to `path`.

    With `kind` the audio is encoded with `av`: a lossless M4A remux or
    an MP3 transcode at `bitrate`. Without it the raw ADTS AAC is written
    directly. With `progress` the bar advances per AAC segment and the
    download speed reflects the bytes written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    if kind is None:
        with path.open("wb") as handle:
            for chunk, seconds in audio_chunks:
                handle.write(chunk)
                if progress is not None:
                    progress.add_bytes(len(chunk))
                    progress.advance(seconds)
        return

    with path.open("wb") as handle:
        try:
            if kind == "m4a":
                remux_m4a(_packets(audio_chunks, progress), handle)
            else:
                transcode_mp3(_packets(audio_chunks, progress), bitrate, handle)
        except av.error.FFmpegError as ex:
            msg = f"av could not write {path}: {ex}"
            raise _EpisodeDownloadError(msg) from None
    if not path.exists():
        msg = f"av did not create {path}"
        raise _EpisodeDownloadError(msg)
    if progress is not None:
        progress.finish()


def _packets(
    audio_chunks: Iterator[tuple[bytes, float]], progress: _DownloadProgress | None
) -> Iterator[bytes]:
    """Split each decrypted chunk into ADTS packets, advancing `progress`."""
    for chunk, seconds in audio_chunks:
        if progress is not None:
            progress.add_bytes(len(chunk))
            progress.advance(seconds)
        yield from split_adts(chunk)


@episodes_app.command(name="download")
def episodes_download(  # noqa: PLR0915
    episode_id: OPTION_EPISODES_DOWNLOAD_EPISODE_ID,
    *,
    audio_format: OPTION_DOWNLOAD_FORMAT = None,
    output_file: OPTION_EPISODES_DOWNLOAD_OUTPUT_FILE = None,
    verbose: OPTION_VERBOSE = False,
    quiet: OPTION_QUIET = False,
    quality: OPTION_QUALITY = QualitySize.LARGE_256k,
    output: Annotated[OutputChoice, Parameter(alias="-o")] = OutputChoice.AUTO,
    cache_dir: Annotated[pathlib.Path | None, Parameter()] = None,
) -> None:
    """
    Download an on-demand episode as an M4A, MP3 or AAC file.

    M4A is the default; AAC is the raw stream and MP3 needs a transcode.
    """
    _setup_logging(verbose=verbose, quiet=quiet)
    CONTEXT.output = output
    CONTEXT.cache_dir = cache_dir

    if audio_format is None:
        audio_format = DownloadFormat.M4A

    _require_login(CONTEXT.output)
    sxm = SXMClient(quality=quality, channel_cache=True)
    data = sxm.get_episode(episode_id)
    if data is None:
        _fail(f"No episode found for '{episode_id}'", CONTEXT.output)
    info = episode_payload(data)

    ext = f".{audio_format.value}"
    path = (
        pathlib.Path(output_file)
        if output_file is not None
        else pathlib.Path(episode_filename(info, episode_id, ext))
    )
    if output_file is not None:
        _warn_download_extension(path, audio_format)

    # the download lands in a hidden .part file and is renamed onto the final
    # name only once it completes, so a truncated file never carries the
    # final extension
    part_path = path.parent / f".{path.name}.part"
    progress_enabled = not _wants_json(CONTEXT.output)
    kind: str | None = None
    bitrate = ""
    if audio_format is DownloadFormat.MP3:
        kind = "mp3"
        bitrate = mp3_bitrate(quality)
    elif audio_format is DownloadFormat.M4A:
        kind = "m4a"

    playlist = sxm.get_episode_playlist(episode_id)
    if playlist is None:
        _fail(
            f"Could not get playback playlist for episode '{episode_id}'",
            CONTEXT.output,
        )
    try:
        segments = parse_stream_playlist(playlist)
    except ValueError:
        _fail(f"Playlist for episode '{episode_id}' is malformed", CONTEXT.output)
    if not segments:
        _fail(f"Episode '{episode_id}' has no playable segments", CONTEXT.output)

    total_seconds = _episode_audio_seconds(segments, info.get("duration_ms"))
    progress = _DownloadProgress(
        enabled=progress_enabled,
        total=total_seconds,
        description=f"Downloading {path.name}",
    )
    try:
        with progress:
            _write_audio_file(
                part_path,
                kind,
                _iter_download_audio(sxm, episode_id, segments, total_seconds),
                bitrate=bitrate,
                progress=progress if progress_enabled else None,
            )
    except _EpisodeDownloadError as ex:
        _remove_partial_download(part_path)
        _fail(str(ex), CONTEXT.output)
    except BaseException:
        _remove_partial_download(part_path)
        raise
    part_path.replace(path)

    saved_format = audio_format.value
    if _wants_json(CONTEXT.output):
        _emit_json(
            {"path": str(path), "format": saved_format, "bytes": path.stat().st_size}
        )
        return
    print(str(path))  # noqa: T201
