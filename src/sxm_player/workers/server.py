import asyncio
import contextlib
import logging
from typing import AsyncIterator, Callable

from aiohttp import web
from sxm import QualitySize, RegionChoice, SXMClient, make_http_handler
from sxm.client import METRONOME_INTERVAL

from ..queue import EventMessage, EventTypes
from ..signals import TerminateInterrupt
from .base import InterruptableWorker

# ty's stubs miss asyncio's CancelledError re-export; import it from the
# exceptions submodule instead (py3.8+), falling back to where py3.7 keeps it
try:
    from asyncio.exceptions import CancelledError
except ImportError:
    from concurrent.futures import CancelledError  # type: ignore[assignment]

__all__ = ["ServerWorker"]


class ServerWorker(InterruptableWorker):
    """SXM Client proxy server for sxm-player to interface with"""

    NAME = "sxm"

    _ip: str
    _port: int
    _precache: bool
    sxm: SXMClient

    def __init__(
        self,
        port: int,
        ip: str,
        username: str,
        password: str,
        region: RegionChoice,
        quality: QualitySize,
        precache: bool,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)

        self._port = port
        self._ip = ip
        self._precache = precache

        self.sxm = SXMClient(
            username=username,
            password=password,
            region=region,
            quality=quality,
            update_handler=self._make_update_handler(),
        )

    def _make_update_handler(self) -> Callable[[dict], None]:
        """
        Returns update handler to be called by
        `SXMClient.get_playlist` when a HLS playlist updates"""

        def update_handler(data: dict) -> None:
            self.push_event(EventMessage(self.name, EventTypes.UPDATE_METADATA, data))

        return update_handler

    async def send_channel_list(self) -> None:
        # xtra_channels=True matches what the proxy serves at /channels/,
        # so the startup lineup and the status worker's refreshes agree
        channels = await self.sxm.async_client.get_channels(xtra_channels=True)

        self.push_event(EventMessage(self.name, EventTypes.UPDATE_CHANNELS, channels))

    async def _sxm_client_ctx(self, app: web.Application) -> AsyncIterator[None]:
        """
        aiohttp cleanup context that authenticates the SXM session, ships
        the startup channel list, runs the metronome offset poller
        alongside the HTTP server, then releases the SXM client session
        while the event loop is still alive.
        """

        # authenticating here puts every request of the shared HTTP session
        # on this loop: the sync wrappers run each call on its own throwaway
        # loop, and any connection they open crashes later awaits on this
        # loop with a future from a different event loop
        #
        # run() only starts after the parent's startup_event is set, so a
        # slow or failing auth is owned by the supervisor, not the parent's
        # 10s startup wait
        try:
            await self.sxm.async_client.authenticate()
            # force the configuration object to be fetched and cached
            _ = await self.sxm.async_client.get_configuration()
        except Exception:
            self._log.exception("SXM authentication failed")
            raise

        await self.send_channel_list()

        self._log.info(f"{self.name} has started on http://{self._ip}:{self._port}")

        task = asyncio.ensure_future(self._metronome_loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(CancelledError):
                await task

            # close inside the still-running loop; the sync `close()` shim
            # would run on the already-closed loop after `run_app` returns
            await self.sxm.async_client.close()

    async def _metronome_loop(self) -> None:
        """
        Periodically measures the server clock offset and ships it to
        the runner state.

        The sync client's own metronome task is disabled by design (sync
        wrappers cannot keep a loop alive between calls), so the poller
        runs here on the aiohttp loop that already serves the proxy.
        """

        while True:
            try:
                offset = await self.sxm.async_client.get_offset()
            except Exception:
                # transient network/API failures must not kill the poller;
                # cancellation (a BaseException) still propagates
                self._log.warning("Metronome offset refresh failed", exc_info=True)
            else:
                if offset is not None:
                    self.push_event(
                        EventMessage(self.name, EventTypes.UPDATE_OFFSET, offset)
                    )

            await asyncio.sleep(METRONOME_INTERVAL)

    def run(self) -> None:
        """Runs SXM proxy server"""

        request_logger = logging.getLogger("sxm_player.server.request")
        # aiohttp 3.7 guards `print` with `if print:`; its annotation predates that
        request_logger._info = request_logger.info  # type: ignore[ty:missing-attribute]
        request_logger.info = request_logger.debug

        app = web.Application()
        app.cleanup_ctx.append(self._sxm_client_ctx)
        app.router.add_get(
            "/{_:.*}",
            make_http_handler(self.sxm.async_client, precache=self._precache),
        )
        try:
            web.run_app(
                app,
                host=self._ip,
                port=self._port,
                access_log=request_logger,
                print=None,
            )
        except (KeyboardInterrupt, TerminateInterrupt):
            pass
