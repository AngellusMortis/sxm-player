"""Tests for signal handling."""

from __future__ import annotations

import multiprocessing
import os
import signal
import threading
import time

import pytest

from sxm.player.signals import (
    SharedFlag,
    SignalObject,
    TerminateInterrupt,
    default_signal_handler,
    init_signals,
    interrupt_signal_handler,
)


def test_default_signal_handler_requests_shutdown_without_raising() -> None:
    """Test default_signal_handler requesting shutdown without raising."""
    # a termination request sets the shutdown event and counts up toward a
    # forced raise; the first requests let the loop wind down cleanly
    shutdown_event = threading.Event()
    sig = SignalObject(shutdown_event)

    default_signal_handler(sig, TerminateInterrupt, signal.SIGTERM, None)
    default_signal_handler(sig, TerminateInterrupt, signal.SIGTERM, None)

    assert sig.terminate_called == 2
    assert shutdown_event.is_set()


def test_default_signal_handler_raises_after_max_terminates() -> None:
    """Test default_signal_handler raising once terminate requests hit the cap."""
    # once the request count reaches the cap, the handler forces the loop
    # to die with the terminate exception
    shutdown_event = threading.Event()
    sig = SignalObject(shutdown_event)

    for _ in range(SignalObject.MAX_TERMINATE_CALLED - 1):
        default_signal_handler(sig, TerminateInterrupt, signal.SIGTERM, None)

    with pytest.raises(TerminateInterrupt):
        default_signal_handler(sig, TerminateInterrupt, signal.SIGTERM, None)

    assert sig.terminate_called == SignalObject.MAX_TERMINATE_CALLED
    assert shutdown_event.is_set()


def test_interrupt_signal_handler_raises_keyboard_interrupt() -> None:
    """Test interrupt_signal_handler raising KeyboardInterrupt."""
    # SIGINT always interrupts immediately with KeyboardInterrupt, like
    # Ctrl-C does
    shutdown_event = threading.Event()
    sig = SignalObject(shutdown_event)

    with pytest.raises(KeyboardInterrupt):
        interrupt_signal_handler(sig, KeyboardInterrupt, signal.SIGINT, None)


def test_init_signals_returns_tracker_for_shutdown_event() -> None:
    """Test init_signals returning a tracker for the shutdown event."""
    # the installed handlers are process-global, so every install is paired
    # with a restore in a finally; this test only inspects the result
    shutdown_event = threading.Event()
    original_int = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)

    try:
        sig = init_signals(
            shutdown_event,
            interrupt_signal_handler,
            default_signal_handler,
        )

        assert sig.shutdown_event is shutdown_event
        assert sig.terminate_called == 0
        assert callable(signal.getsignal(signal.SIGINT))
        assert callable(signal.getsignal(signal.SIGTERM))
    finally:
        signal.signal(signal.SIGINT, original_int)
        signal.signal(signal.SIGTERM, original_term)


def test_shared_flag_round_trips_through_spawned_process() -> None:
    """Test SharedFlag round-tripping through a spawned process."""
    # SharedFlag replaces multiprocessing.Event for the shutdown/startup
    # flags, so it must pickle to a spawned worker process and stay
    # settable from there; multiprocessing.Event's semaphore is not
    # released when a holder dies mid-set(), which is exactly the
    # deadlock SharedFlag exists to prevent
    ctx = multiprocessing.get_context("spawn")
    flag = SharedFlag()
    assert not flag.is_set()

    # target the bound method directly: the child sets the flag without
    # needing a picklable local function
    process = ctx.Process(target=flag.set)
    process.start()
    process.join(10)

    assert process.exitcode == 0
    assert flag.is_set()
    assert flag.wait(0)


def test_shared_flag_wait_times_out() -> None:
    """Test SharedFlag.wait timing out and a real SIGTERM reaching the handler."""
    flag = SharedFlag()

    started = time.monotonic()
    assert not flag.wait(0.2)

    assert time.monotonic() - started >= 0.2
    # delivering a real SIGTERM to this process runs the installed default
    # handler: the shutdown event is set on the first request
    shutdown_event = threading.Event()
    original_int = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)

    try:
        sig = init_signals(
            shutdown_event,
            interrupt_signal_handler,
            default_signal_handler,
        )

        os.kill(os.getpid(), signal.SIGTERM)

        assert sig.terminate_called == 1
        assert shutdown_event.is_set()
    finally:
        signal.signal(signal.SIGINT, original_int)
        signal.signal(signal.SIGTERM, original_term)
