"""Provide the base worker classes."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from typing_extensions import override  # noqa: UP035  # typing.override is 3.12+, floor is 3.11

from sxm.player.event_queue import EventMessage, EventTypes, Queue
from sxm.player.models import PlayerState
from sxm.player.signals import (
    SharedFlag,
    TerminateInterrupt,
    default_signal_handler,
    init_signals,
    interrupt_signal_handler,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime, timedelta

__all__ = [
    "BaseWorker",
    "HLSStatusSubscriber",
    "InterruptableWorker",
    "LoopedWorker",
    "SXMLoopedWorker",
    "SXMStatusSubscriber",
]


class BaseWorker:
    """Define the base class for workers."""

    NAME = "worker"

    # how long the parent waits on this worker's startup ("ready") event.
    # A hang guard only: readiness itself is event driven, and a worker
    # that dies before signalling is noticed right away. Workers whose
    # setup (authentication, channel catalogs) runs before readiness
    # override this
    STARTUP_TIMEOUT: float = 10.0

    _log: logging.Logger

    name: str = NAME
    int_handler: Callable[..., Any] = staticmethod(default_signal_handler)
    term_handler: Callable[..., Any] = staticmethod(default_signal_handler)
    startup_event: SharedFlag
    shutdown_event: SharedFlag
    local_shutdown_event: SharedFlag

    def __init__(
        self,
        startup_event: SharedFlag,
        shutdown_event: SharedFlag,
        local_shutdown_event: SharedFlag,
        event_queue: Queue,
        name: str = "worker",
        *_args: Any,
        **_kwargs: Any,
    ) -> None:
        self._log = logging.getLogger(f"sxm.player.{name}")

        self.name = name

        self.startup_event = startup_event
        self.shutdown_event = shutdown_event
        self.local_shutdown_event = local_shutdown_event
        self.event_queue = event_queue

    def init_signals(self) -> object:
        """Initialize signal handlers for the worker."""
        self._log.debug("Entering init_signals")
        # a worker's own SIGINT/SIGTERM stops only this worker: the shared
        # shutdown flag is the runner's to set. Passing it here let a
        # scoped terminate (e.g. the supervisor escalating a stuck
        # full_stop) tear down every worker at once.
        return init_signals(
            self.local_shutdown_event, self.int_handler, self.term_handler
        )

    def start(self) -> None:
        """Start the worker."""
        self.init_signals()

        # default readiness: signal immediately. A worker whose setup runs
        # inside run() overrides this and signals once it is genuinely
        # ready to serve
        self.startup_event.set()
        return self.run()

    def run(self) -> None:
        """Run the worker."""
        msg = "run method not implemented"
        raise NotImplementedError(msg)

    def push_event(self, event: EventMessage) -> None:
        """Push an event to the event queue."""
        success = self.event_queue.safe_put(event)

        if not success:
            self._log.error(f"Could not pass event: {event.msg_src}, {event.msg_type}")


class InterruptableWorker(BaseWorker):
    """Extend a worker with interrupt signal handling."""

    int_handler: Callable[..., Any] = staticmethod(interrupt_signal_handler)
    term_handler: Callable[..., Any] = staticmethod(interrupt_signal_handler)


class LoopedWorker(BaseWorker):
    """Run a worker's `loop` method repeatedly."""

    _delay: float = 1

    @override
    def run(self) -> None:
        self.setup()

        while not self.shutdown_event.is_set():
            time.sleep(self._delay)
            self.loop()

        self.cleanup()

    def cleanup(self) -> None:
        """Clean up the worker."""
        pass  # noqa: PIE790  # empty hook

    def setup(self) -> None:
        """Set up the worker."""
        pass  # noqa: PIE790  # empty hook

    def loop(self) -> None:
        """Run one iteration of the worker loop."""
        msg = "loop method not implemented"
        raise NotImplementedError(msg)


class SXMStatusSubscriber:
    """Subscribe to SXM status events."""

    sxm_status_queue: Queue

    def __init__(self, sxm_status_queue: Queue) -> None:
        self.sxm_status_queue = sxm_status_queue


class HLSStatusSubscriber:
    """Subscribe to HLS stream events."""

    hls_stream_queue: Queue

    def __init__(self, hls_stream_queue: Queue) -> None:
        self.hls_stream_queue = hls_stream_queue


class EventedWorker(LoopedWorker):
    # Monotonic deadline for the next loop() call; `time.monotonic()` has no
    # defined epoch (it starts near zero on a freshly-booted or VM-restored
    # machine), so the absence of a deadline must be an explicit `None`,
    # never a numeric sentinel — and unset means the first loop runs now.
    # Workers that delay their first pass set it in __init__
    _next_loop: float | None = None
    _event_queues: list[Queue]
    _event_delay: float = 0

    @override
    def run(self) -> None:
        self.setup()

        try:
            try:
                while (
                    not self.shutdown_event.is_set()
                    and not self.local_shutdown_event.is_set()
                ):
                    for queue in self._event_queues:
                        event = queue.safe_get()

                        if event:
                            self._log.debug(
                                f"Received event: {event.msg_src}, "
                                f"{event.msg_type.name}"
                            )
                            self._handle_event(event)

                    if self._next_loop is None or time.monotonic() >= self._next_loop:
                        self.loop()
                        self._next_loop = time.monotonic() + self._delay
            except (KeyboardInterrupt, TerminateInterrupt):
                # a deliberate stop signalled mid-loop: not an error
                self._log.debug(f"{self.name} interrupted, stopping")
            except Exception:  # noqa: BLE001
                # the supervisor in cli.py restarts this worker; the
                # traceback says why it died
                self._log.exception(f"Exception occurred in {self.name}")
            finally:
                # an interrupt must not skip cleanup (it stops ffmpeg)
                self.cleanup()
        except (KeyboardInterrupt, TerminateInterrupt):
            # the stop signal repeated while cleaning up: nothing left to
            # do but release the queue below
            self._log.debug(f"{self.name} interrupted during cleanup")
        finally:
            self._release_event_queue()

    def _release_event_queue(self) -> None:
        """
        Flushes and detaches this worker's write end of the event queue.

        Left to multiprocessing's exit hook, a feeder thread blocked writing
        to a pipe the parent no longer drains is joined without a timeout,
        in C code where signal handlers cannot run: the process then
        ignores SIGTERM and wedges the runner's shutdown. Bounding the
        flush abandons the unsent events instead.
        """
        try:
            self.event_queue.close()
            self.event_queue.safe_join_thread()
        except (OSError, ValueError):
            # already closed
            pass

    def _handle_event(self, event: EventMessage) -> None:
        msg = "_handle_event method not implemented"
        raise NotImplementedError(msg)


class SXMLoopedWorker(EventedWorker, SXMStatusSubscriber):
    """Run a looped worker subscribed to SXM status."""

    _state: PlayerState

    def __init__(self, sxm_status: bool, *args: Any, **kwargs: Any) -> None:  # noqa: FBT001  # forwarded positionally through Worker

        sxm_status_queue = kwargs.pop("sxm_status_queue")
        SXMStatusSubscriber.__init__(self, sxm_status_queue)
        super().__init__(*args, **kwargs)

        self._state = PlayerState()
        self._state.sxm_running = sxm_status
        self._event_queues = [self.sxm_status_queue]

    @override
    def _handle_event(self, event: EventMessage) -> None:
        if event.msg_type == EventTypes.SXM_STATUS:
            self._state.sxm_running = event.msg
        else:
            self._log.warning(
                f"Unknown event received: {event.msg_src}, {event.msg_type}"
            )


class HLSLoopedWorker(EventedWorker, HLSStatusSubscriber):
    _state: PlayerState

    def __init__(
        self,
        stream_data: tuple[str | None, str | None] = (None, None),
        channels: list[dict[str, Any]] | None = None,
        raw_live_data: tuple[
            datetime | None, timedelta | None, dict[str, Any] | None, timedelta | None
        ] = (
            None,
            None,
            None,
            None,
        ),
        *args: Any,
        **kwargs: Any,
    ) -> None:
        hls_stream_queue = kwargs.pop("hls_stream_queue")
        HLSStatusSubscriber.__init__(self, hls_stream_queue)
        super().__init__(*args, **kwargs)

        self._event_queues = [self.hls_stream_queue]

        self._state = PlayerState()
        self._state.update_stream_data(stream_data)
        self._state.update_channels(channels)
        self._state.set_raw_live(raw_live_data)

    @override
    def _handle_event(self, event: EventMessage) -> None:
        if event.msg_type == EventTypes.HLS_STREAM_STARTED:
            self._state.update_stream_data(event.msg)
        elif event.msg_type == EventTypes.UPDATE_METADATA:
            self._state.set_raw_live(event.msg)
        elif event.msg_type == EventTypes.UPDATE_CHANNELS:
            self._state.update_channels(event.msg)
        elif event.msg_type == EventTypes.UPDATE_STREAM_ANCHOR:
            self._state.set_stream_anchor(event.msg)
        elif event.msg_type == EventTypes.KILL_HLS_STREAM:
            self.local_shutdown_event.set()
        else:
            self._log.warning(
                f"Unknown event received: {event.msg_src}, {event.msg_type}"
            )


class ComboLoopedWorker(EventedWorker, SXMStatusSubscriber, HLSStatusSubscriber):
    _state: PlayerState

    def __init__(
        self,
        sxm_status: bool,  # noqa: FBT001  # forwarded positionally through Worker
        stream_data: tuple[str | None, str | None],
        raw_live_data: tuple[
            datetime | None, timedelta | None, dict[str, Any] | None, timedelta | None
        ],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        sxm_status_queue = kwargs.pop("sxm_status_queue")
        SXMStatusSubscriber.__init__(self, sxm_status_queue)

        hls_stream_queue = kwargs.pop("hls_stream_queue")
        HLSStatusSubscriber.__init__(self, hls_stream_queue)
        super().__init__(*args, **kwargs)

        self._event_queues = [self.hls_stream_queue, self.sxm_status_queue]

        self._state = PlayerState()
        self._state.sxm_running = sxm_status
        self._state.update_stream_data(stream_data)
        self._state.set_raw_live(raw_live_data)
