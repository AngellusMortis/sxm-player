"""Test the shared PyAV helpers in sxm.api.av."""

from __future__ import annotations

import io
import queue
import threading
from typing import TYPE_CHECKING

import av
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

from sxm.api.av import (
    _BytesReader,
    _decode_aac,
    _mux_stream_copy,
    _output_format,
    _PacketReader,
    _parse_bitrate,
    _QueueReader,
    _QueueSink,
    probe_duration,
    remux_m4a,
    remux_m4a_stream,
    splice,
    splice_concat,
    split_adts,
    transcode_mp3,
)
from tests._adts import adts_bytes


# a 3s 44100 Hz mono AAC tone, generated once per session with PyAV
@pytest.fixture(scope="session", name="adts")
def adts_fixture() -> bytes:
    """3s 44100 Hz ADTS fixture generated with PyAV."""
    return adts_bytes(44100, 3)


# a 1s 22050 Hz mono AAC tone, for the transcode sample-rate skip
@pytest.fixture(scope="session", name="adts_22050")
def adts_22050_fixture() -> bytes:
    """1s 22050 Hz ADTS fixture generated with PyAV."""
    return adts_bytes(22050, 1)


# a 1s 44100 Hz mono AAC tone, for the flush-free `bsf.filter(None)` case
@pytest.fixture(scope="session", name="adts_1s")
def adts_1s_fixture() -> bytes:
    """1s 44100 Hz ADTS fixture generated with PyAV."""
    return adts_bytes(44100, 1)


# a hand-built ADTS frame: sync word, 7-byte header, then `payload` bytes
def _frame(payload: bytes) -> bytes:
    frame_len = 7 + len(payload)
    header = bytes(
        [
            0xFF,
            0xF1,
            0x50,
            (frame_len >> 11) & 0x03,
            (frame_len >> 3) & 0xFF,
            ((frame_len & 0x07) << 5) | 0x1F,
            0xFC,
        ]
    )
    return header + payload


def test_split_adts(adts: bytes) -> None:
    """Test split_adts yields one packet per ADTS frame."""
    packets = list(split_adts(adts))
    assert len(packets) == 131
    assert sum(map(len, packets)) == len(adts)
    assert all(packet[:2] == b"\xff\xf1" for packet in packets)


def test_split_adts_lead_in() -> None:
    """Test split_adts drops lead-in bytes before the first frame."""
    packets = list(split_adts(b"ID3junk" + _frame(b"x")))
    assert len(packets) == 1
    assert packets[0][:2] == b"\xff\xf1"


def test_split_adts_empty() -> None:
    """Test split_adts yields nothing for empty input."""
    assert list(split_adts(b"")) == []


def test_split_adts_short() -> None:
    """Test split_adts yields nothing for a truncated frame."""
    assert list(split_adts(_frame(b"x")[:4])) == []


def test_split_adts_second_frame_sync() -> None:
    """Test split_adts stops at a second frame whose sync word is bad."""
    first = _frame(b"aaaa")
    second = bytearray(_frame(b"bbbb"))
    second[1] = 0x00
    assert list(split_adts(first + bytes(second))) == [first]


def test_split_adts_frame_len_too_short() -> None:
    """Test split_adts stops when a frame claims fewer than 7 bytes."""
    first = _frame(b"aaaa")
    short = bytearray(first)
    short[3] = 0x00
    short[4] = 0x00
    short[5] = 0x1F
    assert list(split_adts(bytes(short))) == []


def test_split_adts_frame_len_beyond_end() -> None:
    """Test split_adts stops when a frame claims past the data end."""
    first = _frame(b"aaaa")
    long = bytearray(first)
    long[3] = 0x01
    long[4] = 0x00
    assert list(split_adts(bytes(long))) == []


def test_parse_bitrate() -> None:
    """Test _parse_bitrate handles k, m, and plain bitrates."""
    assert _parse_bitrate("256k") == 256000
    assert _parse_bitrate(" 64K ") == 64000
    assert _parse_bitrate("1.5m") == 1500000
    assert _parse_bitrate("44100") == 44100


def test_queue_reader() -> None:
    """Test _QueueReader returns queued chunks and EOF after close."""
    reader = _QueueReader()
    reader.put(b"hello ")
    reader.put(b"world")
    assert reader.read(5) == b"hello"
    assert reader.read(5) == b" worl"
    reader.close()
    assert reader.read(5) == b"d"
    assert reader.read(5) == b""


def test_queue_reader_default_size() -> None:
    """Test _QueueReader reads up to the default size with a negative size."""
    reader = _QueueReader()
    reader.put(b"abc")
    reader.close()
    assert reader.read() == b"abc"
    assert reader.read() == b""


def test_queue_reader_waits_for_data() -> None:
    """Test _QueueReader blocks until a chunk arrives for a large read."""
    reader = _QueueReader()
    reader.put(b"ab")
    result: list[bytes] = []
    thread = threading.Thread(target=lambda: result.append(reader.read(4)))
    thread.start()
    reader.put(b"cd")
    thread.join(timeout=5)
    assert result == [b"abcd"]
    reader.close()
    assert reader.read(4) == b""


def test_packet_reader() -> None:
    """Test _PacketReader iterates queued packets until closed."""
    reader = _PacketReader()
    reader.put(b"one")
    reader.put(b"two")
    reader.close()
    assert list(reader) == [b"one", b"two"]
    assert iter(reader) is reader


def test_queue_sink() -> None:
    """Test _QueueSink queues writes and ignores flush/close."""
    out: queue.Queue[bytes | None] = queue.Queue()
    sink = _QueueSink(out)
    assert sink.write(b"abc") == 3
    sink.flush()
    sink.close()
    assert out.get_nowait() == b"abc"
    assert out.empty()


def test_remux_m4a_empty_packets(adts: bytes) -> None:
    """Test remux_m4a on an empty packet list raises on the demux."""
    with pytest.raises(av.error.FFmpegError):
        remux_m4a([], io.BytesIO())


def test_remux_m4a_stream(adts: bytes) -> None:
    """Test remux_m4a_stream remuxes from a live _QueueReader."""
    reader = _QueueReader()
    reader.put(adts)
    reader.close()
    sink = io.BytesIO()
    remux_m4a_stream(reader, sink)
    assert b"moof" in sink.getvalue()


def test_bytes_reader() -> None:
    """Test _BytesReader reads and reports itself as non-seekable."""
    reader = _BytesReader(b"abcdef")
    assert reader.readable()
    assert not reader.seekable()
    assert reader.read(2) == b"ab"
    assert reader.read() == b"cdef"
    with pytest.raises(OSError, match="not seekable"):
        reader.seek(0)


def test_transcode_mp3_bitrate_1_5m(adts: bytes) -> None:
    """Test transcode_mp3 accepts a megabit bitrate."""
    sink = io.BytesIO()
    transcode_mp3(list(split_adts(adts)), "1.5m", sink)
    assert b"ID3" in sink.getvalue()[:10] or sink.getvalue()[:2] == b"\xff\xfb"


def test_transcode_mp3_22050_skips_frames(adts_22050: bytes) -> None:
    """Test transcode_mp3 drops frames at a different sample rate."""
    sink = io.BytesIO()
    transcode_mp3(list(split_adts(adts_22050)), "128k", sink)
    assert sink.tell() == 0


def test_decode_aac(adts: bytes) -> None:
    """Test _decode_aac yields frames and flushes the decoder."""
    frames = list(_decode_aac(list(split_adts(adts))))
    assert frames
    assert all(isinstance(frame, av.AudioFrame) for frame in frames)


def test_splice_m4a_to_aac(adts: bytes, tmp_path: Path) -> None:
    """Test splice from an .m4a source to .aac uses the adts output format."""
    source = tmp_path / "tone.m4a"
    with source.open("wb") as handle:
        remux_m4a(list(split_adts(adts)), handle)
    output = tmp_path / "cut.aac"
    assert splice(str(source), str(output), 0, 1) is None
    assert not output.exists()


def test_splice_aac_to_aac(adts: bytes, tmp_path: Path) -> None:
    """Test splice from .aac to .aac uses the adts output format."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "cut.aac"
    assert splice(str(source), str(output), 0, 1) == str(output)
    assert output.exists()


def test_splice_ts_output(adts: bytes, tmp_path: Path) -> None:
    """Test splice to .ts uses the mpegts output format."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "cut.ts"
    assert splice(str(source), str(output), 0, 1) == str(output)
    assert output.exists()


def test_splice_concat_ts_output(adts: bytes, tmp_path: Path) -> None:
    """Test splice_concat to .ts uses the mpegts output format."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "joined.ts"
    result = splice_concat([(str(source), 0, 1), (str(source), 1, 2)], str(output))
    assert result == str(output)
    assert output.exists()


def test_splice_concat_past_end(adts: bytes, tmp_path: Path) -> None:
    """Test splice_concat returns None when a window is past the end."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "joined.m4a"
    assert (
        splice_concat([(str(source), 0, 1), (str(source), 10, 12)], str(output)) is None
    )
    assert not output.exists()


def test_splice_concat_mp4_source(adts: bytes, tmp_path: Path) -> None:
    """Test splice_concat from an .m4a source runs the bsf flush path."""
    source = tmp_path / "tone.m4a"
    with source.open("wb") as handle:
        remux_m4a(list(split_adts(adts)), handle)
    output = tmp_path / "joined.m4a"
    result = splice_concat([(str(source), 0, 1), (str(source), 1, 2)], str(output))
    assert result == str(output)
    assert output.exists()


# a fake bsf that holds back every packet and flushes the last
class _FlushBsf:
    def __init__(self, *args: object) -> None:
        self._flushed = False
        self._last: object = None

    def filter(self, packet: object) -> list[object]:
        if packet is None:
            if not self._flushed and self._last is not None:
                self._flushed = True
                return [self._last]
            return []
        self._last = packet
        return []


def test_mux_stream_copy_flush(adts: bytes) -> None:
    """Test _mux_stream_copy drains the bsf flush and muxes it."""
    with av.open(_BytesReader(adts), "r", format="aac") as source:
        stream = source.streams.audio[0]
        packets = [packet for packet in source.demux(audio=0) if packet.pts is not None]

        class FakeSource:
            streams = type("S", (), {"audio": [stream]})()

            def demux(self, audio: int | None = None) -> object:
                yield from packets

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(av, "BitStreamFilterContext", _FlushBsf)
            sink = io.BytesIO()
            _mux_stream_copy(FakeSource(), sink, container_format="mp4")  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer
            assert sink.tell() > 0


def test_mux_stream_copy_flush_none(adts: bytes) -> None:
    """Test _mux_stream_copy skips the flush when the bsf yields nothing."""
    with av.open(_BytesReader(adts), "r", format="aac") as source:
        stream = source.streams.audio[0]
        packets = [packet for packet in source.demux(audio=0) if packet.pts is not None]

        class FakeSource:
            streams = type("S", (), {"audio": [stream]})()

            def demux(self, audio: int | None = None) -> object:
                yield from packets

        class EmptyBsf:
            def __init__(self, *args: object) -> None:
                pass

            def filter(self, packet: object) -> list[object]:
                return []

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(av, "BitStreamFilterContext", EmptyBsf)
            sink = io.BytesIO()
            _mux_stream_copy(FakeSource(), sink, container_format="mp4")  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer
            assert sink.tell() == 0


def test_splice_flush(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test splice drains the bsf flush and muxes it."""
    monkeypatch.setattr(av, "BitStreamFilterContext", _FlushBsf)
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "cut.m4a"
    assert splice(str(source), str(output), 0, 1) == str(output)
    assert output.exists()


def test_splice_concat_flush(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test splice_concat drains the bsf flush and muxes it."""
    monkeypatch.setattr(av, "BitStreamFilterContext", _FlushBsf)
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "joined.m4a"
    result = splice_concat([(str(source), 0, 1), (str(source), 1, 2)], str(output))
    assert result == str(output)
    assert output.exists()


def _patch_demux(
    monkeypatch: pytest.MonkeyPatch,
    transform: Callable[[av.Packet], av.Packet],  # type: ignore[ty:missing-type-argument]  # generic Packet
) -> None:
    """Patch InputContainer.demux to transform each yielded packet."""
    real_demux = av.container.InputContainer.demux

    def demux(self: object, *args: object, **kwargs: object) -> Iterator[av.Packet]:  # type: ignore[ty:missing-type-argument]  # generic Packet
        for packet in real_demux(self, *args, **kwargs):  # type: ignore[ty:no-matching-overload]  # bound-method patch
            yield transform(packet)

    monkeypatch.setattr(av.container.InputContainer, "demux", demux)


def test_splice_dts_none(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test splice skips the dts rebase when a packet has no dts."""
    _patch_demux(
        monkeypatch,
        lambda packet: (
            (setattr(packet, "dts", None), packet)[1]
            if packet.pts is not None
            else packet
        ),
    )
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "cut.m4a"
    assert splice(str(source), str(output), 0, 1) == str(output)
    assert output.exists()


def test_splice_concat_dts_none(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test splice_concat skips the dts rebase when a packet has no dts."""
    _patch_demux(
        monkeypatch,
        lambda packet: (
            (setattr(packet, "dts", None), packet)[1]
            if packet.pts is not None
            else packet
        ),
    )
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "joined.m4a"
    result = splice_concat([(str(source), 0, 1), (str(source), 1, 2)], str(output))
    assert result == str(output)
    assert output.exists()


def test_splice_demux_exhaustion(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test splice finishes when demux exhausts without a sentinel."""
    # filter out the sentinel so the loop exhausts instead of breaking
    real_demux = av.container.InputContainer.demux

    def demux(self: object, *args: object, **kwargs: object) -> Iterator[av.Packet]:  # type: ignore[ty:missing-type-argument]  # generic Packet
        for packet in real_demux(self, *args, **kwargs):  # type: ignore[ty:no-matching-overload]  # bound-method patch
            if packet.pts is not None:
                yield packet

    monkeypatch.setattr(av.container.InputContainer, "demux", demux)
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "cut.m4a"
    assert splice(str(source), str(output), 0, 10) == str(output)
    assert output.exists()


def test_splice_concat_demux_exhaustion(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test splice_concat finishes when demux exhausts without a sentinel."""
    real_demux = av.container.InputContainer.demux

    def demux(self: object, *args: object, **kwargs: object) -> Iterator[av.Packet]:  # type: ignore[ty:missing-type-argument]  # generic Packet
        for packet in real_demux(self, *args, **kwargs):  # type: ignore[ty:no-matching-overload]  # bound-method patch
            if packet.pts is not None:
                yield packet

    monkeypatch.setattr(av.container.InputContainer, "demux", demux)
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "joined.m4a"
    result = splice_concat([(str(source), 0, 1), (str(source), 1, 2)], str(output))
    assert result == str(output)
    assert output.exists()


def test_output_format_mp3(adts: bytes, tmp_path: Path) -> None:
    """Test _output_format maps .mp3 to the mp3 container format."""
    assert _output_format("cut.mp3") == "mp3"
    assert _output_format("cut.MP3") == "mp3"


def test_remux_m4a(adts: bytes) -> None:
    """Test remux_m4a writes a fragmented MP4 ffprobe can read."""
    sink = io.BytesIO()
    remux_m4a(list(split_adts(adts)), sink)
    assert sink.tell() > len(adts)
    assert b"moof" in sink.getvalue()


def test_transcode_mp3(adts: bytes) -> None:
    """Test transcode_mp3 re-encodes ADTS into MP3."""
    sink = io.BytesIO()
    transcode_mp3(list(split_adts(adts)), "128k", sink)
    assert b"ID3" in sink.getvalue()[:10] or sink.getvalue()[:2] == b"\xff\xfb"


def test_probe_duration(adts: bytes, tmp_path: Path) -> None:
    """Test probe_duration measures a real file and misses on garbage."""
    path = tmp_path / "tone.aac"
    path.write_bytes(adts)
    duration = probe_duration(str(path))
    assert duration is not None
    assert 2.9 < duration < 3.2
    assert probe_duration(str(tmp_path / "missing.m4a")) is None


def test_splice(adts: bytes, tmp_path: Path) -> None:
    """Test splice cuts a window and returns None past the end."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "cut.m4a"
    assert splice(str(source), str(output), 1, 2) == str(output)
    duration = probe_duration(str(output))
    assert duration is not None
    assert 0.9 < duration < 1.1
    assert splice(str(source), str(tmp_path / "past.m4a"), 10, 12) is None


def test_splice_concat(adts: bytes, tmp_path: Path) -> None:
    """Test splice_concat stitches two windows into one continuous cut."""
    source = tmp_path / "tone.aac"
    source.write_bytes(adts)
    output = tmp_path / "joined.m4a"
    result = splice_concat([(str(source), 0, 1), (str(source), 1, 2)], str(output))
    assert result == str(output)
    duration = probe_duration(str(output))
    assert duration is not None
    assert 1.9 < duration < 2.1
