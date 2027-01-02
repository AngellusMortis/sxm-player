"""Supervise worker processes for the player."""

from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import signal
import time
from multiprocessing import Process, current_process
from typing import TYPE_CHECKING, Any, Self, TypeVar

from sxm.player.event_queue import Queue
from sxm.player.signals import (
    SharedFlag,
    default_signal_handler,
    init_signals,
)
from sxm.player.utils import (
    LOG_ROTATE_INTERVAL,
    LogFileHandlerChoice,
    LogHandlerChoice,
    configure_root_logger,
    keep_previous_log,
    path_uri,
    rotate_log,
)
from sxm.player.workers import BaseWorker, HLSStatusSubscriber, SXMStatusSubscriber

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

STOP_WAIT_SECS = 3.0
RESTART_COOLDOWN = 30.0
DEAD_CHECK_INTERVAL = 1.0
# per-SIGTERM wait during termination. The worker's signal handler only
# raises its interrupt on the third SIGTERM, and an interrupt raised during
# a blocking call (e.g. an httpx read) lands once that call unwinds —
# shorter waits escalate to SIGKILL before a graceful exit can finish
TERMINATE_JOIN_SECS = 3.0
# how often the startup wait checks whether the process died first; the
# readiness signal itself is the startup event
STARTUP_POLL_SECS = 0.1

# how to spawn a worker again from scratch: (class, args, kwargs). Queues are
# deliberately absent -- create_worker builds fresh ones for the new process
WorkerSpec = tuple[type[BaseWorker], tuple[Any, ...], dict[str, Any]]


def _sleep_secs(max_sleep: float, end_time: float = 999_999_999_999_999.9) -> float:
    # Calculate time left to sleep, no less than 0
    return max(0.0, min(end_time - time.monotonic(), max_sleep))


def worker_wrapper(
    worker_class: type[BaseWorker],
    log_level: str,
    file_log_level: str,
    log_file: Path | None,
    log_handler: LogHandlerChoice | None,
    log_file_handler: LogFileHandlerChoice,
    startup_event: SharedFlag,
    shutdown_event: SharedFlag,
    local_shutdown_event: SharedFlag,
    event_queue: Queue,
    sxm_status_queue: Queue | None,
    hls_stream_queue: Queue | None,
    name: str,
    *args: Any,
    **kwargs: Any,
) -> None:
    """Wrap a worker class for multiprocessing."""
    kwargs["name"] = name
    kwargs["startup_event"] = startup_event
    kwargs["shutdown_event"] = shutdown_event
    kwargs["local_shutdown_event"] = local_shutdown_event
    kwargs["event_queue"] = event_queue

    if issubclass(worker_class, SXMStatusSubscriber):
        kwargs["sxm_status_queue"] = sxm_status_queue

    if issubclass(worker_class, HLSStatusSubscriber):
        kwargs["hls_stream_queue"] = hls_stream_queue

    configure_root_logger(
        log_level, log_file, log_handler, log_file_handler, file_log_level
    )
    # log the resolved auth identity so a worker that picks up the wrong
    # profile's credentials is diagnosable from the logs alone
    from sxm.api.storage import current_profile  # noqa: PLC0415

    logging.getLogger(__name__).debug(
        "worker %s started (pid %s): auth profile %s",
        name,
        current_process().pid,
        current_profile(),
    )

    worker = worker_class(*args, **kwargs)
    return worker.start()


class Worker:
    """Hold a worker process and its queues."""

    startup_event: SharedFlag
    shutdown_event: SharedFlag
    local_shutdown_event: SharedFlag
    process: Process
    worker_class: type[BaseWorker]
    name: str
    sxm_status_queue: Queue | None = None
    hls_stream_queue: Queue | None = None
    spec: WorkerSpec | None = None
    # channel a channel-scoped worker (hls_<id>, archiver_<id>, ...) is
    # bound to; None for shared workers. Handlers use it to route
    # channel-scoped events (metadata, kill) to the right workers
    channel_id: str | None = None

    def __init__(
        self,
        logger: logging.Logger,
        log_level: str,
        file_log_level: str,
        log_file: Path | None,
        log_handler: LogHandlerChoice | None,
        log_file_handler: LogFileHandlerChoice,
        worker_class: type[BaseWorker],
        shutdown_event: SharedFlag,
        event_queue: Queue,
        sxm_status_queue: Queue | None,
        hls_stream_queue: Queue | None,
        name: str,
        *args: Any,
        **kwargs: Any,
    ) -> None:

        self.name = name
        self.worker_class = worker_class
        self.log = logger
        self.startup_event = SharedFlag()
        self.shutdown_event = shutdown_event
        self.local_shutdown_event = SharedFlag()
        self.sxm_status_queue = sxm_status_queue
        self.hls_stream_queue = hls_stream_queue

        self.process = Process(
            target=worker_wrapper,
            # naming the process puts the worker name in the %(processName)s
            # log field, replacing the hostname in the log line
            name=name,
            args=(
                worker_class,
                log_level,
                file_log_level,
                log_file,
                log_handler,
                log_file_handler,
                self.startup_event,
                self.shutdown_event,
                self.local_shutdown_event,
                event_queue,
                sxm_status_queue,
                hls_stream_queue,
                name,
                *args,
            ),
            kwargs=kwargs,
        )

    def start(self, *, debug: bool) -> None:
        """Start the process and wait for it to signal ready."""
        self.log.debug("Starting worker: %s", self.name)
        self.process.start()

        timeout = self.worker_class.STARTUP_TIMEOUT
        if debug:
            # a debug session may sit at a breakpoint before run() starts
            timeout = 999_999_999_999_999

        started, detail = self._wait_for_startup(timeout)

        self.log.debug("Startup Event: %s got %s", self.name, started)
        if not started:
            self.terminate()
            msg = f"Process {self.name} failed to startup: {detail}"
            raise RuntimeError(msg)

    def _wait_for_startup(self, timeout: float) -> tuple[bool, str]:
        """
        Wait for the worker's startup ("ready") event, watching for the.

        process dying first.

        Readiness is event driven: the poll loop exists only because a
        bare `Event.wait` cannot notice a worker that crashed before
        signalling ready.
        """
        deadline = time.monotonic() + timeout

        while not self.startup_event.wait(STARTUP_POLL_SECS):
            if not self.process.is_alive():
                exitcode = self.process.exitcode
                self.process.join()
                return False, f"died during startup (exitcode {exitcode})"
            if time.monotonic() >= deadline:
                return False, f"did not signal ready after {timeout} seconds"
        return True, ""

    def full_stop(self, wait_time: float = STOP_WAIT_SECS) -> None:
        """Stop the worker, waiting up to `wait_time` for it to exit."""
        self.log.debug("stopping: %s", self.name)
        self.local_shutdown_event.set()
        self.process.join(wait_time)
        if self.process.is_alive():
            self.terminate()

    def terminate(self) -> bool:
        """Terminate the worker process."""
        self.log.debug("Terminating: %s", self.name)

        num_tries = 3
        tries = num_tries
        while tries and self.process.is_alive():
            self.process.terminate()
            self.process.join(TERMINATE_JOIN_SECS)
            tries -= 1

        if self.process.is_alive():
            self.log.warning("%s ignored SIGTERM, escalating to SIGKILL", self.name)
            self._kill_tree()

        if self.process.is_alive():
            self.log.error(
                "Failed to terminate %s after %s attempts", self.name, num_tries
            )
            return False
        self.process.join()
        self.log.info("Terminated %s after %s attempt(s)", self.name, num_tries - tries)
        return True

    def _kill_tree(self) -> None:
        """SIGKILLs the worker and any grandchildren."""
        # walk /proc/<pid>/task/<pid>/children (Linux) instead of psutil
        if self.process.pid is not None:
            for pid in _descendants(self.process.pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        self.process.kill()
        self.process.join(1.0)


def _descendants(pid: int) -> list[int]:
    """PIDs of every process descended from `pid`, via /proc."""
    result: list[int] = []
    stack = [pid]
    while stack:
        current = stack.pop()
        try:
            raw = pathlib.Path(f"/proc/{current}/task/{current}/children").read_text()
        except OSError:
            continue
        children = [int(child) for child in raw.split()]
        result.extend(children)
        stack.extend(children)
    return result


RunnerType = TypeVar("RunnerType", bound="Runner")


class Runner:
    """Supervise worker processes and their event queues."""

    workers: dict[str, Worker]
    queues: list[Queue]
    shutdown_event: SharedFlag
    event_queue: Queue
    log: logging.Logger
    log_level: str
    file_log_level: str
    log_file: Path | None
    log_handler: LogHandlerChoice | None
    log_file_handler: LogFileHandlerChoice

    def __init__(
        self,
        log_file: Path | None,
        *,
        debug: bool,
        log_handler: LogHandlerChoice | None = LogHandlerChoice.AUTO,
        log_file_handler: LogFileHandlerChoice = LogFileHandlerChoice.JSON,
        log_file_debug: bool = False,
    ) -> None:
        self.workers = {}
        self.queues = []
        self.shutdown_event = SharedFlag()
        self.event_queue = self.create_queue()
        self._next_check = 0.0
        self._restarts: dict[str, float] = {}

        log_level = "INFO"
        if debug:
            log_level = "DEBUG"

        # the file destination follows the console's verbosity unless
        # --log-file-verbose/--no-log-file-verbose opts it in or out
        self.file_log_level = log_level
        if log_file_debug:
            self.file_log_level = "DEBUG"

        # label the parent process so its logs carry a name instead of the
        # generic MainProcess
        current_process().name = "runner"

        if log_file is not None:
            keep_previous_log(log_file)
        self._next_log_rotation = time.monotonic() + LOG_ROTATE_INTERVAL.total_seconds()

        configure_root_logger(
            log_level, log_file, log_handler, log_file_handler, self.file_log_level
        )
        self.log = logging.getLogger("sxm.player")
        if log_file is not None:
            self.log.info(
                "File logging enabled: %s (%s, %s)",
                path_uri(log_file),
                log_file_handler.value,
                self.file_log_level,
            )
        self.log_level = log_level
        self.log_file = log_file
        self.log_handler = log_handler
        self.log_file_handler = log_file_handler

    def __enter__(self) -> Self:
        """Enter the context manager, initializing signal handlers."""
        init_signals(
            self.shutdown_event, default_signal_handler, default_signal_handler
        )

        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool:
        """Exit the context manager, stopping all workers."""
        if exc_type:
            self.log.error(
                "Exception: %s",
                exc_val,
                exc_info=(exc_type, exc_val, exc_tb) if exc_val else False,
            )

        self.stop_workers()
        self.stop_queues()

        # -- Don't eat exceptions that reach here.
        return not exc_type

    def stop_workers(self) -> tuple[int, int]:
        """Stop all workers and their queues."""
        self.shutdown_event.set()
        end_time = time.monotonic() + STOP_WAIT_SECS
        num_terminated = 0
        num_failed = 0

        # Gracefully let the process try to stop
        for worker in self.workers.values():
            join_secs = _sleep_secs(STOP_WAIT_SECS, end_time)
            worker.process.join(join_secs)

        still_running: dict[str, Worker] = {}
        while len(self.workers.keys()) > 0:
            first_key = next(iter(self.workers.keys()))
            worker = self.workers.pop(first_key)
            terminated, failed, running = self.stop_worker(worker)

            num_terminated += terminated
            num_failed += failed
            if running:
                still_running[worker.name] = worker

        self.workers = still_running
        return num_failed, num_terminated

    def stop_worker(self, worker: Worker) -> tuple[int, int, bool]:
        """Stop a single worker."""
        terminated = 0
        failed = 0
        running = False

        if worker.process.is_alive():
            if worker.terminate():
                terminated = 1
            else:
                failed = 1
                running = True
        else:
            exitcode = worker.process.exitcode
            # a worker the runner itself stops dies on a signal (negative
            # exitcode: -SIGTERM from terminate(), -SIGINT when the whole
            # tree is interrupted); either is an expected stop, not an
            # error. Only a positive nonzero exit code is a real failure.
            # The exitcode is logged either way so the log still says how
            # each worker stopped
            if exitcode is None or exitcode <= 0:
                self.log.debug(
                    "Process %s stopped successfully (exitcode %s)",
                    worker.name,
                    exitcode,
                )
            else:
                self.log.error(
                    "Process %s ended with exitcode %s", worker.name, exitcode
                )
                terminated = 2

        return (terminated, failed, running)

    def stop_queues(self) -> int:
        """Stop all event queues."""
        num_items_left = 0
        # -- Clear the queues list and close all associated queues
        for q in self.queues:
            num_items_left += q.safe_drain()
            q.close()

        # -- Wait for all queue threads to stop. A feeder wedged mid-write
        # of an oversized event (its reader already gone) is abandoned
        # instead of hanging the shutdown; the events it holds are lost
        num_wedged = 0
        while self.queues:
            q = self.queues.pop(0)
            if not q.safe_join_thread():
                num_wedged += 1

        if num_wedged:
            self.log.error(
                "%s queue feeder(s) still hold undelivered events; "
                "abandoned to unblock shutdown",
                num_wedged,
            )
        return num_items_left

    def create_queue(self, *args: Any, **kwargs: Any) -> Queue:
        """Create an event queue."""
        queue = Queue(*args, **kwargs)
        self.queues.append(queue)

        return queue

    def create_worker(
        self, worker_class: type[BaseWorker], name: str, *args: Any, **kwargs: Any
    ) -> Worker:
        """Create a worker process."""
        sxm_status_queue: Queue | None = None
        hls_stream_queue: Queue | None = None
        if issubclass(worker_class, SXMStatusSubscriber):
            sxm_status_queue = self.create_queue()

        if issubclass(worker_class, HLSStatusSubscriber):
            hls_stream_queue = self.create_queue()

        worker = Worker(
            self.log,
            self.log_level,
            self.file_log_level,
            self.log_file,
            self.log_handler,
            self.log_file_handler,
            worker_class,
            self.shutdown_event,
            self.event_queue,
            sxm_status_queue,
            hls_stream_queue,
            name,
            *args,
            **kwargs,
        )
        worker.spec = (worker_class, args, kwargs)
        worker.channel_id = kwargs.get("channel_id")
        # register before starting: _start_process raises when the child
        # dies before signalling ready, and a worker missing from this
        # registry can never be reaped by check_dead_workers, so a failed
        # restart would never be retried
        self.workers[name] = worker
        worker.start(debug=self.log_level == "DEBUG")
        return worker

    def rotate_log_file(self) -> bool:
        """Rotates the log file once a day; returns whether it did."""
        if self.log_file is None or time.monotonic() < self._next_log_rotation:
            return False
        self._next_log_rotation = time.monotonic() + LOG_ROTATE_INTERVAL.total_seconds()

        try:
            rotate_log(self.log_file)
        except OSError:
            self.log.exception("could not rotate the log file")
            return False

        self.log.info("rotated the log file: %s", path_uri(self.log_file))
        return True

    def check_dead_workers(self) -> dict[str, WorkerSpec | None]:
        """
        Reaps dead workers, releasing their queues and pruning them from.

        the registry; returns the spawn specs of the reaped workers so the
        caller can decide what to do next.
        """
        now = time.monotonic()

        if now < self._next_check:
            return {}
        self._next_check = now + DEAD_CHECK_INTERVAL

        dead: dict[str, WorkerSpec | None] = {}
        for name, worker in list(self.workers.items()):
            if worker.process.is_alive():
                continue

            # the process is dead; joining only reaps the zombie
            worker.process.join()
            exitcode = worker.process.exitcode
            # `exitcode == 0` cannot be trusted as "intentional":
            # `EventedWorker.run` catches exceptions and still exits 0, so
            # only the shutdown flags mark a deliberate stop
            if self.shutdown_event.is_set() or worker.local_shutdown_event.is_set():
                self.log.info("Worker %s stopped (exitcode %s)", name, exitcode)
            else:
                self.log.error(
                    "Worker %s died unexpectedly (exitcode %s)", name, exitcode
                )

            # its subscriber queues are now unread; close and untrack them
            # so events stop being delivered to a ghost reader
            for queue in (worker.sxm_status_queue, worker.hls_stream_queue):
                if queue is not None:
                    queue.safe_close()
                    if queue in self.queues:
                        self.queues.remove(queue)

            dead[name] = worker.spec
            del self.workers[name]

        return dead

    def restart_worker(self, name: str, spec: WorkerSpec) -> bool:
        """
        Respawns a worker from its spawn spec, at most once per.

        `RESTART_COOLDOWN` seconds per worker name.
        """
        # `time.monotonic()` has no defined epoch: on a freshly-booted (or

        # VM-restored) machine it starts near zero, so "never restarted"
        # must be an absent entry, never epoch 0 — a zero sentinel would
        # land every first restart inside the cooldown window
        last_restart = self._restarts.get(name)
        if last_restart is not None and (
            time.monotonic() - last_restart < RESTART_COOLDOWN
        ):
            self.log.debug(
                "Not restarting %s: died again within the %s second restart cooldown",
                name,
                RESTART_COOLDOWN,
            )
            return False

        worker_class, args, kwargs = spec
        self._restarts[name] = time.monotonic()
        self.log.warning("Restarting %s after it died unexpectedly", name)
        self.create_worker(worker_class, name, *args, **kwargs)
        return True
