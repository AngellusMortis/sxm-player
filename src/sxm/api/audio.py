"""Shared audio helpers: ffmpeg command lines, bitrates and download names."""

from __future__ import annotations

from typing import Any

from sxm.models import QualitySize

# control characters (below 32) are unsafe in a download filename
_CONTROL_CHARS = 32

# libmp3lame bitrate for each stream quality the proxy can serve
MP3_BITRATES: dict[QualitySize, str] = {
    QualitySize.SMALL_64k: "64k",
    QualitySize.MEDIUM_128k: "128k",
    QualitySize.LARGE_256k: "256k",
}

# fragment duration for streamed m4a output: short fragments let ffmpeg
# flush audio while the input is still arriving instead of holding the
# whole container until end of input
M4A_FRAGMENT_MICROSECONDS = 1000000

# how much the estimated Content-Length of a transcoded stream overshoots
# the real output. The transcoders cannot be sized exactly ahead of time,
# so the responses advertise a deliberate upper bound and pad the tail:
# overshooting costs a little trailing padding, undershooting would cut
# audio off. The mp3 cushion is a fraction of the audio plus a second of
# bitrate (for encoder delay and frame rounding) and room for ffmpeg's ID3
# header; the m4a cushion is a fraction of the AAC stream plus room for the
# MP4 boxes (fragment headers grow relative to the audio at low sample
# rates).
MP3_SIZE_FRACTION_DIVISOR = 50
MP3_SIZE_BITRATE_SLACK_DIVISOR = 8
MP3_SIZE_HEADER_SLACK = 4096
M4A_SIZE_FRACTION_DIVISOR = 40
M4A_SIZE_CONTAINER_SLACK = 65536


def _parse_bitrate(bitrate: str) -> int:
    """Parses an ffmpeg bitrate string like `256k` into bits per second"""

    text = bitrate.strip().lower()
    if text.endswith("k"):
        return int(float(text[:-1]) * 1000)
    if text.endswith("m"):
        return int(float(text[:-1]) * 1000000)
    return int(text)


def estimate_mp3_size(duration_ms: int | None, bitrate: str) -> int | None:
    """
    Estimates the byte size of a CBR MP3 transcode of an episode

    A constant-bitrate MP3's size follows from the duration, so a small
    upper-bound cushion covers encoder delay, frame rounding and ffmpeg's
    ID3 header. Returns None when the duration is unknown.
    """

    if duration_ms is None or duration_ms <= 0:
        return None
    try:
        bits_per_second = _parse_bitrate(bitrate)
    except ValueError:
        return None
    audio_bytes = (duration_ms * bits_per_second) // 8000
    return (
        audio_bytes
        + audio_bytes // MP3_SIZE_FRACTION_DIVISOR
        + bits_per_second // MP3_SIZE_BITRATE_SLACK_DIVISOR
        + MP3_SIZE_HEADER_SLACK
    )


def estimate_m4a_size(aac_bytes: int | None) -> int | None:
    """
    Estimates the byte size of the fragmented M4A remux of decrypted AAC

    The remux keeps the AAC frames untouched, so the output is the input
    audio minus the ADTS headers plus the MP4 boxes; the estimate adds a
    container cushion on top so it is an upper bound. Returns None when
    the AAC size is unknown.
    """

    if aac_bytes is None or aac_bytes <= 0:
        return None
    return aac_bytes + aac_bytes // M4A_SIZE_FRACTION_DIVISOR + M4A_SIZE_CONTAINER_SLACK


def mp3_bitrate(quality: QualitySize | None) -> str:
    """libmp3lame bitrate matching a stream quality (128k when unknown)"""

    return MP3_BITRATES.get(quality, "128k")


def mp3_stream_args(bitrate: str) -> list[str]:
    """
    ffmpeg argv transcoding piped ADTS AAC to an MP3 stream on stdout

    Decrypted audio goes in on stdin and MP3 comes out on stdout; used by
    the per-listener `live.mp3` and episode `stream.mp3` routes.
    """

    return [
        "ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "aac",
        "-i",
        "pipe:0",
        "-c:a",
        "libmp3lame",
        "-b:a",
        bitrate,
        "-f",
        "mp3",
        "pipe:1",
    ]


def m4a_stream_args() -> list[str]:
    """
    ffmpeg argv losslessly remuxing piped ADTS AAC into an M4A stream

    Writes fragmented MP4 on stdout and flushes each fragment as it
    completes, so a listener hears audio long before the episode ends.
    """

    return [
        "ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "aac",
        "-i",
        "pipe:0",
        "-c:a",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-frag_duration",
        str(M4A_FRAGMENT_MICROSECONDS),
        "-flush_packets",
        "1",
        "-f",
        "mp4",
        "pipe:1",
    ]


def m4a_file_command(path: str, *, progress: bool = False) -> list[str]:
    """
    ffmpeg argv losslessly remuxing piped ADTS AAC into an M4A file

    With `progress` ffmpeg reports its progress on stdout as key=value
    lines (`-progress pipe:1`); the output path stays last.
    """

    return [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "aac",
        "-i",
        "pipe:0",
        "-c:a",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "+faststart",
        *(["-progress", "pipe:1"] if progress else []),
        "-f",
        "ipod",
        path,
    ]


def mp3_file_command(bitrate: str, path: str, *, progress: bool = False) -> list[str]:
    """
    ffmpeg argv transcoding piped ADTS AAC into an MP3 file

    With `progress` ffmpeg reports its progress on stdout as key=value
    lines (`-progress pipe:1`); the output path stays last.
    """

    return [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "aac",
        "-i",
        "pipe:0",
        "-c:a",
        "libmp3lame",
        "-b:a",
        bitrate,
        *(["-progress", "pipe:1"] if progress else []),
        "-f",
        "mp3",
        path,
    ]


def episode_filename(info: dict[str, Any], episode_id: str, ext: str) -> str:
    """Builds a safe download filename from an episode's payload"""

    title = str(info.get("title") or "")
    show = str(info.get("show") or "")
    base = f"{show} - {title}" if show and title else (title or show or episode_id)
    cleaned = "".join(
        "_" if ch in '/\\"' or ord(ch) < _CONTROL_CHARS else ch for ch in base
    )
    cleaned = " ".join(cleaned.split())[:120].strip(". ") or "episode"
    return cleaned + ext
