"""Provide sync and async SXM clients."""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import Future
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast

import anyio
import httpx
from anyio.from_thread import BlockingPortal
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_fixed,
)

from sxm.models import ChannelType, QualitySize, XMChannel
from sxm.utils import ensure_event_loop

from . import cache, catalog, episode, linear, now_playing, playback, shows, xtra
from .episode import EpisodePlaybackState
from .linear import LinearPlaybackState
from .session import SXMSession
from .storage import current_profile
from .xtra import XtraPlaybackState

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable, Iterator
    from types import TracebackType

    from .catalog import ChannelSortFilter, ChannelTypeFilter
    from .credentials import Credentials

__all__ = ["SXMClient", "SXMClientAsync", "SegmentRetrievalException"]


# shortest gap in seconds between live metadata refreshes: well under a
# segment (about 10 s) so that every playlist reload brings fresh data
LIVE_UPDATE_INTERVAL = 5


T = TypeVar("T")


class _SyncLoop:
    """
    One event loop in a background thread for the sync client's calls.

    Every sync call runs on this same loop, so the HTTP session keeps its
    connections open between calls. A loop per call made each request pay a
    fresh connection handshake and leaked its thread and loop.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._portal: BlockingPortal | None = None
        self._pid: int | None = None

    def _ensure(self) -> BlockingPortal:
        pid = os.getpid()
        if self._pid != pid:
            # a forked child does not inherit the portal's thread or lock state
            self._lock = threading.Lock()
        with self._lock:
            if self._pid != pid:
                self._portal = None
                self._pid = pid
            if self._portal is None:
                ready: Future[Any] = Future()

                async def run_portal() -> None:
                    async with BlockingPortal() as portal:
                        ready.set_result(portal)
                        await portal.sleep_until_stopped()

                def run() -> None:
                    try:
                        anyio.run(run_portal)
                    except BaseException as exc:  # noqa: BLE001
                        if not ready.done():
                            ready.set_exception(exc)

                threading.Thread(target=run, name="sxm-sync-loop", daemon=True).start()
                self._portal = cast("BlockingPortal", ready.result())
            return self._portal

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine on the portal's loop, blocking until it returns."""

        async def await_coro() -> T:
            return await coro

        return self._ensure().call(await_coro)


_sync_loop = _SyncLoop()


def _drain(generator: AsyncGenerator[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Drives an async generator from sync code, on the sync client's loop."""

    async def step() -> tuple[bool, dict[str, Any] | None]:
        try:
            return True, await generator.asend(None)
        except StopAsyncIteration:
            return False, None

    try:
        while True:
            more, item = _sync_loop.run(step())
            if not more:
                return
            yield cast("dict[str, Any]", item)
    finally:
        _sync_loop.run(generator.aclose())


class SXMError(Exception):
    """Base class for all other SXM Errors."""


class SegmentRetrievalException(SXMError):  # noqa: N818
    """failed to get HLS segment because its stream urls lapsed."""


class SXMClientAsync:
    """
    Class to interface with SXM api and access HLS.

    live streams of audio.

    Parameters
    ----------
    credentials : Credentials | None
        Stored passwordless credentials from `sxm auth login`
    quality : QualitySize
        Quality of the HLS streams. Defaults to `QualitySize.LARGE_256k`
    user_agent : Optional[str]
        User Agent string to use for making requests to SXM. If `None` is
        passed, it will attempt to generate one based on real browser usage
        data. Defaults to `None`.
    update_handler : Optional[Callable[[dict], None]]
        Callback to be called whenever a playlist updates and new
        Live Channel data is retrieved. Defaults to `None`.
    channel_cache : bool
        Persist the channel lineup to an on-disk cache under the storage
        root (see `sxm.api.storage`) and serve it back until the scope's
        TTL has passed, instead of walking the paged catalog. Defaults
        to `False`.
    channel_cache_scope : str
        Which cache scope (and its TTL) the channel cache uses. Defaults
        to `"cli"` (24h TTL); the HTTP server uses `"http"` (1h TTL).

    Attributes
    ----------
    is_logged_in : bool
        Returns if the client holds an unexpired authenticated session
        token for the account
    channels : Dict[str, XMChannel]
        Retrieves and returns every `XMChannel` available to the logged
        in account as a dict keyed by channel `guid`, insertion-ordered
        by channel number
    favorite_channels : Dict[str, XMChannel]
        The same guid-keyed dict, filtered down to the channels saved to
        the account's library
    offset : Optional[dt.timedelta]
        Latest clock offset measured by the metronome background
        task; None until the first measurement completes

    """

    last_renew: float | None
    update_handler: Callable[[dict[str, Any]], None] | None
    update_interval: int
    stream_quality: QualitySize

    _channels: dict[str, XMChannel] | None
    _use_primary: bool
    # HTTP session with SXM and the login behind its requests
    _session: SXMSession
    # linear playback state, keyed by channel guid
    _linear_states: dict[str, LinearPlaybackState]
    # XTRA playback state, keyed by channel guid
    _xtra_states: dict[str, XtraPlaybackState]
    # on-demand episode playback state, keyed by episode guid
    _episode_states: dict[str, EpisodePlaybackState]
    # AES-128 keys for stream segments, keyed by key id
    _playback_keys: dict[str, bytes]

    def __init__(
        self,
        *,
        quality: QualitySize = QualitySize.LARGE_256k,
        user_agent: str | None = None,
        update_handler: Callable[[dict[str, Any]], None] | None = None,
        channel_cache: bool = False,
        channel_cache_scope: str = "cli",
        _metronome: bool = True,
        credentials: Credentials | None = None,
        refresh_owner: bool = True,
    ) -> None:
        ensure_event_loop()

        self._log = logging.getLogger(__name__)
        self._log.debug(
            "client initialized (pid %s, worker %s): auth profile %s, credentials %s",
            os.getpid(),
            threading.current_thread().name,
            current_profile(),
            "passed" if credentials is not None else "loaded from store",
        )

        # the metronome task that tracks the server clock offset only runs
        # for directly-owned async clients; the sync wrapper turns it off
        # and callers poll `get_offset` themselves when they need it
        self._session = SXMSession(
            user_agent,
            metronome=_metronome,
            credentials=credentials,
            refresh_owner=refresh_owner,
        )
        # playback state; deliberately not cleared by reset_session so a
        # mid-stream session reset does not wipe what players are reading
        self._linear_states = {}
        self._xtra_states = {}
        self._episode_states = {}
        self._playback_keys = {}

        self.stream_quality = quality

        # when set, `get_channels` serves the lineup from the on-disk
        # cache and keeps the entry fresh, so quick lookups (the CLI's
        # `sxm channels` commands) do not walk the paged catalog
        self._channel_cache = channel_cache
        self._channel_cache_scope = channel_cache_scope

        # lineup map of channel guid -> XMChannel, insertion-ordered
        # by channel number, built once after the catalog first loads
        self._channels: dict[str, XMChannel] | None = None
        # flat lookup of every channel's `normalized_names` key to the
        # channel's guid, built once after the channel list first loads
        self._channel_lookup: dict[str, str] | None = None
        self._use_primary = True

        # monotonic time live channel data was last refreshed, and the
        # seconds between refreshes while a playlist keeps being fetched
        self.last_renew = None
        self.update_interval = LIVE_UPDATE_INTERVAL

        # hook function to call whenever the playlist updates
        self.update_handler = update_handler

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the async context manager, closing the session."""
        await self.close_session()

    @property
    def is_logged_in(self) -> bool:
        """Whether the client holds an unexpired authenticated session token."""
        return self._session.is_logged_in

    @property
    def offset(self) -> dt.timedelta | None:
        """Latest clock offset measured by the metronome background task."""
        return self._session.offset

    @property
    async def channels(self) -> dict[str, XMChannel]:
        """Cached channel lineup as a dict keyed by channel `guid`."""
        return await self.load_channels()

    async def load_channels(self) -> dict[str, XMChannel]:
        """Load the channel lineup, caching it after the first fetch."""
        if self._channels is not None:
            return self._channels

        # includes XTRA channels so `get_channel` can resolve them for
        # playback too; channel numbers >= 1000 keep them sorted to the
        # end of the lineup
        channels = await self.get_channels(xtra_channels=True)

        # an empty catalog is not cached so a later call can retry
        if len(channels) == 0:
            return {}

        # the catalog only says which channels are favorites when it is
        # asked for the account's library
        parsed = [XMChannel.from_dict(channel) for channel in channels]
        await self._mark_favorites(parsed)
        parsed.sort(key=lambda x: int(x.channel_number))

        # keyed by guid: guids identify a channel across lineup
        # refreshes in a way ids do not; first channel in lineup order
        # wins a colliding guid
        self._channels = {}
        for channel in parsed:
            self._channels.setdefault(channel.guid, channel)

        return self._channels

    @property
    async def favorite_channels(self) -> dict[str, XMChannel]:
        """Favorite channels as a dict keyed by channel `guid`."""
        return await self.load_favorite_channels()

    async def load_favorite_channels(self) -> dict[str, XMChannel]:
        """Load the favorite channels, caching them after the first fetch."""
        return {
            guid: channel
            for guid, channel in (await self.load_channels()).items()
            if channel.is_favorite
        }

    async def _mark_favorites(self, channels: Iterable[XMChannel]) -> None:
        """
        Set `is_favorite` from the account's library.

        the catalog only says which channels are favorites when it is
        asked for the account's library, so the lineup load marks them
        here; favorites always come from that live request, whether the
        catalog itself came from SXM or the on-disk cache
        """
        library = await self.get_channels(
            xtra_channels=True, channel_type=ChannelType.IN_LIBRARY
        )
        favorites: set[str] = {channel["entity"].get("id") for channel in library}
        for channel in channels:
            channel.is_favorite = channel.guid in favorites

    @property
    def primary(self) -> bool:
        """Check if the primary session is in use."""
        return self._use_primary

    def set_primary(self, *, value: bool, reset_playlists: bool = True) -> None:
        """
        Switches linear channels between their primary and secondary stream.

        Every channel moves to the selected stream, including one a
        failover moved off it. Buffered playlists are dropped unless
        `reset_playlists` is false.
        """
        self._use_primary = value

        for state in self._linear_states.values():
            state.reset_stream()
            if reset_playlists:
                state.playlist = None

    async def login(self) -> bool:
        """
        Log into SXM with the stored credentials, replacing any.

        session token the client already holds.
        """
        self._log.debug("Logging in...")

        return await self._session.login()

    async def authenticate(self) -> bool:
        """
        Make sure the client holds an authenticated session with SXM,.

        logging in when it does not.

        Returns False when SXM turns the login down or cannot be reached.
        Session tokens renew on their own afterwards, so calling this once
        up front is enough.
        """
        return self.is_logged_in or await self.login()

    @retry(
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=0.25, exp_base=2, max=2),
    )
    async def get_playlist(
        self, channel_id: str, *, use_cache: bool = True
    ) -> str | None:
        """
        Get playlist of HLS stream urls for given channel ID.

        Transient failures are retried with exponential backoff (waits of
        0.25s to 2s across 5 attempts, under 4s total) before a
        `tenacity.RetryError` is raised, so a dead upstream fails fast
        instead of blocking callers for ~25s.

        Parameters
        ----------
        channel_id : str
            ID of SXM channel to retrieve playlist for
        use_cache : bool
            Reuse the stream urls from the channel's last tune. Pass
            `False` to tune the channel again. Defaults to `True`

        """
        self._log.debug(
            f"Getting playlist for channel {channel_id} (use_cache={use_cache})"
        )

        channel = await self.get_channel(channel_id)
        if channel is None:
            self._log.info(f"No channel for {channel_id}")
            return None

        if channel.is_xtra:
            # XTRA channels stitch VOD clips into a live-style playlist
            # instead of rebroadcasting a live HLS stream
            return await xtra.get_playlist(
                self._session,
                self._xtra_states.setdefault(channel.guid, XtraPlaybackState()),
                channel,
                quality=self.stream_quality,
                update_handler=self.update_handler,
                get_key=self.get_playback_key,
            )

        return await self._get_linear_playlist(channel, use_cache=use_cache)

    @retry(
        retry=retry_if_exception_type(httpx.RequestError),
        wait=wait_fixed(1),
        stop=stop_after_attempt(5),
    )
    async def get_segment(self, path: str, channel: str | None = None) -> bytes | None:
        """
        Get raw HLS segment for given path.

        Returns None for a path no playlist listed and for a segment SXM
        does not have. A dropped connection is tried again, up to 5
        attempts a second apart, before a `tenacity.RetryError` wrapping
        the last failure is raised. A refused stream url raises
        `SegmentRetrievalException` right away, and the channel's next
        playlist tunes fresh urls.

        Parameters
        ----------
        path : str
            Segment path as listed in a playlist from `get_playlist`
        channel : Optional[str]
            Requesting channel (name, id, guid or number). XTRA segment
            paths are shared across channels, so passing it resolves the
            segment against that channel's clip urls first. Defaults to
            `None`

        Raises
        ------
        SegmentRetrievalException
            If the segment comes back unauthorized or forbidden because
            its stream urls lapsed; the next `get_playlist` call for the
            channel tunes it again

        """
        url: str | None = None

        state: LinearPlaybackState | XtraPlaybackState | None = None
        if path.startswith("xtra/"):
            state, url = xtra.segment_url(
                self._xtra_states, path, self._channel_guid(channel)
            )
        elif path.startswith("live/"):
            state, url = linear.segment_url(self._linear_states, path)

        if url is None:
            self._log.warning(f"Unknown segment path: {path}")
            return None

        res = await self._session.get(url)

        if not res.is_error:
            return res.content

        self._log.warning(f"Received status code {res.status_code} on segment {path}")
        if res.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
            if state is not None:
                # makes the channel's next playlist tune fresh stream urls
                state.invalidate()
            msg = "Segment refused, stream urls lapsed"
            raise SegmentRetrievalException(msg)

        return None

    def segment_air_time(self, path: str, channel: str | None = None) -> float | None:
        """
        Get the wall-clock epoch a playlist segment airs at.

        Linear segments resolve from the PDT timestamps their playlist
        carried; stitched XTRA segments from the clip timeline the same
        playlist was built from. Returns None for a segment no playlist
        listed.

        Parameters
        ----------
        path : str
            Segment path as listed in a playlist from `get_playlist`
        channel : Optional[str]
            Requesting channel (name, id, guid or number). XTRA segment
            paths are shared across channels, so passing it resolves the
            air time from that channel's timeline first; without it the
            first state listing the path wins. Defaults to `None`

        """
        if path.startswith("xtra/"):
            # stitched xtra paths can appear in several channels'
            # playlists, so prefer the requesting channel's timeline and
            # fall back to the first state listing the path
            preferred = self._xtra_states.get(self._channel_guid(channel) or "")
            if preferred is not None and path in preferred.segment_starts:
                if preferred.epoch_wall is None:
                    return None
                return preferred.epoch_wall + preferred.segment_starts[path]

            for state in self._xtra_states.values():
                start = state.segment_starts.get(path)
                if start is not None:
                    if state.epoch_wall is None:
                        return None
                    return state.epoch_wall + start
            return None

        if path.startswith("live/"):
            state, _ = linear.segment_url(self._linear_states, path)
            if state is not None:
                return state.pdt.get(path)

        return None

    async def get_channels(
        self,
        max_attempts: int = 5,
        *,
        xtra_channels: bool = False,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get raw list of channel dictionaries from SXM, using the unified.

        channel catalog that backs the SXM web player. Each channel dict
        can be passed into `XMChannel.from_dict` to turn it into an object.

        Session-expired responses are re-authenticated and retried instead
        of surfacing as an empty lineup

        With `channel_cache` set, an unfiltered, unsorted call is served
        from the on-disk lineup cache while it is under the scope's TTL, and an
        XTRA-inclusive fetch refreshes that file (see
        `sxm.api.cache`). Favorites are not part of the cache: they come
        from the account's library either way

        See `iter_channels` to consume the lineup without pulling the whole
        list into memory

        Parameters
        ----------
        max_attempts : int
            Times to re-authenticate and retry on session errors before
            giving up. Defaults to 5
        xtra_channels : bool
            Include XTRA (shuffle) channels, appended after the linear
            lineup. Defaults to `False`
        channel_type : Optional[ChannelTypeFilter]
            Catalog filter matching the web player's filter bar: a
            `ChannelType`, one of the genre enums (`MusicChannelType`,
            `TalkChannelType`, `SportsChannelType`), or a raw browse filter
            id string like `"music--rock"`. Defaults to `None` (no filter)
        sort : Optional[ChannelSortFilter]
            Sort order for the lineup; see `ChannelSort`. Defaults to
            channel number ascending, which keeps XTRA channels last

        """
        # a filtered or sorted view is not cacheable: the file holds the

        # full catalog exactly as SXM serves it
        cacheable = self._channel_cache and channel_type is None and sort is None

        if cacheable:
            cached = await cache.load_channels_cache(self._channel_cache_scope)
            if cached is not None:
                if xtra_channels:
                    return cached
                return [c for c in cached if not catalog.is_xtra(c)]

        channels = [
            channel
            async for channel in self.iter_channels(
                max_attempts=max_attempts,
                xtra_channels=xtra_channels,
                channel_type=channel_type,
                sort=sort,
            )
        ]

        # the cache keeps the full lineup including XTRA, so only an
        # XTRA-inclusive fetch writes it; an empty catalog is never stored
        # so a failed or degenerate fetch cannot poison the file
        if cacheable and xtra_channels and len(channels) > 0:
            await cache.store_channels_cache(self._channel_cache_scope, channels)

        return channels

    async def get_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get raw list of XTRA (shuffle) channel dictionaries from SXM.

        Each channel dict can be passed into `XMChannel.from_dict` to turn
        it into an object.

        Parameters mirror `get_channels` (minus `xtra_channels`)

        """
        return [
            channel
            async for channel in self.iter_xtra_channels(
                max_attempts, channel_type, sort
            )
        ]

    async def iter_channels(
        self,
        max_attempts: int = 5,
        *,
        xtra_channels: bool = False,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> AsyncGenerator[dict[str, Any]]:
        """
        Yield raw channel dictionaries from SXM, fetching lazily page.

        by page. Each channel dict can be passed into `XMChannel.from_dict`
        to turn it into an object.

        Session-expired responses are re-authenticated and retried instead
        of ending the iteration early

        Parameters
        ----------
        max_attempts : int
            Times to re-authenticate and retry on session errors before
            giving up. Defaults to 5
        xtra_channels : bool
            Yield XTRA (shuffle) channels after the linear lineup.
            Defaults to `False`
        channel_type : Optional[ChannelTypeFilter]
            Catalog filter matching the web player's filter bar. Defaults
            to `None` (no filter)
        sort : Optional[ChannelSortFilter]
            Sort order for the lineup; see `ChannelSort`

        Yields
        ------
        dict
            Raw channel data as returned by SXM

        """
        iterator = catalog.iter_channels(
            self._session, max_attempts, channel_type, sort
        )
        try:
            async for channel in iterator:
                if catalog.is_xtra(channel) and not xtra_channels:
                    continue
                yield channel
        finally:
            # close the inner generator explicitly: leaving it suspended
            # hands its aclose() to the event loop's asyncgen hook, which
            # schedules a task that dies with the loop if never run
            await iterator.aclose()

    async def iter_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> AsyncGenerator[dict[str, Any]]:
        """
        Yield raw XTRA (shuffle) channel dictionaries from SXM.

        Parameters mirror `iter_channels` (minus `xtra_channels`)

        Yields
        ------
        dict
            Raw channel data as returned by SXM

        """
        iterator = catalog.iter_channels(
            self._session, max_attempts, channel_type, sort
        )
        try:
            async for channel in iterator:
                if not catalog.is_xtra(channel):
                    continue
                yield channel
        finally:
            # see `iter_channels`: close the inner generator explicitly
            await iterator.aclose()

    def _channel_guid(self, name: str | None) -> str | None:
        """
        Resolve a channel name, id, guid or number to its guid.

        Pure state lookup over the cached lineup: returns None until the
        lineup has loaded or for an unknown name.
        """
        if name is None or self._channels is None:
            return None

        # the lookup maps every normalized name to a channel guid, and the
        # guid then resolves through the current lineup, so the cache can
        # never hold a stale channel object; it is built lazily (not in
        # `load_channels`) so it also works for clients whose channel
        # list was seeded some other way
        if self._channel_lookup is None:
            self._channel_lookup = {}
            for channel in self._channels.values():
                for key in channel.normalized_names:
                    # first channel in lineup order wins a colliding key
                    self._channel_lookup.setdefault(key, channel.guid)

        return self._channel_lookup.get(name.lower())

    async def get_channel(self, name: str) -> XMChannel | None:
        """
        Retrieve a specific channel from `self.channels`.

        Parameters
        ----------
        name : str
            name, id, guid, or channel number of SXM channel to get.
            Names also match their dashed form (``siriusxm turbo`` ->
            ``siriusxm-turbo``) and their `siriusxm`-stripped form
            (``siriusxm turbo`` -> ``turbo``)

        """
        channels = await self.channels

        guid = self._channel_guid(name)
        if guid is None:
            return None
        return channels.get(guid)

    async def get_now_playing(self, channel: XMChannel) -> dict[str, Any] | None:
        """
        Get raw dictionary of live channel data: the show airing on the.

        channel and the cuts (songs, links, ads) played over the last few
        hours. Returns None when SXM has none for the channel, which is
        always the case for XTRA channels.

        The dictionary can be passed into `XMLiveChannel.from_dict` to
        create an object: `data['episodes']` lists the shows and
        `data['items']` the cuts, both as SXM sends them

        Parameters
        ----------
        channel : XMChannel
            SXM channel to look up live channel data for

        """
        if channel.is_xtra:
            return None
        return await now_playing.get_live_update(self._session, channel)

    async def search_shows(self, query: str) -> list[dict[str, Any]] | None:
        """
        Search SXM's on-demand catalog for shows.

        Returns the matching show entities (empty when SXM finds none),
        or None when SXM could not be searched.
        """
        response = await shows.search(self._session, query)

        if response is None:
            return None
        return shows.search_entities(response, "show")

    async def search_episodes(self, query: str) -> list[dict[str, Any]] | None:
        """
        Search SXM's on-demand catalog for tunable episodes.

        Returns the matching `episode-audio` items (empty when SXM finds
        none), or None when SXM could not be searched.
        """
        response = await shows.search(self._session, query, episodes_only=True)

        if response is None:
            return None
        return shows.search_entities(response, "episode-audio")

    async def get_channel_shows(
        self, channel: XMChannel
    ) -> list[dict[str, Any]] | None:
        """
        Get the shows SXM's channel page lists for a channel.

        Returns the matching show entities (empty when the channel has
        none), or None when SXM could not serve the channel's page.
        """
        channel_type = "channel-xtra" if channel.is_xtra else "channel-linear"

        return await shows.get_channel_catalog(
            self._session, channel_type, channel.guid, "show"
        )

    async def get_channel_episodes(
        self, channel: XMChannel
    ) -> list[dict[str, Any]] | None:
        """
        Get the episodes SXM's channel page lists for a channel.

        Returns the matching `episode-audio` items (empty when the
        channel has none), or None when SXM could not serve the channel's
        page.
        """
        channel_type = "channel-xtra" if channel.is_xtra else "channel-linear"

        return await shows.get_channel_catalog(
            self._session, channel_type, channel.guid, "episode-audio"
        )

    async def get_show(self, show_id: str) -> dict[str, Any] | None:
        """Get one on-demand show's entity, or None when SXM does not know it."""
        page = await shows.get_show_page(self._session, show_id)
        return shows.page_entity(page)

    async def get_show_episodes(self, show_id: str) -> list[dict[str, Any]] | None:
        """Get the episodes a show's page lists, or None on an SXM failure."""
        page = await shows.get_show_page(self._session, show_id)
        if page is None:
            return None
        return shows.page_entities(page, "episode-audio")

    async def get_episode(self, episode_id: str) -> dict[str, Any] | None:
        """
        Get one on-demand episode's entity and tuned playback metadata.

        Tunes the episode when its stream urls are missing or lapsing, so
        the returned `metadata` fills in what the catalog page leaves out.
        Returns None when SXM does not know the episode.
        """
        page = await shows.get_episode_page(self._session, episode_id)

        entity = shows.page_entity(page)
        if entity is None:
            return None

        state = self._episode_states.setdefault(episode_id, EpisodePlaybackState())
        metadata = await episode.ensure_tuned(self._session, state, episode_id)
        return {"entity": entity, "metadata": metadata}

    async def get_episode_playlist(self, episode_id: str) -> str | None:
        """
        Get an on-demand episode's playlist, rewritten for the proxy.

        The `#EXT-X-KEY` uris point at the proxy's `/key/<id>` route, like
        a linear channel playlist. Returns None when SXM served none.
        """
        state = self._episode_states.setdefault(episode_id, EpisodePlaybackState())

        return await episode.get_playlist(
            self._session, state, episode_id, quality=self.stream_quality
        )

    async def get_episode_segment(self, episode_id: str, name: str) -> bytes | None:
        """Get one on-demand episode segment's bytes, or None on failure."""
        state = self._episode_states.setdefault(episode_id, EpisodePlaybackState())
        if state.directory is None:
            # a segment request can beat the playlist request; resolving
            # the playlist first gives it a directory to fetch from
            await episode.get_playlist(
                self._session, state, episode_id, quality=self.stream_quality
            )
        return await episode.get_segment(self._session, state, name)

    async def get_episode_segment_range(
        self, episode_id: str, name: str, range_header: str
    ) -> tuple[bytes, int] | None:
        """
        Get part of one on-demand episode segment and its full size.

        Returns `(bytes, total_size)` for the requested HTTP `Range`, or
        None on failure. Lets callers size an episode without downloading
        its audio.
        """
        state = self._episode_states.setdefault(episode_id, EpisodePlaybackState())

        if state.directory is None:
            await episode.get_playlist(
                self._session, state, episode_id, quality=self.stream_quality
            )
        return await episode.get_segment_range(self._session, state, name, range_header)

    async def get_playback_key(self, key_id: str) -> bytes | None:
        """
        Get the AES-128 key a stream's segments are encrypted with.

        Parameters
        ----------
        key_id : str
            Key id from the playlist's `#EXT-X-KEY` URI

        """
        if key_id not in self._playback_keys:
            key = await playback.get_key(self._session, key_id)
            if key is None:
                return None
            self._playback_keys[key_id] = key
        return self._playback_keys[key_id]

    async def get_offset(self) -> dt.timedelta | None:
        """
        Measures the drift between the edge-gateway metronome clock and.

        the server's HTTP `Date` response header.

        Returns the signed difference (metronome - Date header); positive
        means the metronome is ahead. The `Date` header only has second
        resolution, so the result is quantized to ~1s. Returns None if
        the measurement could not be made.
        """
        return await self._session.get_offset()

    async def close_session(self) -> None:
        """Close the underlying session."""
        await self._session.close()

    async def close(self) -> None:
        """Close the client's HTTP session. Safe to call more than once."""
        await self.close_session()

    def reset_session(self) -> httpx.AsyncClient:
        """Reset session used by client."""
        return self._session.reset()

    async def _get_linear_playlist(
        self, channel: XMChannel, *, use_cache: bool
    ) -> str | None:
        """Build the live-edge playlist for a linear channel."""
        state = self._linear_states.setdefault(channel.guid, LinearPlaybackState())

        use_primary = self._use_primary != state.failed_over
        playlist, live, served_primary = await linear.get_playlist(
            self._session,
            state,
            channel,
            quality=self.stream_quality,
            use_primary=use_primary,
            use_cache=use_cache,
        )
        if served_primary != use_primary:
            # the working stream takes over for this channel alone
            state.failed_over = not state.failed_over

        if playlist is None:
            if state.playlist is not None:
                self._log.info(
                    f"Failed to refresh playlist for channel {channel.pretty_name},"
                    " serving cached playlist"
                )
            return state.playlist

        state.playlist = playlist
        await self._update_live(state, channel, live)
        return playlist

    async def _update_live(
        self,
        state: LinearPlaybackState,
        channel: XMChannel,
        live: dict[str, Any] | None,
    ) -> None:
        """
        Hands live channel data to `update_handler` after a tune (which.

        brings its own in `live`) and then on every playlist fetch that
        comes more than `update_interval` seconds after the last refresh.
        """
        now = time.monotonic()

        if (
            live is None
            and state.last_update is not None
            and now - state.last_update <= self.update_interval
        ):
            return

        state.last_update = now
        self.last_renew = now
        if self.update_handler is None:
            return

        if live is None:
            data = await self.get_now_playing(channel)
        else:
            data = await now_playing.complete_timeline(self._session, channel, live)

        if data is not None:
            self.update_handler(data)


class SXMClient:
    """
    Sync wrapper class around SXMClientAsync.

    Parameters
    ----------
    credentials : Credentials | None
        Stored passwordless credentials from `sxm auth login`
    quality : QualitySize
        Quality of the HLS streams. Defaults to `QualitySize.LARGE_256k`
    user_agent : Optional[str]
        User Agent string to use for making requests to SXM. If `None` is
        passed, it will attempt to generate one based on real browser usage
        data. Defaults to `None`.
    update_handler : Optional[Callable[[dict], None]]
        Callback to be called whenever a playlist updates and new
        Live Channel data is retrieved. Defaults to `None`.
    channel_cache : bool
        Persist the channel lineup to an on-disk cache under the storage
        root (see `sxm.api.storage`) and serve it back until the scope's
        TTL has passed, instead of walking the paged catalog. Defaults
        to `False`.
    channel_cache_scope : str
        Which cache scope (and its TTL) the channel cache uses. Defaults
        to `"cli"` (24h TTL); the HTTP server uses `"http"` (1h TTL).

    Attributes
    ----------
    async_client : SXMClientAsync
    is_logged_in : bool
        Returns if the client holds an unexpired authenticated session
        token for the account
    channels : Dict[str, XMChannel]
        Retrieves and returns every `XMChannel` available to the logged
        in account as a dict keyed by channel `guid`, insertion-ordered
        by channel number
    favorite_channels : Dict[str, XMChannel]
        The same guid-keyed dict, filtered down to the channels saved to
        the account's library
    offset : Optional[dt.timedelta]
        Clock offset from the underlying async client's metronome, if it
        ever ran one. The sync client never runs a metronome task; call
        `get_offset()` to measure the offset on demand

    """

    def __init__(
        self,
        *,
        quality: QualitySize = QualitySize.LARGE_256k,
        user_agent: str | None = None,
        update_handler: Callable[[dict[str, Any]], None] | None = None,
        channel_cache: bool = False,
        channel_cache_scope: str = "cli",
        credentials: Credentials | None = None,
        refresh_owner: bool = True,
    ) -> None:
        ensure_event_loop()

        self.async_client = SXMClientAsync(
            quality=quality,
            user_agent=user_agent,
            update_handler=update_handler,
            channel_cache=channel_cache,
            channel_cache_scope=channel_cache_scope,
            _metronome=False,
            credentials=credentials,
            refresh_owner=refresh_owner,
        )

    def _run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run one async client call to completion from sync code."""
        return _sync_loop.run(coro)

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the context manager, closing the session."""
        self.close_session()

    @property
    def last_renew(self) -> float | None:
        """Get the last session renewal time."""
        return self.async_client.last_renew

    @property
    def update_handler(self) -> Callable[[dict[str, Any]], None] | None:
        """Get the update handler, if one is set."""
        return self.async_client.update_handler

    @property
    def update_interval(self) -> int:
        """Get the update interval in seconds."""
        return self.async_client.update_interval

    @property
    def stream_quality(self) -> QualitySize:
        """Get the stream quality setting."""
        return self.async_client.stream_quality

    @property
    def is_logged_in(self) -> bool:
        """Check if the client is logged in."""
        return self.async_client.is_logged_in

    @property
    def offset(self) -> dt.timedelta | None:
        """Clock offset from the async client's metronome, if it ran one."""
        return self.async_client.offset

    @property
    def channels(self) -> dict[str, XMChannel]:
        """Cached channel lineup as a dict keyed by channel `guid`."""
        return self._run(self.async_client.load_channels())

    @property
    def favorite_channels(self) -> dict[str, XMChannel]:
        """Favorite channels as a dict keyed by channel `guid`."""
        return self._run(self.async_client.load_favorite_channels())

    @property
    def primary(self) -> bool:
        """Check if the primary session is in use."""
        return self.async_client.primary

    def set_primary(self, *, value: bool, reset_playlists: bool = True) -> None:
        """Set the primary session flag."""
        self.async_client.set_primary(value=value, reset_playlists=reset_playlists)

    def login(self) -> bool:
        """Log in to SXM."""
        return self._run(self.async_client.login())

    def authenticate(self) -> bool:
        """Authenticate the session."""
        return self._run(self.async_client.authenticate())

    def get_playlist(self, channel_id: str, *, use_cache: bool = True) -> str | None:
        """Get a channel's playlist."""
        return self._run(
            self.async_client.get_playlist(channel_id=channel_id, use_cache=use_cache)
        )

    def get_segment(self, path: str, channel: str | None = None) -> bytes | None:
        """Get a segment's bytes."""
        return self._run(self.async_client.get_segment(path=path, channel=channel))

    def segment_air_time(self, path: str, channel: str | None = None) -> float | None:
        # pure state lookup, no I/O: no event loop needed
        """Get a segment's air time, if known."""
        return self.async_client.segment_air_time(path=path, channel=channel)

    def get_offset(self) -> dt.timedelta | None:
        """Sync counterpart of `SXMClientAsync.get_offset`; see there."""
        return self._run(self.async_client.get_offset())

    def get_channels(
        self,
        max_attempts: int = 5,
        *,
        xtra_channels: bool = False,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Sync counterpart of `SXMClientAsync.get_channels`; see there."""
        return self._run(
            self.async_client.get_channels(
                max_attempts=max_attempts,
                xtra_channels=xtra_channels,
                channel_type=channel_type,
                sort=sort,
            )
        )

    def get_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Sync counterpart of `SXMClientAsync.get_xtra_channels`; see there."""
        return self._run(
            self.async_client.get_xtra_channels(
                max_attempts=max_attempts, channel_type=channel_type, sort=sort
            )
        )

    def iter_channels(
        self,
        max_attempts: int = 5,
        *,
        xtra_channels: bool = False,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> Iterator[dict[str, Any]]:
        """
        Yield raw channel dictionaries from SXM, fetching lazily page.

        by page. Sync counterpart of `SXMClientAsync.iter_channels`; see
        there for details.

        """
        yield from _drain(
            self.async_client.iter_channels(
                max_attempts=max_attempts,
                xtra_channels=xtra_channels,
                channel_type=channel_type,
                sort=sort,
            )
        )

    def iter_xtra_channels(
        self,
        max_attempts: int = 5,
        channel_type: ChannelTypeFilter | None = None,
        sort: ChannelSortFilter | None = None,
    ) -> Iterator[dict[str, Any]]:
        """
        Yield raw XTRA (shuffle) channel dictionaries from SXM. Sync.

        counterpart of `SXMClientAsync.iter_xtra_channels`; see there.

        """
        yield from _drain(
            self.async_client.iter_xtra_channels(max_attempts, channel_type, sort)
        )

    def get_playback_key(self, key_id: str) -> bytes | None:
        """Sync counterpart of `SXMClientAsync.get_playback_key`; see there."""
        return self._run(self.async_client.get_playback_key(key_id=key_id))

    def search_shows(self, query: str) -> list[dict[str, Any]] | None:
        """Sync counterpart of `SXMClientAsync.search_shows`; see there."""
        return self._run(self.async_client.search_shows(query))

    def search_episodes(self, query: str) -> list[dict[str, Any]] | None:
        """Sync counterpart of `SXMClientAsync.search_episodes`; see there."""
        return self._run(self.async_client.search_episodes(query))

    def get_channel_shows(self, channel: XMChannel) -> list[dict[str, Any]] | None:
        """Sync counterpart of `SXMClientAsync.get_channel_shows`; see there."""
        return self._run(self.async_client.get_channel_shows(channel))

    def get_channel_episodes(self, channel: XMChannel) -> list[dict[str, Any]] | None:
        """Sync counterpart of `SXMClientAsync.get_channel_episodes`; see there."""
        return self._run(self.async_client.get_channel_episodes(channel))

    def get_show(self, show_id: str) -> dict[str, Any] | None:
        """Sync counterpart of `SXMClientAsync.get_show`; see there."""
        return self._run(self.async_client.get_show(show_id))

    def get_show_episodes(self, show_id: str) -> list[dict[str, Any]] | None:
        """Sync counterpart of `SXMClientAsync.get_show_episodes`; see there."""
        return self._run(self.async_client.get_show_episodes(show_id))

    def get_episode(self, episode_id: str) -> dict[str, Any] | None:
        """Sync counterpart of `SXMClientAsync.get_episode`; see there."""
        return self._run(self.async_client.get_episode(episode_id))

    def get_episode_playlist(self, episode_id: str) -> str | None:
        """Sync counterpart of `SXMClientAsync.get_episode_playlist`; see there."""
        return self._run(self.async_client.get_episode_playlist(episode_id))

    def get_episode_segment(self, episode_id: str, name: str) -> bytes | None:
        """Sync counterpart of `SXMClientAsync.get_episode_segment`; see there."""
        return self._run(self.async_client.get_episode_segment(episode_id, name))

    def get_episode_segment_range(
        self, episode_id: str, name: str, range_header: str
    ) -> tuple[bytes, int] | None:
        """Sync counterpart of `SXMClientAsync.get_episode_segment_range`."""
        return self._run(
            self.async_client.get_episode_segment_range(episode_id, name, range_header)
        )

    def get_channel(self, name: str) -> XMChannel | None:
        """Get a channel by name."""
        return self._run(self.async_client.get_channel(name))

    def get_now_playing(self, channel: XMChannel) -> dict[str, Any] | None:
        """Get now-playing info for a channel."""
        return self._run(self.async_client.get_now_playing(channel))

    def close_session(self) -> None:
        """Close the underlying session."""
        return self._run(self.async_client.close_session())

    def close(self) -> None:
        """Close the client's HTTP session. Safe to call more than once."""
        return self._run(self.async_client.close())

    def reset_session(self) -> None:
        """Reset the underlying session."""
        self.async_client.reset_session()
