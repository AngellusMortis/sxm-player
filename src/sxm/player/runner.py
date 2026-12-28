from __future__ import annotations

import contextlib
import logging
import time
from multiprocessing import Process, current_process
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type, TypeVar

import psutil

from sxm.player.queue import Queue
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
WorkerSpec = Tuple[Type[BaseWorker], Tuple[Any, ...], Dict[str, Any]]


def _sleep_secs(max_sleep, end_time=999_999_999_999_999.9):
    # Calculate time left to sleep, no less than 0
    return max(0.0, min(end_time - time.monotonic(), max_sleep))


def worker_wrapper(
    worker_class: Type[BaseWorker],
    log_level: str,
    file_log_level: str,
    log_file: Optional[Path],
    log_handler: Optional[LogHandlerChoice],
    log_file_handler: LogFileHandlerChoice,
    startup_event: SharedFlag,
    shutdown_event: SharedFlag,
    local_shutdown_event: SharedFlag,
    event_queue: Queue,
    sxm_status_queue: Optional[Queue],
    hls_stream_queue: Optional[Queue],
    name: str,
    *args,
    **kwargs,
):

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

    worker = worker_class(*args, **kwargs)
    return worker.start()


class Worker:
    startup_event: SharedFlag
    shutdown_event: SharedFlag
    local_shutdown_event: SharedFlag
    process: Process
    name: str
    sxm_status_queue: Optional[Queue] = None
    hls_stream_queue: Optional[Queue] = None
    spec: Optional[WorkerSpec] = None
    # channel a channel-scoped worker (hls_<id>, archiver_<id>, ...) is
    # bound to; None for shared workers. Handlers use it to route
    # channel-scoped events (metadata, kill) to the right workers
    channel_id: Optional[str] = None

    def __init__(
        self,
        logger: logging.Logger,
        log_level: str,
        file_log_level: str,
        log_file: Optional[Path],
        log_handler: Optional[LogHandlerChoice],
        log_file_handler: LogFileHandlerChoice,
        worker_class: Type[BaseWorker],
        shutdown_event: SharedFlag,
        event_queue: Queue,
        sxm_status_queue: Optional[Queue],
        hls_stream_queue: Optional[Queue],
        name: str,
        debug: bool,
        *args,
        **kwargs,
    ):

        self.name = name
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

        self.log.debug(f"Starting worker: {name}")
        self.process.start()

        timeout = worker_class.STARTUP_TIMEOUT
        if debug:
            # a debug session may sit at a breakpoint before run() starts
            timeout = 999_999_999_999_999

        started, detail = self._wait_for_startup(timeout)

        self.log.debug(f"Startup Event: {name} got {started}")
        if not started:
            self.terminate()
            raise RuntimeError(f"Process {name} failed to startup: {detail}")

    def _wait_for_startup(self, timeout: float) -> Tuple[bool, str]:
        """
        Waits for the worker's startup ("ready") event, watching for the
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

    def full_stop(self, wait_time=STOP_WAIT_SECS):
        self.log.debug(f"stopping: {self.name}")
        self.local_shutdown_event.set()
        self.process.join(wait_time)
        if self.process.is_alive():
            self.terminate()

    def terminate(self):
        self.log.debug(f"Terminating: {self.name}")

        num_tries = 3
        tries = num_tries
        while tries and self.process.is_alive():
            self.process.terminate()
            self.process.join(TERMINATE_JOIN_SECS)
            tries -= 1

        if self.process.is_alive():
            self.log.warning(f"{self.name} ignored SIGTERM, escalating to SIGKILL")
            self._kill_tree()

        if self.process.is_alive():
            self.log.error(
                f"Failed to terminate {self.name} after {num_tries} attempts"
            )
            return False
        self.process.join()
        self.log.info(f"Terminated {self.name} after {num_tries - tries} attempt(s)")
        return True

    def _kill_tree(self):
        """SIGKILLs the worker and any grandchildren (e.g. its ffmpeg)."""

        try:
            parent = psutil.Process(self.process.pid)
            children = parent.children(recursive=True)
        except psutil.NoSuchProcess:
            children = []

        for child in children:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()

        with contextlib.suppress(psutil.NoSuchProcess):
            self.process.kill()
        self.process.join(1.0)


RunnerType = TypeVar("RunnerType", bound="Runner")


class Runner:
    workers: Dict[str, Worker]
    queues: List[Queue]
    shutdown_event: SharedFlag
    event_queue: Queue
    log: logging.Logger
    log_level: str
    file_log_level: str
    log_file: Optional[Path]
    log_handler: Optional[LogHandlerChoice]
    log_file_handler: LogFileHandlerChoice

    def __init__(
        self,
        log_file: Optional[Path],
        debug: bool,
        log_handler: Optional[LogHandlerChoice] = LogHandlerChoice.AUTO,
        log_file_handler: LogFileHandlerChoice = LogFileHandlerChoice.JSON,
        log_file_debug: bool = False,
    ):
        self.workers = {}
        self.queues = []
        self.shutdown_event = SharedFlag()
        self.event_queue = self.create_queue()
        self._next_check = 0.0
        self._restarts: Dict[str, float] = {}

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
        self.log_level = log_level
        self.log_file = log_file
        self.log_handler = log_handler
        self.log_file_handler = log_file_handler

    def __enter__(self) -> Runner:  # noqa: PYI034
        # "Runner" as a string annotation (not Self): typing_extensions is
        # pinned below 4.0 in the frozen dependency set, and `Self` is 4.0+
        init_signals(
            self.shutdown_event, default_signal_handler, default_signal_handler
        )

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.log.error(
                f"Exception: {exc_val}", exc_info=(exc_type, exc_val, exc_tb)
            )

        self.stop_workers()
        self.stop_queues()

        # -- Don't eat exceptions that reach here.
        return not exc_type

    def stop_workers(self) -> Tuple[int, int]:
        self.shutdown_event.set()
        end_time = time.monotonic() + STOP_WAIT_SECS
        num_terminated = 0
        num_failed = 0

        # Gracefully let the process try to stop
        for worker in self.workers.values():
            join_secs = _sleep_secs(STOP_WAIT_SECS, end_time)
            worker.process.join(join_secs)

        still_running: Dict[str, Worker] = {}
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

    def stop_worker(self, worker) -> Tuple[int, int, bool]:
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
            if exitcode:
                self.log.error(f"Process {worker.name} ended with exitcode {exitcode}")
                terminated = 2
            else:
                self.log.debug(f"Process {worker.name} stopped successfully")

        return (terminated, failed, running)

    def stop_queues(self) -> int:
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
                f"{num_wedged} queue feeder(s) still hold undelivered events; "
                "abandoned to unblock shutdown"
            )
        return num_items_left

    def create_queue(self, *args, **kwargs) -> Queue:
        queue = Queue(*args, **kwargs)
        self.queues.append(queue)

        return queue

    def create_worker(
        self, worker_class: Type[BaseWorker], name: str, *args, **kwargs
    ) -> Worker:

        sxm_status_queue: Optional[Queue] = None
        hls_stream_queue: Optional[Queue] = None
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
            self.log_level == "DEBUG",
            *args,
            **kwargs,
        )
        worker.spec = (worker_class, args, kwargs)
        worker.channel_id = kwargs.get("channel_id")
        self.workers[name] = worker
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

        self.log.info(f"rotated the log file: {path_uri(self.log_file)}")
        return True

    def check_dead_workers(self) -> Dict[str, Optional[WorkerSpec]]:
        """
        Reaps dead workers, releasing their queues and pruning them from
        the registry; returns the spawn specs of the reaped workers so the
        caller can decide what to do next.
        """

        now = time.monotonic()
        if now < self._next_check:
            return {}
        self._next_check = now + DEAD_CHECK_INTERVAL

        dead: Dict[str, Optional[WorkerSpec]] = {}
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
                self.log.info(f"Worker {name} stopped (exitcode {exitcode})")
            else:
                self.log.error(f"Worker {name} died unexpectedly (exitcode {exitcode})")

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
        Respawns a worker from its spawn spec, at most once per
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
                f"Not restarting {name}: died again within the "
                f"{RESTART_COOLDOWN} second restart cooldown"
            )
            return False

        worker_class, args, kwargs = spec
        self._restarts[name] = time.monotonic()
        self.log.warning(f"Restarting {name} after it died unexpectedly")
        self.create_worker(worker_class, name, *args, **kwargs)
        return True
