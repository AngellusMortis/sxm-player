import os
import signal
import threading

import pytest

from sxm_player.signals import (
    SignalObject,
    TerminateInterrupt,
    default_signal_handler,
    init_signals,
    interrupt_signal_handler,
)


def test_default_signal_handler_requests_shutdown_without_raising():
    # a termination request sets the shutdown event and counts up toward a
    # forced raise; the first requests let the loop wind down cleanly
    shutdown_event = threading.Event()
    sig = SignalObject(shutdown_event)

    default_signal_handler(sig, TerminateInterrupt, signal.SIGTERM, None)
    default_signal_handler(sig, TerminateInterrupt, signal.SIGTERM, None)

    assert sig.terminate_called == 2
    assert shutdown_event.is_set()


def test_default_signal_handler_raises_after_max_terminates():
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


def test_interrupt_signal_handler_raises_keyboard_interrupt():
    # SIGINT always interrupts immediately with KeyboardInterrupt, like
    # Ctrl-C does
    shutdown_event = threading.Event()
    sig = SignalObject(shutdown_event)

    with pytest.raises(KeyboardInterrupt):
        interrupt_signal_handler(sig, KeyboardInterrupt, signal.SIGINT, None)


def test_init_signals_returns_tracker_for_shutdown_event():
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


def test_installed_sigterm_handler_sets_shutdown_event():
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
