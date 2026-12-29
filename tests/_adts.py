"""
PyAV-based ADTS/MPEG-TS fixture generation for the test suite.

Test fixtures need real AAC audio, but the test matrix runs four instances
at once and each spawning the `ffmpeg` binary raced the apt repo install.
These helpers generate the same tones in-process with PyAV instead.
"""

from __future__ import annotations

import math
import struct
import tempfile
from pathlib import Path

import av

# the AAC frame size: 1024 samples per frame, as the native encoder emits
FRAME_SAMPLES = 1024
# the encoder's priming delay: the first packets are mostly zeros, so feed
# this many lead-in frames and drop them, leaving the demuxer's
# first-packets bit-rate estimate representative of the whole file
_LEAD_IN_FRAMES = 15


def _sine_frame(pts: int, sample_rate: int) -> av.AudioFrame:
    """
    Build a 440 Hz sine AudioFrame starting at `pts` samples.

    Full amplitude at phase pi/2: a sine starting at phase 0 ramps up
    over the first packets and skews the ADTS demuxer's duration
    estimate, so the fixture would probe long.
    """
    frame = av.AudioFrame("s16", "mono", FRAME_SAMPLES)
    frame.sample_rate = sample_rate
    frame.time_base = av.AVRational(1, sample_rate)
    frame.pts = pts
    samples = [
        int(32767 * math.sin(2 * math.pi * 440 * (pts + i) / sample_rate + math.pi / 2))
        for i in range(FRAME_SAMPLES)
    ]
    frame.planes[0].update(struct.pack(f"<{len(samples)}h", *samples))
    return frame


def _encode(path: Path, fmt: str, sample_rate: int, seconds: float) -> None:
    """Encode `seconds` of a 440 Hz sine tone as AAC into `path`."""
    packet_count = round(seconds * sample_rate / FRAME_SAMPLES) + 2
    with av.open(str(path), "w", format=fmt) as container:
        stream = container.add_stream("aac", rate=sample_rate)
        stream.cctx.bit_rate = 128000
        packets: list[av.Packet[av.AudioStream]] = []
        for index in range(_LEAD_IN_FRAMES + packet_count + 1):
            packets.extend(
                stream.encode(
                    _sine_frame((index - _LEAD_IN_FRAMES) * FRAME_SAMPLES, sample_rate)
                )
            )
        packets.extend(stream.drain())
        for packet in packets[_LEAD_IN_FRAMES : _LEAD_IN_FRAMES + packet_count]:
            container.mux(packet)


def adts_bytes(sample_rate: int, seconds: float) -> bytes:
    """Generate `seconds` of a 440 Hz mono AAC tone as ADTS bytes."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "tone.aac"
        _encode(path, "adts", sample_rate, seconds)
        return path.read_bytes()


def mpegts_file(path: Path, sample_rate: int, seconds: float) -> Path:
    """Write `seconds` of a 440 Hz mono AAC tone as MPEG-TS to `path`."""
    _encode(path, "mpegts", sample_rate, seconds)
    return path


def segment_folder(folder: Path, total_seconds: float, segment_seconds: float) -> Path:
    """
    Write MPEG-TS segments of `segment_seconds` into `folder`.

    The segments hold one continuous 440 Hz tone split at segment
    boundaries, each starting at PTS 0 (as the ffmpeg segment muxer
    would), and a playlist `all.m3u8` referencing them.
    """
    segment_count = round(total_seconds / segment_seconds)
    for index in range(segment_count):
        mpegts_file(folder / f"seg_{index:03d}.ts", 44100, segment_seconds)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{int(segment_seconds)}",
    ]
    for index in range(segment_count):
        lines.append(f"#EXTINF:{segment_seconds},")
        lines.append(f"seg_{index:03d}.ts")
    lines.append("#EXT-X-ENDLIST")
    playlist = folder / "all.m3u8"
    playlist.write_text("\n".join(lines) + "\n")
    return playlist
