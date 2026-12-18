import os
import time

import pytest

from sxm_player.queue import EventMessage, EventTypes, Queue


def _message(msg="hello"):
    return EventMessage("test-src", EventTypes.SXM_STATUS, msg)


@pytest.fixture
def make_queue():
    # mp.Queue leaks a semaphore + feeder thread if it is never closed;
    # every queue made through this factory gets torn down after the test.
    # safe_close() because a queue holding an event no one drained can
    # wedge its feeder mid-write, and an unbounded join_thread() in this
    # teardown would hang the whole pytest session
    created = []

    def factory(**kwargs) -> Queue:
        queue = Queue(**kwargs)
        created.append(queue)
        return queue

    yield factory

    for queue in created:
        queue.safe_close()


def test_event_message_fields():
    message = EventMessage("test-src", EventTypes.SXM_STATUS, "hello")

    assert message.msg_src == "test-src"
    assert message.msg_type == EventTypes.SXM_STATUS
    assert message.msg == "hello"
    assert message.msg_relay is None
    assert isinstance(message.id, float)
    assert str(message) == f"test-src - {EventTypes.SXM_STATUS}: hello"


def test_event_message_ids_are_ordered():
    first = _message()
    second = _message()

    # ids come from time.monotonic(), so a later message never sorts first
    assert second.id >= first.id


def test_queue_fifo(make_queue):
    queue = make_queue()

    assert queue.safe_put(_message("first")) is True
    assert queue.safe_put(_message("second")) is True

    assert queue.safe_get().msg == "first"
    assert queue.safe_get().msg == "second"


def test_safe_get_empty_returns_none(make_queue):
    queue = make_queue()

    assert queue.safe_get() is None


def test_safe_get_without_timeout_returns_immediately(make_queue):
    # timeout=None polls the queue without blocking
    queue = make_queue()

    assert queue.safe_get(timeout=None) is None

    queue.safe_put(_message())
    # mp.Queue's put is fed asynchronously, so give the feeder thread a
    # moment before the non-blocking poll can observe the item
    deadline = time.monotonic() + 1
    message = None
    while message is None and time.monotonic() < deadline:
        message = queue.safe_get(timeout=None)

    assert message is not None
    assert message.msg == "hello"


def test_safe_put_full_returns_false(make_queue):
    queue = make_queue(maxsize=1)

    assert queue.safe_put(_message()) is True
    assert queue.safe_put(_message()) is False


def test_drain_yields_remaining(make_queue):
    queue = make_queue()
    queue.safe_put(_message("first"))
    queue.safe_put(_message("second"))

    drained = list(queue.drain())

    assert [item.msg for item in drained] == ["first", "second"]
    assert queue.safe_get() is None


def test_safe_drain_counts_leftovers(make_queue):
    queue = make_queue()
    queue.safe_put(_message("first"))
    queue.safe_put(_message("second"))

    assert queue.safe_drain() == 2
    assert queue.safe_get() is None


def test_safe_drain_abandons_partial_frame(make_queue):
    # a producer killed mid-feed leaves a truncated frame in the pipe: the
    # length header promises more bytes than were written, and mp's
    # get() blocks forever completing the read — the bounded drain
    # abandons the wedged helper thread instead of hanging the caller
    queue = make_queue()
    # mp queues set _writer at runtime
    writer_fd = queue._writer.fileno()
    os.write(writer_fd, b"\x00\x00\x00\x10abc")

    started = time.monotonic()
    assert queue.safe_drain(timeout=0.5) == 0
    elapsed = time.monotonic() - started

    # the full grace period elapsed (the frame can never complete), but
    # the call came back instead of wedging
    assert 0.5 <= elapsed < 10


def test_safe_close_returns_leftover_count(make_queue):
    # safe_close reports how many events it drained on the way out so
    # shutdown logs can say whether anything was lost
    queue = make_queue()
    queue.safe_put(_message("first"))
    queue.safe_put(_message("second"))

    assert queue.safe_close() == 2


def test_safe_close_empty_returns_zero(make_queue):
    queue = make_queue()

    assert queue.safe_close() == 0


def test_safe_close_tolerates_already_closed_queue(make_queue):
    # teardown (and Runner.stop_queues) may meet a queue the test already
    # closed; get() refuses on a closed queue, so the drain is skipped and
    # only the join remains
    queue = make_queue()
    queue.safe_put(_message())
    queue.close()

    assert queue.safe_close() == 0


def test_safe_join_thread_waits_for_flushed_feeder(make_queue):
    # a healthy feeder flushes its buffer and exits on close(); the bounded
    # join then observes it finish and reports success
    queue = make_queue()
    queue.safe_put(_message())
    queue.close()

    assert queue.safe_join_thread() is True


def test_safe_join_thread_abandons_wedged_feeder(make_queue):
    # a pickled event far past the ~64 KiB pipe buffer blocks the feeder
    # mid-write forever when nothing ever drains it; joining it must be
    # bounded and abandon the feeder on expiry instead of hanging
    queue = make_queue()
    big = EventMessage("test-src", EventTypes.UPDATE_CHANNELS, "x" * (2 << 20))

    queue.put(big)
    queue.close()

    started = time.monotonic()
    joined = queue.safe_join_thread(timeout=0.5)
    elapsed = time.monotonic() - started

    # the full grace period elapsed (the feeder can never finish), but
    # the call came back instead of wedging the session
    assert joined is False
    assert 0.5 <= elapsed < 10
