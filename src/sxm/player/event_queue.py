"""Provide the event queue types used between workers."""

from __future__ import annotations

import logging
import multiprocessing.queues as mpq
import time
from enum import Enum, auto
from multiprocessing import get_context
from queue import Empty, Full
from threading import Thread
from typing import TYPE_CHECKING, Any

from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

if TYPE_CHECKING:
    from collections.abc import Iterator

DEFAULT_POLLING_TIMEOUT = 0.02
JOIN_THREAD_TIMEOUT = 1.0

logger = logging.getLogger("sxm.player.event_queue")


class EventTypes(Enum):
    """Enumerate the event types workers exchange."""

    RESET_SXM = auto()
    SXM_STATUS = auto()
    UPDATE_CHANNELS = auto()
    UPDATE_METADATA = auto()
    UPDATE_OFFSET = auto()
    UPDATE_STREAM_ANCHOR = auto()
    HLS_STREAM_STARTED = auto()
    HLS_STDERROR_LINES = auto()
    TRIGGER_HLS_STREAM = auto()
    KILL_HLS_STREAM = auto()
    DEBUG_START_PLAYER = auto()
    DEBUG_STOP_PLAYER = auto()


class EventMessage:
    """Model a single event message."""

    id: float
    msg_src: str
    msg_relay: str | None
    msg_type: EventTypes
    msg: Any

    def __init__(
        self,
        msg_src: str,
        msg_type: EventTypes,
        msg: object,
        msg_relay: str | None = None,
    ) -> None:
        self.id = time.monotonic()
        self.msg_src = msg_src
        self.msg_relay = msg_relay
        self.msg_type = msg_type
        self.msg = msg

    @override
    def __str__(self) -> str:
        return f"{self.msg_src} - {self.msg_type}: {self.msg}"


class Queue(mpq.Queue):  # type: ignore[ty:missing-type-argument]  # mpq.Queue is not subscriptable before 3.12
    # -- See StackOverflow Article :
    #   https://stackoverflow.com/questions/39496554/cannot-subclass-multiprocessing-queue-in-python-3-5
    #
    # -- tldr; mp.Queue is a _method_ that returns an mpq.Queue object.  That
    # object requires a context for proper operation, so this __init__ does
    # that work as well.
    """Provide a multiprocessing queue that survives pickling."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        ctx = get_context()
        super().__init__(*args, **kwargs, ctx=ctx)

    def safe_get(
        self, timeout: float | None = DEFAULT_POLLING_TIMEOUT
    ) -> EventMessage | None:
        """Get an item, waiting up to `timeout` for one to arrive."""
        try:
            if timeout is None:
                return self.get(block=False)  # type: ignore[ty:unsound-return]  # mpq.Queue.get returns Any
            return self.get(block=True, timeout=timeout)  # type: ignore[ty:unsound-return]  # mpq.Queue.get returns Any
        except Empty:
            return None

    def safe_put(
        self, item: EventMessage, timeout: float = DEFAULT_POLLING_TIMEOUT
    ) -> bool:
        """Put an item, waiting up to `timeout` for space."""
        try:
            self.put(item, block=False, timeout=timeout)
        except Full:
            return False
        else:
            return True

    def drain(self) -> Iterator[EventMessage]:
        """Drain all queued items as an iterator."""
        item = self.safe_get()
        while item:
            yield item
            item = self.safe_get()

    def safe_drain(self, timeout: float = JOIN_THREAD_TIMEOUT) -> int:
        """
        Count the events left in the queue, bounded by `timeout`.

        multiprocessing's get() blocks forever completing a half-written
        event frame — the signature of a producer that died mid-feed (e.g.
        a SIGKILLed worker whose feeder thread was writing) — and its own
        timeout only bounds the read-lock wait, not the frame read. The
        drain runs in a helper thread and is abandoned on expiry; an
        abandoned drain loses the events still in the pipe, which only
        happens on shutdown paths.
        """
        counted: list[int] = []

        def _count() -> None:
            try:
                counted.append(sum(1 for __ in self.drain()))
            except ValueError:
                # get() refuses on a closed queue: nothing left to drain
                counted.append(0)

        thread = Thread(target=_count, daemon=True)
        thread.start()
        thread.join(timeout)

        if thread.is_alive():
            logger.warning("queue drain wedged on a partial event frame; abandoning")
            return 0
        return counted[0] if counted else 0

    def safe_join_thread(self, timeout: float = JOIN_THREAD_TIMEOUT) -> bool:
        """
        join_thread(), but bounded by a timeout.

        The feeder thread pickles buffered events into the queue's pipe. An
        event whose pickle exceeds the pipe buffer (~64 KiB) blocks the
        feeder mid-write forever if no reader ever drains it, and
        join_thread() offers no timeout — waiting on a wedged feeder hangs
        the shutdown path. Instead, poll the feeder and, on expiry,
        abandon it: cancel_join_thread() detaches the interpreter-exit join
        so the wedged daemon feeder is reclaimed when the process dies.
        Events still held by an abandoned feeder are lost, which is only
        acceptable on shutdown paths, where the intended reader is gone.

        Like join_thread(), the queue must be closed first. Returns True
        when the feeder finished, False when it was abandoned.
        """
        # _thread is None until the first put(); a queue that was never

        # fed has nothing to join (and a finished feeder joins instantly).
        # mp queues set _thread at runtime, invisible to ty's stdlib view
        feeder = self._thread  # type: ignore[ty:missing-attribute]
        if feeder is None or not feeder.is_alive():
            self.join_thread()
            return True

        feeder.join(timeout)
        if feeder.is_alive():
            self.cancel_join_thread()
            logger.warning(
                "queue feeder thread did not finish within %ss; abandoning "
                "it (any undrained events are lost)",
                timeout,
            )
            return False

        # the feeder flushed in time; run the queue's own (now instant)
        # join so the exit-time finalizer is consumed
        self.join_thread()
        return True

    def safe_close(self, timeout: float = JOIN_THREAD_TIMEOUT) -> int:
        """
        Drain, close and join the queue; never hangs on a wedged feeder.

        Returns the number of items drained before closing. A queue that
        the caller already closed has nothing left to drain and counts 0.
        """
        # a closed queue has nothing left to drain: safe_drain counts it 0

        num_left = self.safe_drain(timeout)

        self.close()
        self.safe_join_thread(timeout)
        return num_left
