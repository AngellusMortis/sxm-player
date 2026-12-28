"""Provide the status worker."""

from __future__ import annotations

from typing import Any

import httpx
from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.event_queue import EventMessage, EventTypes

from .base import SXMLoopedWorker

__all__ = ["StatusWorker"]

# consecutive bad status checks before a full SXM reset
_MAX_FAILURES = 3

CHECK_INTERVAL = 30

# /api/channels/ refetches the whole paginated catalog from SXM upstream, so
# under multi-channel archive load a busy-but-alive proxy can take well over
# five seconds to answer; a timeout that short declares a healthy proxy dead
# (and a burst of them triggers a needless full SXM reset)
CHECK_TIMEOUT = 15.0


class StatusWorker(SXMLoopedWorker):
    """Check SXM connectivity and report status."""

    NAME = "status_check"

    _ip: str
    _port: int
    _delay: float = 30.0
    _failures: int = 0

    def __init__(self, port: int, ip: str, *args: Any, **kwargs: Any) -> None:

        super().__init__(*args, **kwargs)

        if ip == "0.0.0.0":  # noqa: S104
            ip = "127.0.0.1"

        self._ip = ip
        self._port = port

        self._log.info(
            f"checking SXM proxy at http://{self._ip}:{self._port} "
            f"every {CHECK_INTERVAL} seconds"
        )

    @override
    def loop(self) -> None:
        self.check_sxm()

    def check_sxm(self) -> None:
        """Check the SXM connection state."""
        if self._state.sxm_running:
            self._log.debug("Checking SXM Client")

            try:
                # the URL is plain http, so no TLS verification is needed;
                # verify=False also skips httpx's default SSL context, whose
                # certifi/SSL_CERT_FILE lookup raises FileNotFoundError (not
                # an httpx.HTTPError) when the CA file is missing
                r = httpx.get(
                    f"http://{self._ip}:{self._port}/api/channels/",
                    timeout=CHECK_TIMEOUT,
                    verify=False,  # noqa: S501  # plain http://, no TLS to verify
                )
            except (httpx.HTTPError, OSError) as err:
                # connection-level failure (e.g. the server worker restarting
                # during a reset) or a missing CA file: same handling as an
                # error response, do not let it escape and kill the worker
                self._log.warning(f"Could not reach SXM Client: {err}")
                r = None

            if r is None or r.is_error:
                # adjust delay to check more often
                self._delay = 5.0
                self._failures += 1
                if self._failures > _MAX_FAILURES:
                    self.push_event(
                        EventMessage(
                            self.name, EventTypes.RESET_SXM, "bad status check"
                        )
                    )
            else:
                self._delay = 30.0
                self._failures = 0
                self.push_event(
                    EventMessage(self.name, EventTypes.UPDATE_CHANNELS, r.json())
                )
