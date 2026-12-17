import logging
import multiprocessing.queues as mpq
import time
from enum import Enum, auto
from multiprocessing import get_context
from queue import Empty, Full
from typing import Any, Optional

DEFAULT_POLLING_TIMEOUT = 0.02
JOIN_THREAD_TIMEOUT = 1.0

logger = logging.getLogger("sxm_player.queue")


class EventTypes(Enum):
    RESET_SXM = auto()
    SXM_STATUS = auto()
    UPDATE_CHANNELS = auto()
    UPDATE_METADATA = auto()
    UPDATE_OFFSET = auto()
    HLS_STREAM_STARTED = auto()
    HLS_STDERROR_LINES = auto()
    TRIGGER_HLS_STREAM = auto()
    KILL_HLS_STREAM = auto()
    DEBUG_START_PLAYER = auto()
    DEBUG_STOP_PLAYER = auto()


class EventMessage:
    id: float
    msg_src: str
    msg_relay: Optional[str]
    msg_type: EventTypes
    msg: Any

    def __init__(self, msg_src, msg_type, msg, msg_relay: Optional[str] = None):
        self.id = time.monotonic()
        self.msg_src = msg_src
        self.msg_relay = msg_relay
        self.msg_type = msg_type
        self.msg = msg

    def __str__(self):
        return f"{self.msg_src} - {self.msg_type}: {self.msg}"


class Queue(mpq.Queue):
    # -- See StackOverflow Article :
    #   https://stackoverflow.com/questions/39496554/cannot-subclass-multiprocessing-queue-in-python-3-5
    #
    # -- tldr; mp.Queue is a _method_ that returns an mpq.Queue object.  That
    # object requires a context for proper operation, so this __init__ does
    # that work as well.
    def __init__(self, *args, **kwargs):
        ctx = get_context()
        super().__init__(*args, **kwargs, ctx=ctx)

    def safe_get(
        self, timeout: float = DEFAULT_POLLING_TIMEOUT
    ) -> Optional[EventMessage]:
        try:
            if timeout is None:
                return self.get(block=False)
            return self.get(block=True, timeout=timeout)
        except Empty:
            return None

    def safe_put(
        self, item: EventMessage, timeout: float = DEFAULT_POLLING_TIMEOUT
    ) -> bool:
        try:
            self.put(item, block=False, timeout=timeout)
        except Full:
            return False
        else:
            return True

    def drain(self):
        item = self.safe_get()
        while item:
            yield item
            item = self.safe_get()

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
                f"queue feeder thread did not finish within {timeout}s; "
                "abandoning it (any undrained events are lost)"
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

        try:
            num_left = sum(1 for __ in self.drain())
        except ValueError:
            # get() refuses on a closed queue: nothing left to drain,
            # only the join remains
            num_left = 0

        self.close()
        self.safe_join_thread(timeout)
        return num_left
