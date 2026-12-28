"""Session with SXM's edge-gateway API: login, authorized requests and clock sync."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import time
from asyncio.exceptions import CancelledError
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx
from fake_useragent import UserAgent

from sxm.utils import json_object, parse_expiry

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

FALLBACK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:89.0) Gecko/20100101 Firefox/89.0"
)

# edge-gateway api behind the SXM web player: sessions, the unified
# channel catalog, playback and live metadata
EDGE_GATEWAY_BASE = "https://api.edge-gateway.siriusxm.com"
# seconds an anonymous fallback session waits before logging in again
# after playback turns it down, so a rejected password is not hammered
LOGIN_COOLDOWN = 60
# seconds before its expiry a session token is replaced
TOKEN_RENEW_MARGIN = 120

# metronome clock-sync endpoint and the refresh cadence the web player
# settles into after its startup burst
METRONOME_PATH = "/time/v1/metronome"
METRONOME_INTERVAL = 15 * 60


class SXMSession:
    """
    HTTP session with SXM's edge-gateway API.

    logs in on the first request and again whenever the session token
    lapses, and tracks SXM's clock from a background task when asked to

    Parameters
    ----------
    username : str
        SXM username
    password : str
        SXM password
    user_agent : Optional[str]
        User agent to send to SXM. A real browser's one is generated when
        `None` is passed
    metronome : bool
        Whether to run the background task that tracks the server clock
        offset. It needs an event loop that stays alive between requests

    """

    # what opens each HTTP session, so a fake server can stand in for SXM
    factory: Callable[[], httpx.AsyncClient] = httpx.AsyncClient

    def __init__(
        self,
        username: str,
        password: str,
        user_agent: str | None = None,
        *,
        metronome: bool = True,
    ) -> None:
        if user_agent is None:
            try:
                # fake-useragent loads a database bundled in its wheel,
                # so this works offline
                user_agent = UserAgent().chrome
            except Exception:  # noqa: BLE001
                user_agent = FALLBACK_UA

        self.username = username
        self.password = password
        self.user_agent = user_agent

        # session token and whether it is an authenticated one
        # (the anonymous kind can browse the catalog but not play anything)
        self._token: str | None = None
        self._token_expiry = 0.0
        self._authenticated = False
        # monotonic time of the last login
        self._login_time = 0.0

        # None until the metronome task's first measurement completes
        self._offset: dt.timedelta | None = None
        self._metronome_enabled = metronome
        self._metronome_task: asyncio.Task[None] | None = None

        self._http: httpx.AsyncClient | None = None
        # event loop `_http` last made a request on
        self._loop: asyncio.AbstractEventLoop | None = None
        # close task kept alive while `__del__` runs on a live loop
        self._close_task: asyncio.Task[None] | None = None
        self.open()

    def __del__(self) -> None:
        """Close the underlying HTTP client when the session is collected."""
        if getattr(self, "_http", None) is None:
            return
        # the coroutine is created once and reused across the fallback paths;
        # re-calling close() would orphan the first coroutine when a path
        # raises before scheduling it ("coroutine never awaited" warning)
        coro = self.close()
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # collected inside async code: finish cleanup on the live loop
                self._close_task = loop.create_task(coro)
            else:
                loop.run_until_complete(coro)
        except Exception:  # noqa: BLE001
            # the ambient loop is closed or absent; close on a throwaway loop
            try:
                asyncio.run(coro)
            except Exception:  # noqa: BLE001
                # last resort: abandon the session quietly instead of raising
                self._http = None

    @property
    def closed(self) -> bool:
        """Whether the HTTP session is closed. The next request opens a new one."""
        return self._http is None

    @property
    def is_logged_in(self) -> bool:
        """Whether the session holds an unexpired authenticated session token."""
        return (
            self._token is not None
            and self._authenticated
            and time.time() < self._token_expiry
        )

    @property
    def offset(self) -> dt.timedelta | None:
        """Latest clock offset measured by the metronome background task."""
        return self._offset

    def open(self) -> httpx.AsyncClient:
        """Open a new HTTP session, leaving any SXM login in place."""
        self._http = self.factory()
        self._http.headers.update({"User-Agent": self.user_agent})
        # claimed by the first event loop to make a request on it
        self._loop = None
        return self._http

    def reset(self) -> httpx.AsyncClient:
        """Open a new HTTP session that logs into SXM again."""
        self._token = None
        return self.open()

    def http(self) -> httpx.AsyncClient:
        """
        Return the HTTP session, opening a new one if it was closed or.

        last used on another event loop.

        every request goes through here so a closed session reopens
        instead of raising on None. Its connections only work on the event
        loop that opened them, so a session that moves to another loop
        (from the sync client's loop to an aiohttp server's, for example)
        opens a new one there and keeps its SXM login
        """
        loop = asyncio.get_running_loop()

        http = self._http
        if http is None or self._loop not in (None, loop):
            http = self.open()
        self._loop = loop
        return http

    async def close(self) -> None:
        """Close the HTTP session and drops the SXM login."""
        if self._http is None:
            return

        if self._metronome_task is not None:
            self._metronome_task.cancel()
            with contextlib.suppress(CancelledError):
                await self._metronome_task
            self._metronome_task = None
        # connections can only be closed on the event loop that opened them
        # a session left behind on another loop is let go of instead
        if self._loop in (None, asyncio.get_running_loop()):
            await self._http.aclose()
        # a later request opens a new session and logs in again
        self._http = None
        self._loop = None
        self._token = None

    async def login(self) -> bool:
        """Log into SXM, replacing any session token already held."""
        self._token = None
        await self._get_token()
        return self.is_logged_in

    async def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """
        Get a url that takes no SXM login, such as a presigned stream url.

        Raises
        ------
        httpx.RequestError
            If the request could not be made

        """
        self._ensure_metronome_task()

        return await self.http().get(url, params=params, headers=headers)

    async def request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        max_attempts: int = 3,
    ) -> httpx.Response | None:
        """
        Make an authenticated request to the edge-gateway api.

        returns None when no session token could be had or the request
        could not be made
        """
        self._ensure_metronome_task()

        for _ in range(max_attempts):
            token = await self._get_token()
            if token is None:
                return None

            try:
                response = await self.http().request(
                    method,
                    EDGE_GATEWAY_BASE + path,
                    json=json_body,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.RequestError:
                _LOGGER.exception("Error making edge-gateway request to %s", path)
                return None

            # a 401 means the token expired or was revoked mid-flight, and
            # a 403 on the anonymous fallback session means playback wants
            # the authenticated one, so another login is worth a try now
            # and then (any other 403 is SXM turning the account down)
            if response.status_code == HTTPStatus.UNAUTHORIZED or (
                response.status_code == HTTPStatus.FORBIDDEN
                and not self._authenticated
                and time.monotonic() - self._login_time >= LOGIN_COOLDOWN
            ):
                self._token = None
                continue

            return response

        _LOGGER.warning("Gave up on edge-gateway request to %s", path)
        return None

    async def get_offset(self) -> dt.timedelta | None:
        """
        Measures the drift between the edge-gateway metronome clock and.

        the server's HTTP `Date` response header.

        returns the signed difference (metronome - Date header), or None
        if the measurement could not be made
        """
        response = await self.request("GET", METRONOME_PATH)

        if response is None or "Date" not in response.headers:
            return None

        try:
            metronome_time = dt.datetime.fromtimestamp(
                response.json()["time"] / 1000.0, tz=dt.UTC
            )
            header_time = parsedate_to_datetime(response.headers["Date"])
            return metronome_time - header_time
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Could not parse the metronome response")
            return None

    async def _get_token(self, max_attempts: int = 3) -> str | None:
        """Return the session token, logging in when it is missing or lapsing."""
        if (
            self._token is not None
            and time.time() < self._token_expiry - TOKEN_RENEW_MARGIN
        ):
            return self._token

        for _ in range(max_attempts):
            token, expiry, authenticated = await self._authenticate()
            if token is not None:
                self._token = token
                self._token_expiry = expiry
                self._authenticated = authenticated
                self._login_time = time.monotonic()
                return token

        _LOGGER.error("Unable to get an edge-gateway session token")
        return None

    async def _authenticate(self) -> tuple[str | None, float, bool]:  # noqa: PLR0911
        """
        Run the edge-gateway device/identity/session auth chain and.

        returns `(token, expiry_epoch, authenticated)`.
        """
        # 1. register a device and collect its grant

        http = self.http()
        try:
            response = await http.post(
                f"{EDGE_GATEWAY_BASE}/device/v2/devices",
                json={
                    "devicePlatform": "web-desktop",
                    "deviceAttributes": {"browser": {}},
                    "grantVersion": "v2",
                    "tenant": "sxm",
                },
            )
        except httpx.RequestError:
            _LOGGER.exception("Error registering edge-gateway device")
            return None, 0.0, False
        if response.is_error:
            _LOGGER.warning("Edge-gateway device registration failed")
            return None, 0.0, False

        device_grant = json_object(response).get("grant")
        if device_grant is None:
            _LOGGER.warning("Edge-gateway device registration returned no grant")
            return None, 0.0, False

        # 2. open an anonymous session with the device grant
        try:
            response = await http.post(
                f"{EDGE_GATEWAY_BASE}/session/v1/sessions/anonymous",
                json={},
                headers={"Authorization": f"Bearer {device_grant}"},
            )
        except httpx.RequestError:
            _LOGGER.exception("Error opening anonymous edge session")
            return None, 0.0, False
        if response.is_error:
            _LOGGER.warning("Edge-gateway anonymous session failed")
            return None, 0.0, False

        anon_data = json_object(response)
        token: str | None = anon_data.get("accessToken")  # type: ignore[ty:unsound-assignment]  # json_object returns Any values
        if token is None:
            _LOGGER.warning("Edge-gateway anonymous session returned no token")
            return None, 0.0, False
        expiry = parse_expiry(anon_data.get("accessTokenExpiresAt"))

        # 3. upgrade to an authenticated session so playback works, falling
        #    back to the anonymous token so the catalog is still usable
        try:
            response = await http.post(
                f"{EDGE_GATEWAY_BASE}/identity/v1/identities/authenticate/password",
                json={"handle": self.username, "password": self.password},
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.RequestError:
            _LOGGER.exception("Error authenticating edge identity")
            return token, expiry, False
        if response.is_error:
            _LOGGER.warning(
                "Edge-gateway identity auth failed; using anonymous session"
            )
            return token, expiry, False

        identity_grant = json_object(response).get("grant")
        if identity_grant is None:
            _LOGGER.warning(
                "Edge-gateway identity auth returned no grant; using anonymous session"
            )
            return token, expiry, False

        try:
            response = await http.post(
                f"{EDGE_GATEWAY_BASE}/session/v1/sessions/authenticated",
                json={},
                headers={"Authorization": f"Bearer {identity_grant}"},
            )
        except httpx.RequestError:
            _LOGGER.exception("Error opening authenticated edge session")
            return token, expiry, False
        if response.is_error:
            _LOGGER.warning(
                "Edge-gateway authenticated session failed; using anonymous session"
            )
            return token, expiry, False

        auth_data = json_object(response)
        auth_token = auth_data.get("accessToken")
        if auth_token is None:
            _LOGGER.warning(
                "Authenticated edge session missing a token; using anonymous session"
            )
            return token, expiry, False

        return (
            auth_token,
            parse_expiry(auth_data.get("accessTokenExpiresAt")),
            True,
        )  # type: ignore[ty:unsound-return]  # json_object returns Any values

    def _ensure_metronome_task(self) -> None:
        """Start the metronome refresh task if it is not already running."""
        # never restart after `close`, where the gone session is the signal
        if not self._metronome_enabled or self._http is None:
            return

        if self._metronome_task is None or self._metronome_task.done():
            self._metronome_task = asyncio.ensure_future(self._metronome_loop())

    async def _metronome_loop(self) -> None:
        """Periodically refreshes `_offset` at the web player's cadence."""
        while self._http is not None:
            try:
                offset = await self.get_offset()
                if offset is not None:
                    self._offset = offset
            except Exception:
                # transient network/API failures must not kill the loop;
                # cancellation (a BaseException) still propagates
                _LOGGER.warning("Metronome offset refresh failed", exc_info=True)

            await asyncio.sleep(METRONOME_INTERVAL)
