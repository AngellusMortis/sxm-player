"""Provide signal handling helpers for workers."""

from __future__ import annotations

import ctypes
import functools
import signal
import time
from multiprocessing import sharedctypes
from typing import TYPE_CHECKING, Any, Never, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

# how often SharedFlag.wait polls the shared byte: short enough that
# waiters react quickly, rare enough not to burn CPU
FLAG_POLL_SECS = 0.05


class TerminateInterrupt(BaseException):
    """Raise when a terminate signal is received."""


class SharedFlag:
    """
    A process-shared boolean flag with no lock to deadlock on.

    ``multiprocessing.Event`` is a condition variable over a POSIX
    semaphore. If a process dies while inside ``Event.set()`` or
    ``is_set()``, the semaphore is never posted again and every later
    ``set()``/``is_set()`` in any process blocks forever — including the
    ones inside signal handlers, which wedges the entire tree so even
    Ctrl-C dies. A lock-free shared ``c_bool`` cannot block: reads and
    writes are single-byte operations, so they finish inside signal
    handlers and survive any process dying mid-operation.
    """

    def __init__(self, *, value: bool = False) -> None:
        # lock=False keeps the raw ctypes object, with no embedded
        # multiprocessing lock that a dead process could leak
        self._flag = sharedctypes.Value(ctypes.c_bool, value, lock=False)

    def set(self) -> None:
        """Set the flag."""
        self._flag.value = True

    def is_set(self) -> bool:
        """Check if the flag is set."""
        return bool(self._flag.value)

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the flag to be set, up to `timeout`."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                return False
            sleep_for = (
                FLAG_POLL_SECS
                if remaining is None
                else min(FLAG_POLL_SECS, max(remaining, 0.0))
            )
            time.sleep(sleep_for)
        return True


class SettableFlag(Protocol):
    """Anything with a `set()` the signal handlers can fire."""

    def set(self) -> None:
        """Set the flag."""
        ...


class SignalObject:
    """Hold signal state for a worker."""

    MAX_TERMINATE_CALLED = 3

    def __init__(self, shutdown_event: SettableFlag) -> None:
        self.terminate_called = 0
        self.shutdown_event = shutdown_event


def interrupt_signal_handler(
    _signal_object: SignalObject,
    exception_class: type[BaseException],
    _signal_num: int,
    _current_stack_frame: object,
) -> Never:
    """Handle an interrupt signal."""
    raise exception_class()


def default_signal_handler(
    signal_object: SignalObject,
    exception_class: type[BaseException],
    _signal_num: int,
    _current_stack_frame: object,
) -> None:
    """Handle a signal with the default action."""
    signal_object.terminate_called += 1
    signal_object.shutdown_event.set()
    if signal_object.terminate_called >= signal_object.MAX_TERMINATE_CALLED:
        raise exception_class()


def init_signal(
    signal_num: int,
    signal_object: SignalObject,
    exception_class: type[BaseException],
    handler: Callable[..., Any],
) -> None:
    """Register a signal handler for one signal."""
    handler = functools.partial(handler, signal_object, exception_class)
    signal.signal(signal_num, handler)
    signal.siginterrupt(signal_num, False)  # noqa: FBT003  # stdlib siginterrupt(flag)


def init_signals(
    shutdown_event: SettableFlag,
    int_handler: Callable[..., Any],
    term_handler: Callable[..., Any],
) -> SignalObject:
    """Register signal handlers for all signals."""
    signal_object = SignalObject(shutdown_event)
    init_signal(signal.SIGINT, signal_object, KeyboardInterrupt, int_handler)
    init_signal(signal.SIGTERM, signal_object, TerminateInterrupt, term_handler)
    return signal_object
