"""Test the PyAV recorder in sxm.player.av."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self, override

import av
import pytest

from sxm.player.av import AvRecorder
from tests._adts import adts_bytes

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


# a 3s 44100 Hz mono AAC tone, generated once per session with PyAV
@pytest.fixture(scope="session", name="adts")
def adts_fixture() -> bytes:
    """3s 44100 Hz ADTS fixture generated with PyAV."""
    return adts_bytes(44100, 3)


# a fake packet: only the attributes AvRecorder touches
class FakePacket:
    """A packet carrying only the attributes AvRecorder reads."""

    def __init__(
        self,
        pts: int | None,
        dts: int | None = None,
        duration: int = 1024,
    ) -> None:
        self.pts = pts
        self.dts = dts
        self.duration = duration
        self.stream: object = None


class FakeSource:
    """Stand-in for an InputContainer, demuxing preset packets."""

    def __init__(self, packets: list[FakePacket], stream: object) -> None:
        self._packets = packets
        self.streams = type("S", (), {"audio": [stream]})()

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(self, *args: object) -> None:
        """Exit the context manager."""

    def demux(self, audio: int | None = None) -> Iterator[FakePacket]:
        """Yield the preset packets."""
        yield from self._packets


class FakeContainer:
    """Stand-in for an OutputContainer, recording muxed packets."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.muxed: list[object] = []
        self.closed = False

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(self, *args: object) -> None:
        """Exit the context manager."""
        self.close()

    def close(self) -> None:
        """Mark the container closed."""
        self.closed = True

    def add_stream_from_template(self, stream: object) -> object:
        """Return a dummy destination stream."""
        return type("Dst", (), {"__repr__": lambda self: f"dst({stream!r})"})()

    def mux(self, packet: object) -> None:
        """Record a muxed packet."""
        self.muxed.append(packet)


@pytest.fixture(name="fake_av")
def fake_av_fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """Patch av.open to return fake source/containers for AvRecorder."""
    opened: list[Any] = []

    def fake_open(url: str, mode: str, **kwargs: object) -> object:
        if mode == "r":
            source = FakeSource(
                [
                    FakePacket(0, 0, 1024),
                    FakePacket(1024, 1024, 1024),
                    FakePacket(2048, 2048, 1024),
                ],
                stream=object(),
            )
            opened.append(source)
            return source
        container = FakeContainer(url)
        opened.append(container)
        return container

    monkeypatch.setattr(av, "open", fake_open)
    return opened, fake_open


def test_output_format() -> None:
    """Test _output_format maps URL suffixes to container formats."""
    assert AvRecorder._output_format("http://x/out.ts") == "mpegts"
    assert AvRecorder._output_format("udp://225.0.0.1:1234") == "mpegts"
    assert AvRecorder._output_format("unix:/tmp/x.sock") == "mpegts"
    assert AvRecorder._output_format("http://x/out.mp3") == "mp3"
    assert AvRecorder._output_format("http://x/out.m4a") == "mp4"
    assert AvRecorder._output_format("http://x/out.mp4") == "mp4"
    assert AvRecorder._output_format("http://x/out.mov") == "mp4"
    assert AvRecorder._output_format("http://x/out.aac") == "adts"


def test_rebase_zero_duration() -> None:
    """Test _rebase fills a zero-duration packet's duration from its successor."""
    held = FakePacket(100, 100, 0)
    successor = FakePacket(200, 200, 1024)
    assert AvRecorder._rebase(held, successor, None) == 99  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.duration == 1024
    assert held.pts == 99
    assert held.dts == 99


def test_rebase_zero_duration_no_successor() -> None:
    """Test _rebase defaults a trailing zero-duration packet to 2089."""
    held = FakePacket(100, 100, 0)
    assert AvRecorder._rebase(held, None, None) == 99  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.duration == 2089


def test_rebase_zero_duration_prev() -> None:
    """Test _rebase steps back only one tick past the previous packet."""
    held = FakePacket(100, 100, 0)
    successor = FakePacket(200, 200, 1024)
    assert AvRecorder._rebase(held, successor, 99) == 100  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.pts == 100


def test_rebase_zero_duration_no_dts() -> None:
    """Test _rebase leaves a None dts alone on a zero-duration packet."""
    held = FakePacket(100, None, 0)
    successor = FakePacket(200, 200, 1024)
    assert AvRecorder._rebase(held, successor, None) == 99  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.dts is None


def test_rebase_duplicate_pts() -> None:
    """Test _rebase bumps a duplicate PTS one tick past the previous."""
    held = FakePacket(100, 100, 1024)
    assert AvRecorder._rebase(held, None, 100) == 101  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.pts == 101
    assert held.dts == 101


def test_rebase_duplicate_pts_no_dts() -> None:
    """Test _rebase leaves a None dts alone on a duplicate PTS."""
    held = FakePacket(100, None, 1024)
    assert AvRecorder._rebase(held, None, 100) == 101  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.dts is None


def test_rebase_unchanged() -> None:
    """Test _rebase keeps a strictly increasing packet as-is."""
    held = FakePacket(200, 200, 1024)
    assert AvRecorder._rebase(held, None, 100) == 200  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet
    assert held.pts == 200


def test_rebase_none_pts() -> None:
    """Test _rebase returns prev_pts when the held packet has no PTS."""
    held = FakePacket(None, None, 1024)
    assert AvRecorder._rebase(held, None, 100) == 100  # type: ignore[ty:invalid-argument-type]  # FakePacket stands in for Packet


def test_iter_packets_yields_all() -> None:
    """Test _iter_packets rebases and yields every packet."""
    recorder = AvRecorder("input", [])
    source = FakeSource(
        [FakePacket(0, 0), FakePacket(1024, 1024), FakePacket(2048, 2048)],
        stream=object(),
    )
    packets = list(recorder._iter_packets(source))  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer
    assert [packet.pts for packet in packets] == [0, 1024, 2048]


def test_iter_packets_stop() -> None:
    """Test _iter_packets stops once the stop event is set."""
    recorder = AvRecorder("input", [])
    recorder._stop.set()
    source = FakeSource([FakePacket(0, 0), FakePacket(1024, 1024)], stream=object())
    assert list(recorder._iter_packets(source)) == []  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer


def test_iter_packets_none_pts() -> None:
    """Test _iter_packets returns on a packet with no PTS."""
    recorder = AvRecorder("input", [])
    source = FakeSource([FakePacket(None, None)], stream=object())
    assert list(recorder._iter_packets(source)) == []  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer


def test_iter_packets_trailing_stop() -> None:
    """Test _iter_packets drops the held packet once stopped."""
    recorder = AvRecorder("input", [])
    source = FakeSource([FakePacket(0, 0)], stream=object())
    recorder._stop.set()
    assert list(recorder._iter_packets(source)) == []  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer


def test_iter_packets_stop_after_last() -> None:
    """Test _iter_packets drops the held packet when stop sets mid-iteration."""
    recorder = AvRecorder("input", [])

    class StopSource(FakeSource):
        @override
        def demux(self, audio: int | None = None) -> Iterator[FakePacket]:
            yield FakePacket(0, 0)
            yield FakePacket(1024, 1024)
            recorder._stop.set()

    source = StopSource([], stream=object())
    assert [packet.pts for packet in recorder._iter_packets(source)] == [0]  # type: ignore[ty:invalid-argument-type]  # FakeSource stands in for InputContainer


def test_loop_copy(fake_av: tuple[Any, Any]) -> None:
    """Test _loop copies packets to every output container."""
    recorder = AvRecorder("input", ["out1.ts", "out2.ts"])
    recorder._loop()
    containers = [item for item in fake_av[0] if isinstance(item, FakeContainer)]
    assert len(containers) == 2
    assert all(container.closed for container in containers)
    assert all(len(container.muxed) == 3 for container in containers)


def test_loop_error_recorded() -> None:
    """Test _run records an FFmpegError and clears _alive."""
    recorder = AvRecorder("input", [])
    recorder._loop = lambda: (_ for _ in ()).throw(av.error.FFmpegError(1, "boom"))
    recorder._run()
    assert recorder.read_errors() == ["[Errno 1] boom\n"]
    assert recorder.read_errors() == []
    assert not recorder.is_alive()


def test_loop_mp3_output(fake_av: tuple[Any, Any]) -> None:
    """Test _loop dispatches to _transcode_mp3 when mp3_output is set."""
    recorder = AvRecorder("input", [], mp3_output="out.mp3")
    seen: list[tuple[Any, ...]] = []
    recorder._transcode_mp3 = lambda *args: seen.append(args)  # type: ignore[ty:invalid-assignment]  # stubbed for dispatch test
    recorder._loop()
    assert len(seen) == 1


def test_start_stop(fake_av: tuple[Any, Any]) -> None:
    """Test start runs the loop on a thread and stop joins it."""
    recorder = AvRecorder("input", ["out.ts"])
    recorder.start()
    recorder.stop()
    assert not recorder.is_alive()


def test_stop_without_start() -> None:
    """Test stop with no thread is a no-op."""
    recorder = AvRecorder("input", [])
    recorder.stop()


def test_transcode_mp3_real(adts: bytes, tmp_path: Path) -> None:
    """Test _transcode_mp3 decodes and re-encodes real AAC packets."""
    mp3_output = tmp_path / "out.mp3"
    recorder = AvRecorder("input", [], mp3_output=str(mp3_output))
    (tmp_path / "tone.aac").write_bytes(adts)
    with av.open(tmp_path / "tone.aac", "r", format="aac") as source:
        stream = source.streams.audio[0]
        ts_output = tmp_path / "out.ts"
        with av.open(str(ts_output), "w", format="mpegts") as container:
            recorder._transcode_mp3(
                source,
                stream,
                [container.add_stream_from_template(stream)],
                [container],
            )
    assert mp3_output.exists()
    assert mp3_output.stat().st_size > 0


def test_transcode_mp3_skips_non_audio_frames(
    adts: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test _transcode_mp3 skips frames that are not AudioFrames."""
    mp3_output = tmp_path / "out.mp3"
    recorder = AvRecorder("input", [], mp3_output=str(mp3_output))
    (tmp_path / "tone.aac").write_bytes(adts)
    with av.open(tmp_path / "tone.aac", "r", format="aac") as source:
        stream = source.streams.audio[0]
        real_codec = av.CodecContext.create(stream.codec_context.name, "r")
        video_frame = av.VideoFrame(64, 64, "yuv420p")

        class FakeCodec:
            def decode(self, packet: object) -> Iterator[object]:
                yield video_frame
                yield from real_codec.decode(packet)  # type: ignore[ty:invalid-argument-type]  # object stands in for Packet

        monkeypatch.setattr(
            av.CodecContext, "create", lambda *args, **kwargs: FakeCodec()
        )
        recorder._transcode_mp3(source, stream, [], [])
    assert mp3_output.exists()


def test_read_errors_drains() -> None:
    """Test read_errors drains the captured lines under the lock."""
    recorder = AvRecorder("input", [])
    recorder._record_error("line one")
    recorder._record_error("line two")
    assert recorder.read_errors() == ["line one\n", "line two\n"]
    assert recorder.read_errors() == []
