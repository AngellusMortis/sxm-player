"""Tests for the Discord worker core."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from discord import (
    ActivityType,
    Client,
    TextChannel,
    VoiceChannel,
    VoiceClient,
)

from sxm.models import XMChannel
from sxm.player.discord.audio import AudioPlayer
from sxm.player.discord.worker import VOICE_TIMEOUT, DiscordWorker
from sxm.player.event_queue import EventMessage, EventTypes, Queue
from sxm.player.signals import SharedFlag, TerminateInterrupt

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator

FAKE_TOKEN = "fake-token"
FAKE_DESCRIPTION = "test description"


def _channel_payload() -> dict[str, Any]:
    """Build a raw channel payload XMChannel.from_dict accepts."""
    return {
        "entity": {
            "id": "chan-guid",
            "texts": {"title": {"default": "Octane"}, "slug": {"default": "octane"}},
        },
        "decorations": {"channelNumber": 23},
    }


def _live_payload() -> dict[str, Any]:
    """Build a raw live-metadata payload XMLiveChannel.from_dict accepts."""
    return {
        "id": "live-guid",
        "items": [
            {
                "id": "cut-guid",
                "name": "Song Name",
                "artistName": "Artist Name",
                "cutFlags": ["SONG"],
                "timestamp": datetime.now(UTC).isoformat(),
            },
        ],
    }


@pytest.fixture(name="discord_worker")
def discord_worker_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[DiscordWorker]:
    """Build a DiscordWorker with a mocked discord.py client."""
    fake_client = MagicMock(spec=Client)
    fake_client.user = None
    fake_client.guilds = []
    fake_client.change_presence = AsyncMock()
    fake_client.loop = MagicMock(spec=asyncio.AbstractEventLoop)

    # the worker schedules tasks on the bot loop; a mock records them
    # without needing a running loop
    monkeypatch.setattr(
        "sxm.player.discord.worker.discord.Client",
        lambda **_kwargs: fake_client,
    )

    with monkeypatch.context() as context:
        # _audio_player blocks on the queue forever; keep it out of the
        # worker's lifetime
        context.setattr(
            "sxm.player.discord.audio.AudioPlayer._audio_player",
            AsyncMock(),
        )
        worker = DiscordWorker(
            FAKE_TOKEN,
            FAKE_DESCRIPTION,
            startup_event=SharedFlag(),
            shutdown_event=SharedFlag(),
            local_shutdown_event=SharedFlag(),
            event_queue=MagicMock(spec=Queue),
            sxm_status_queue=MagicMock(spec=Queue),
            hls_stream_queue=MagicMock(spec=Queue),
            sxm_status=False,
            stream_data=(None, None),
            raw_live_data=(None, None, None, None),
        )
        # the fixture's loop is a mock, so setup runs outside a real loop;
        # the player and event-loop task exist for tests that need them
        asyncio.run(worker._setup())
        yield worker


def test_discord_worker_init_does_not_touch_bot_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test DiscordWorker construction does not touch the bot's loop."""

    class LooplessClient:
        def event(
            self, coro: Callable[[], Coroutine[Any, Any, None]]
        ) -> Callable[[], Coroutine[Any, Any, None]]:
            return coro

        def __getattr__(self, name: str) -> object:
            if name == "loop":
                msg = "loop attribute cannot be accessed in non-async contexts"
                raise AttributeError(msg)
            raise AttributeError(name)

    monkeypatch.setattr(
        "sxm.player.discord.worker.discord.Client",
        lambda **_kwargs: LooplessClient(),
    )

    worker = DiscordWorker(
        FAKE_TOKEN,
        FAKE_DESCRIPTION,
        startup_event=SharedFlag(),
        shutdown_event=SharedFlag(),
        local_shutdown_event=SharedFlag(),
        event_queue=MagicMock(spec=Queue),
        sxm_status_queue=MagicMock(spec=Queue),
        hls_stream_queue=MagicMock(spec=Queue),
        sxm_status=False,
        stream_data=(None, None),
        raw_live_data=(None, None, None, None),
    )

    assert worker._player is None


def test_discord_worker_setup_builds_player_and_schedules_event_loop(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker setup builds the player and schedules the loop."""
    asyncio.run(discord_worker._setup())

    create_task = discord_worker._bot.loop.create_task
    # the mock's call record exposes the coroutine it wraps, whose
    # __name__ is the wrapped function's name
    scheduled = [
        call.args[0].__name__
        for call in create_task.call_args_list  # type: ignore[ty:missing-attribute]  # the mocked loop's create_task is a MagicMock, not the real bound method
    ]
    assert "event_loop" in scheduled


def test_discord_worker_run_binds_setup_hook(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker run binds the worker setup as the bot's hook."""
    discord_worker._bot.run = MagicMock(  # type: ignore[method-assign]  # the mock replaces the real blocking run with a controlled side effect
        side_effect=KeyboardInterrupt,
    )

    discord_worker.run()

    assert discord_worker._bot.setup_hook == discord_worker._setup


def test_discord_worker_builds_state_from_kwargs(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker builds its state from the worker kwargs."""
    assert discord_worker._state.sxm_running is False
    assert discord_worker._state.stream_data == (None, None)
    assert discord_worker._state.get_raw_live() == (
        None,
        None,
        None,
        None,
    )
    assert discord_worker.token == FAKE_TOKEN
    assert discord_worker.description == FAKE_DESCRIPTION


def test_discord_worker_handle_event_sxm_status(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker handles an SXM_STATUS event."""
    event = EventMessage("test-src", EventTypes.SXM_STATUS, True)

    with caplog.at_level(logging.WARNING):
        discord_worker._handle_event(event)

    assert discord_worker._state.sxm_running is True
    assert "Unknown event received" not in caplog.text


def test_discord_worker_handle_event_update_channels(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker handles an UPDATE_CHANNELS event."""
    event = EventMessage("test-src", EventTypes.UPDATE_CHANNELS, [_channel_payload()])
    discord_worker._handle_event(event)

    assert [channel.name for channel in discord_worker._state.channels] == ["Octane"]


def test_discord_worker_handle_event_update_metadata(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker handles an UPDATE_METADATA event."""
    event = EventMessage(
        "test-src",
        EventTypes.UPDATE_METADATA,
        (
            datetime.now(UTC),
            timedelta(minutes=5),
            _live_payload(),
            timedelta(minutes=1),
        ),
    )
    discord_worker._handle_event(event)

    assert discord_worker._state.live is not None
    assert discord_worker._state.live.song_cuts[0].cut.title == "Song Name"


def test_discord_worker_handle_event_hls_stream_started(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker handles an HLS_STREAM_STARTED event."""
    event = EventMessage("test-src", EventTypes.HLS_STREAM_STARTED, ("ch1", "http://x"))
    discord_worker._handle_event(event)

    assert discord_worker._state.stream_data == ("ch1", "http://x")


def test_discord_worker_handle_event_kill_hls_stream_from_other_src(
    discord_worker: DiscordWorker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test DiscordWorker ignores an HLS kill aimed at another worker."""
    event = EventMessage("other-src", EventTypes.KILL_HLS_STREAM, None)
    reset_live = AsyncMock()
    monkeypatch.setattr(discord_worker, "_reset_live", reset_live)
    discord_worker._state.sxm_running = True
    xm_channel = MagicMock(spec=XMChannel)
    voice_channel = MagicMock(spec=VoiceChannel)
    pending: tuple[Any, Any] = (xm_channel, voice_channel)
    discord_worker._pending = pending  # type: ignore[assignment]  # the worker only ever reads ._pending, which accepts this tuple shape

    discord_worker._handle_event(event)

    reset_live.assert_not_awaited()
    assert discord_worker._pending == pending


def test_discord_worker_handle_event_unknown_warns(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker warns on an unknown event."""
    event = EventMessage("test-src", EventTypes.RESET_SXM, None)
    discord_worker._handle_event(event)

    assert "Unknown event received" in caplog.text


def test_discord_worker_get_activity_returns_none_without_live(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker returns no activity when there is no live metadata."""
    assert discord_worker._get_activity() is None


def test_discord_worker_get_activity_builds_listening_activity(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker builds a listening activity from the live metadata."""
    discord_worker._state.set_raw_live((datetime.now(UTC), None, _live_payload(), None))
    discord_worker._state.update_channels([_channel_payload()])
    discord_worker._state.update_stream_data(("octane", "http://x"))

    activity = discord_worker._get_activity()

    assert activity is not None
    assert activity.type == ActivityType.listening
    assert activity.name == "SXM #23 Octane"


def test_discord_worker_bot_output_without_channel_logs(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker logs bot output when no output channel is set."""
    with caplog.at_level(logging.INFO):
        asyncio.run(discord_worker._bot_output("hello"))

    assert "Bot output: hello" in caplog.text


def test_discord_worker_bot_output_with_channel_sends(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker sends bot output to the configured output channel."""
    channel = MagicMock(spec=TextChannel)
    channel.send = AsyncMock()
    discord_worker._output_channel = channel

    asyncio.run(discord_worker._bot_output("hello"))

    channel.send.assert_awaited_once_with("hello")


def test_discord_worker_cleanup_schedules_shutdown_messages(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker cleanup schedules the shutdown tasks."""
    discord_worker.cleanup()

    create_task = discord_worker._bot.loop.create_task
    # the mock's call record exposes the coroutine it wraps, whose
    # __name__ is the wrapped function's name
    scheduled = [
        call.args[0].__name__
        for call in create_task.call_args_list  # type: ignore[ty:missing-attribute]  # the mocked loop's create_task is a MagicMock, not the real bound method
    ]
    assert "event_loop" in scheduled
    assert "_bot_output" in scheduled


def test_discord_worker_run_swallows_interrupts(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker run swallows interrupt exceptions."""
    discord_worker._bot.run = MagicMock(  # type: ignore[method-assign]  # the mock replaces the real blocking run with a controlled side effect
        side_effect=KeyboardInterrupt,
    )

    with caplog.at_level(logging.DEBUG):
        discord_worker.run()

    assert "discord interrupted, stopping" in caplog.text


def test_discord_worker_run_logs_runtime_error(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker run logs and re-raises a discord.py RuntimeError."""
    discord_worker._bot.run = MagicMock(  # type: ignore[method-assign]  # the mock replaces the real blocking run with a controlled side effect
        side_effect=RuntimeError("bad token"),
    )

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="bad token"):
        discord_worker.run()

    assert "Discord bot run failed" in caplog.text


def test_discord_worker_run_logs_and_raises_other_exceptions(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker run logs and re-raises an unexpected exception."""
    discord_worker._bot.run = MagicMock(  # type: ignore[method-assign]  # the mock replaces the real blocking run with a controlled side effect
        side_effect=ValueError("boom"),
    )

    with caplog.at_level(logging.ERROR), pytest.raises(ValueError, match="boom"):
        discord_worker.run()

    assert "Discord bot run failed" in caplog.text


def test_discord_worker_event_loop_exit_swallows_interrupt(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker event loop exits quietly on an interrupt."""
    discord_worker.shutdown_event.set()

    async def raise_interrupt() -> None:
        raise TerminateInterrupt

    discord_worker._event_loop = raise_interrupt  # type: ignore[method-assign]  # the test replaces the blocking loop pass with a controlled side effect

    with caplog.at_level(logging.DEBUG):
        asyncio.run(discord_worker.event_loop())

    assert "discord event loop interrupted, stopping" in caplog.text


def test_discord_worker_event_loop_finished_consumes_task_exception(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker consumes the event-loop task's interrupt on completion."""

    async def interrupted() -> None:
        raise TerminateInterrupt

    async def run() -> None:
        task = asyncio.create_task(interrupted())
        # gather with return_exceptions waits for the task to complete
        # and swallows its exception, so the task is finished when the
        # done callback runs
        await asyncio.gather(task, return_exceptions=True)
        discord_worker._event_loop_finished(task)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert "discord event loop interrupted, stopping" in caplog.text


def test_discord_worker_cleanup_survives_closed_loop(
    discord_worker: DiscordWorker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test DiscordWorker cleanup does not raise when the bot loop is closed."""
    closed_loop = MagicMock(spec=asyncio.AbstractEventLoop)
    closed_loop.create_task.side_effect = AttributeError(
        "loop attribute cannot be accessed in non-async contexts"
    )
    discord_worker._bot.loop = closed_loop
    player = MagicMock(spec=AudioPlayer)
    player.cleanup = MagicMock()
    player.stop = MagicMock()
    discord_worker._player = player

    with caplog.at_level(logging.DEBUG):
        discord_worker.cleanup()

    assert "bot loop closed, skipping shutdown output" in caplog.text
    assert "bot loop closed, skipping player cleanup" in caplog.text


def test_discord_worker_reset_live_rebuilds_player(
    discord_worker: DiscordWorker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test DiscordWorker reset_live rebuilds the audio player."""
    channel = MagicMock(spec=XMChannel)
    channel.id = "octane"
    voice_channel = MagicMock(spec=VoiceChannel)
    pending: tuple[Any, Any] = (channel, voice_channel)
    fake_player = MagicMock()
    fake_player.stop = AsyncMock()
    fake_player.cleanup = AsyncMock()
    fake_player.set_voice = AsyncMock()
    fake_player.add_live_stream = AsyncMock()

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(
        "sxm.player.discord.worker.asyncio.sleep",
        fake_sleep,
    )
    # _reset_live rebuilds the player via the AudioPlayer name in the
    # worker module; the mock stands in for the rebuilt instance
    monkeypatch.setattr(
        "sxm.player.discord.worker.AudioPlayer",
        MagicMock(return_value=fake_player),
    )

    async def run_reset() -> None:
        await discord_worker._reset_live(pending)

    asyncio.run(run_reset())

    assert discord_worker._player is fake_player
    fake_player.set_voice.assert_awaited_once_with(pending[1])
    fake_player.add_live_stream.assert_awaited_once_with(pending[0])


def test_discord_worker_update_sets_presence_when_idle(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker updates presence with no activity when nothing is playing."""
    assert discord_worker._player is not None
    discord_worker._player._voice = MagicMock(spec=VoiceClient)
    discord_worker._player._voice.is_playing.return_value = False

    asyncio.run(discord_worker.update())

    discord_worker._bot.change_presence.assert_awaited_once_with(  # type: ignore[ty:missing-attribute]  # the mocked Client's change_presence is an AsyncMock, not the real method
        activity=None
    )


def test_discord_worker_update_leaves_stale_voice(
    discord_worker: DiscordWorker,
) -> None:
    """Test DiscordWorker stops the audio player after repeated idle updates."""
    voice = MagicMock(spec=VoiceClient)
    voice.is_playing.return_value = False
    assert discord_worker._player is not None
    discord_worker._player._voice = voice
    # update() counts up on the worker before it acts: one tick past
    # the timeout
    discord_worker._voice_timeout = VOICE_TIMEOUT + 1
    stop = AsyncMock()
    discord_worker._player.stop = stop  # type: ignore[method-assign]  # the test replaces the real stop coroutine with a controlled side effect

    asyncio.run(discord_worker.update())

    stop.assert_awaited_once_with(kill_hls=False)
    discord_worker._bot.change_presence.assert_awaited_once_with(  # type: ignore[ty:missing-attribute]  # the mocked Client's change_presence is an AsyncMock, not the real method
        activity=None
    )
