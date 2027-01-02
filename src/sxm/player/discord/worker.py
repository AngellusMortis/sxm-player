"""Provide the Discord worker."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any, override

import discord

from sxm.player.discord.audio import AudioPlayer, PlayType
from sxm.player.discord.state import DiscordState
from sxm.player.event_queue import EventMessage, EventTypes
from sxm.player.signals import TerminateInterrupt
from sxm.player.workers.base import ComboLoopedWorker

if TYPE_CHECKING:
    from discord import Activity, TextChannel, VoiceChannel

    from sxm.models import XMChannel

__all__ = ["DiscordWorker"]

# how long a view/carousel message stays before it is refreshed
CAROUSEL_TIMEOUT = 30

# how many presence ticks in a row with voice but nothing playing before
# the bot leaves the channel and restarts
VOICE_TIMEOUT = 5


class DiscordWorker(ComboLoopedWorker):
    """Run the discord.py bot in a supervised worker."""

    NAME = "discord"

    # discord.py setup (login, gateway) runs before readiness, so the
    # parent waits longer than the default startup timeout
    STARTUP_TIMEOUT: float = 60.0

    _state: DiscordState  # type: ignore[ty:incompatible-attribute-override]  # the bot keeps its own richer state view than the base's PlayerState
    _bot: discord.Client
    # set in _setup, once the bot's own event loop is running; before
    # that (or if the bot never logged in) it stays None and every
    # reader must guard against it
    _player: AudioPlayer | None = None
    _output_channel: TextChannel | None = None
    _output_channel_id: int | None = None
    _last_update: float = 0
    _update_interval: float = 5
    _voice_timeout: int = 0
    _pending: tuple[XMChannel, VoiceChannel] | None = None

    def __init__(  # type: ignore[override]  # base takes sxm_status/stream_data/raw_live_data positionally; the bot needs them plus token/description/channels
        self,
        token: str,
        description: str,
        output_channel_id: int | None = None,
        processed_folder: str | None = None,
        channels: list[dict[str, Any]] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)

        # the base sets its own PlayerState from the positional sxm_status/
        # stream_data/raw_live_data; DiscordState is a fresh instance, so
        # those are captured before the base's copy is discarded
        base_state = self._state
        self._state = DiscordState()
        self._state.sxm_running = base_state.sxm_running
        self._state.update_stream_data(base_state.stream_data)
        self._state.set_raw_live(base_state.get_raw_live())
        self._state.update_channels(channels)
        self._state.processed_folder = processed_folder

        self.token = token
        self.description = description
        self._output_channel_id = output_channel_id

        self._bot = discord.Client(
            description=description,
            intents=discord.Intents.default(),
        )

        # the bot's own lifecycle hooks; readiness is when the output
        # channel can be resolved and presence first set
        self._bot.event(self._on_ready)

        # a signal raised while the event-loop task awaits can kill it;
        # keep a reference so asyncio does not log its exception as
        # unretrieved when the task finishes
        self._event_loop_task: asyncio.Task[None] | None = None

    async def _setup(self) -> None:
        """
        Set up the audio player and the event loop task.

        discord.py exposes ``Client.loop`` only once the bot's own event
        loop is running (accessing it earlier raises ``AttributeError``),
        so the loop-dependent setup runs in ``setup_hook`` — discord.py's
        pre-login hook, called inside the running loop — rather than in
        ``__init__``.
        """
        if self._player is not None:
            return
        self._player = AudioPlayer(self.event_queue, self._bot.loop)
        self._event_loop_task = self._bot.loop.create_task(self.event_loop())
        self._event_loop_task.add_done_callback(self._event_loop_finished)

    async def _on_ready(self) -> None:
        """Resolve the output channel and announce readiness."""
        if self._output_channel_id is not None:
            for channel in self._bot.get_all_channels():
                if channel.id == self._output_channel_id:
                    self._output_channel = channel  # type: ignore[ty:invalid-assignment]  # discord.py: get_all_channels yields GuildChannel; the configured id names a TextChannel
                    break

            if self._output_channel is None:
                self._log.warning(
                    f"could not find output channel: {self._output_channel_id}"
                )
            else:
                self._log.info(f"output channel: {self._output_channel.id}")

        user = self._bot.user
        self._log.info(f"logged in as {user} (id: {user.id if user else None})")
        await self._bot_output("Accepting commands")
        # NOTE: the `root_command` param is parsed but unwired until
        # Phase 3 (the MVP slice: audio playback + bot control); the old
        # bot announced the root command name here

        if self._state.sxm_running:
            await self._sxm_running_message()

    @override
    def run(self) -> None:
        self._log.info("Discord bot has started")
        # discord.py's own docs steer async setup into setup_hook; bind it
        # to the worker's setup so the loop-dependent tasks start inside
        # the bot's running loop (see _setup)
        self._bot.setup_hook = self._setup  # type: ignore[method-assign]  # Client declares setup_hook as a plain async method; assigning a bound method keeps the same signature
        try:
            self._bot.run(self.token)
        except (KeyboardInterrupt, TerminateInterrupt):
            # a deliberate stop signalled mid-run: not an error
            self._log.debug("discord interrupted, stopping")
        except Exception:
            # discord.py raises RuntimeError for real misconfiguration
            # (bad token, failed login, gateway problems); log it so the
            # cause survives in the log file instead of dying silently,
            # then let it propagate so the runner notices the death
            self._log.exception("Discord bot run failed")
            raise
        finally:
            self.cleanup()

    @override
    def cleanup(self) -> None:
        # the bot's loop is only set while discord.py is running; once
        # run() exits it is closed, and touching it raises
        # AttributeError ("loop attribute cannot be accessed in
        # non-async contexts"), so every scheduled task is guarded
        try:
            self._bot.loop.create_task(self._bot_output("Music bot shutting down"))
        except AttributeError:
            self._log.debug("bot loop closed, skipping shutdown output")

        # the player exists only once _setup has run; before that there
        # is nothing to clean up
        if self._player is not None:
            try:
                self._player.cleanup()  # type: ignore[ty:unused-coroutine]  # AudioPlayer.cleanup is a coroutine scheduled on the bot loop
                self._bot.loop.create_task(self._player.stop())
            except AttributeError:
                self._log.debug("bot loop closed, skipping player cleanup")

    # -- event handling ----------------------------------------------------

    @override
    def _handle_event(self, event: EventMessage) -> None:
        if event.msg_type == EventTypes.SXM_STATUS:
            self._state.sxm_running = event.msg
        elif event.msg_type == EventTypes.HLS_STREAM_STARTED:
            self._state.update_stream_data(event.msg)
            self._bot.loop.create_task(self._on_stream_started(event.msg))
        elif event.msg_type == EventTypes.UPDATE_METADATA:
            self._state.set_raw_live(event.msg)
        elif event.msg_type == EventTypes.UPDATE_CHANNELS:
            self._state.update_channels(event.msg)
        elif event.msg_type == EventTypes.KILL_HLS_STREAM:
            if self._player is not None:
                self._bot.loop.create_task(self._player.stop(kill_hls=False))
            if event.msg_src == self.name:
                self._pending = None
            elif self._pending is not None and self._state.sxm_running:
                self._bot.loop.create_task(self._reset_live(self._pending))
        else:
            self._log.warning(
                f"Unknown event received: {event.msg_src}, {event.msg_type}"
            )

    async def _on_stream_started(
        self, stream_data: tuple[str | None, str | None]
    ) -> None:
        """React to a new HLS stream: play it unless a file is queued."""
        player = self._player
        if player is None:
            return

        play_type = player.play_type
        if play_type is not None and play_type is not PlayType.LIVE:
            self._log.debug("Ignoring new HLS stream")
            return

        if play_type is PlayType.LIVE:
            await player.stop(disconnect=False)

        if stream_data[0] is not None:
            xm_channel = self._state.get_channel(stream_data[0])
            if xm_channel is not None:
                await player.add_live_stream(xm_channel, stream_data[1])

    # -- presence ----------------------------------------------------------

    async def update(self) -> None:
        """Update the bot's presence and voice state."""
        activity: Activity | None = None
        player = self._player
        if player is None:
            self._voice_timeout = 0
        elif player.is_playing:
            self._voice_timeout = 0
            activity = self._get_activity()
        elif player.voice is not None:
            self._voice_timeout += 1

            if self._voice_timeout > VOICE_TIMEOUT:
                self._log.info("In voice, but nothing is playing, exiting...")
                await player.stop(kill_hls=False)
                if self._pending is not None and self._state.sxm_running:
                    self._log.info("SXM stream disappeared. Restarting...")
                    self._bot.loop.create_task(self._reset_live(self._pending))
        elif player.voice is None and self._bot.user is not None:  # type: ignore[ty:redundant-condition-strict]  # _bot.user is set once the bot is ready; the guard keeps the member lookup honest
            self._voice_timeout = 0

            if len(self._bot.guilds) > 0:
                guild = self._bot.guilds[0]
                member = guild.get_member(self._bot.user.id)
                if member is not None and member.voice is not None:
                    self._log.info("Found old voice channel for bot, leaving...")
                    await member.move_to(None)

        self._log.debug(f"Updating bot's status: {activity}")
        with contextlib.suppress(AttributeError):
            await self._bot.change_presence(activity=activity)

    def _get_activity(self) -> Activity | None:
        """Build the bot's presence activity from the current cut."""
        if self._state.live is not None:
            if self._state.stream_channel is not None:
                xm_channel = self._state.get_channel(self._state.stream_channel)
            else:
                xm_channel = None
            if xm_channel is not None:
                return discord.Activity(
                    type=discord.ActivityType.listening,
                    name=f"SXM {xm_channel.pretty_name}",
                )
            self._log.debug("Could not update status, live is none")
        return None

    # -- helpers -----------------------------------------------------------

    async def _bot_output(self, message: str) -> None:
        """Send a status message to the configured output channel."""
        self._log.info(f"Bot output: {message}")
        if self._output_channel is not None:
            await self._output_channel.send(message)

    async def _sxm_running_message(self) -> None:
        """Announce that SXM is available for streaming."""
        await self._bot_output(
            f"SXM now available for streaming. {len(self._state.channels)} channels "
            "available"
        )

    async def _reset_live(self, pending: tuple[XMChannel, VoiceChannel]) -> None:
        """Restart the live stream for a pending channel."""
        player = self._player
        if player is not None:
            await player.stop(kill_hls=False)
            await player.cleanup()
        rebuilt = AudioPlayer(self.event_queue, self._bot.loop)
        self._player = rebuilt
        await asyncio.sleep(10)
        await rebuilt.set_voice(pending[1])
        await rebuilt.add_live_stream(pending[0])

    def _event_loop_finished(self, task: asyncio.Task[None]) -> None:
        """Consume the event-loop task's exception so asyncio does not log it."""
        exc = task.exception()
        if isinstance(exc, (KeyboardInterrupt, TerminateInterrupt)):
            # a deliberate stop signalled mid-loop: not an error
            self._log.debug("discord event loop interrupted, stopping")

    async def event_loop(self) -> None:
        """Run the event loop, restarting on error."""
        while True:
            try:
                await self._event_loop()
            except (KeyboardInterrupt, TerminateInterrupt):
                # a deliberate stop signalled mid-loop: not an error
                self._log.debug("discord event loop interrupted, stopping")
                return
            except Exception:  # noqa: BLE001
                self._log.exception("Error doing event loop!")
                await asyncio.sleep(5)

    async def _event_loop(self) -> None:
        """One pass of the event loop."""
        while not self.shutdown_event.is_set():
            was_connected = self._state.sxm_running

            for queue in self._event_queues:
                event = queue.safe_get()

                if event:
                    self._log.debug(
                        f"Received event: {event.msg_src}, {event.msg_type.name}"
                    )
                    self._handle_event(event)

            if self._state.sxm_running and not was_connected:
                await self._sxm_running_message()
                if self._pending is not None:
                    await self._bot_output(
                        "Automatically resuming previous channel: "
                        f"`{self._pending[0].id}`"
                    )
                    await self._reset_live(self._pending)
            elif not self._state.sxm_running and was_connected:
                await self._bot_output(
                    "Connection to SXM was lost. Will automatically reconnect"
                )
                player = self._player
                if (
                    player is not None
                    and player.is_playing
                    and player.play_type == PlayType.LIVE
                ):
                    await player.stop(disconnect=False)

            if time.monotonic() > (self._last_update + self._update_interval):
                await self.update()
                self._last_update = time.monotonic()

            await asyncio.sleep(0.1)
