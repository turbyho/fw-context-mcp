"""Prepare the units of an index run in processes, with the result of one process.

Nearly all of the work of a run is Python code over the cursors of libclang
(``_prepare.prepare_unit``), and the interpreter runs one thread of it at a
time.  Thus the units go to processes.  The main process keeps all that
decides the content of the index: it gives the files to their owners, and it
stores the units in the order of the run.

**The skip set.**  A unit leaves out the files that the units before it own,
thus its preparation needs their claims.  Each process works in two steps:

1. It parses its unit and sends the files that the parse reads and claims
   (``_claims.read_unit``).  It keeps the parse.
2. When the claims of all units before it are known, it gets its skip set and
   makes the ``PreparedUnit`` from the same parse.

The units go out in the order of the run.  Thus the first unit that waits for
its skip set always waits for units that a process works on, and never for one
that has no process.

**The check.**  The skip set comes from predictions.  ``take`` compares it
with the real one of the main loop, for the files that the unit reads.  When
they differ, the caller prepares the unit itself, as without processes.  Then
the plan goes on from the real skip set.  The same happens to a unit whose
prediction fails.  Thus a wrong prediction costs time and never changes a row.

**The end of a process.**  A process that dies (a crash of libclang, the
out-of-memory killer) stops the run with an error that names its unit.  The
unit is not left out: the index would look complete.  When the main process
goes, its processes read the end of their pipe and go too.
"""

from __future__ import annotations

import logging
import logging.handlers
import multiprocessing
import queue
import signal
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from multiprocessing.connection import wait
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # ``Pipe()`` gives a different class on Windows, with the same methods.
    if sys.platform == "win32":
        from multiprocessing.connection import PipeConnection as Connection
    else:
        from multiprocessing.connection import Connection

    from ._claims import UnitReads
    from ._prepare import PreparedUnit
    from ._usr import TypeDecisions

log = logging.getLogger(__name__)

# How long the main thread sleeps at most while it waits for a unit.  A wait
# without an end cannot be interrupted on Windows (Ctrl-C, a takeover).
_WAIT_S = 0.2
# The units that can wait for the store, for each process.  The store takes
# them in order, and the first unit of a run takes long: it owns most headers.
# With 2 for each process, the others stopped while it ran.  A limit is
# necessary, because each result waits in the memory of the main process
# (measured: 0.3 MB on average, 24 MB for the first unit of a run).
_AHEAD_PER_JOB = 8
# How long the end of a run waits for the thread that talks with the processes.
_JOIN_S = 5.0


class UnitWorkerError(RuntimeError):
    """A process that prepares units died, or failed in a way that no unit explains."""


@dataclass(frozen=True)
class _Settings:
    """What each process needs one time."""

    project_root: Path
    build_dir_patterns: list[str] | None
    with_refs: bool
    log_level: int


@dataclass
class UnitResult:
    """The answer for one unit.

    *prepared* is None when the unit cannot be parsed: the run leaves it out,
    as ``_unit_processor._parse_unit`` tells.  *seconds* is the time that the
    process worked on the unit.
    """

    prepared: PreparedUnit | None
    seconds: float


@dataclass
class _Answer:
    # None when the unit cannot be parsed.
    prepared: PreparedUnit | None
    seconds: float
    records: list[logging.LogRecord]
    # False when the prediction failed: the main process prepares the unit.
    is_complete: bool = True
    # The files of the skip set that the unit reads, None when the process got
    # the real skip set of the main process.
    skipped: frozenset[str] | None = None


@dataclass
class _Worker:
    process: Any
    connection: Connection
    # The index of the unit that it works on, or None.
    unit: int | None = None


@dataclass
class _Plan:
    """The first pass: the units and the owned files, in the order of the run."""

    # An index of a unit to parse, or the files that an unchanged unit owns.
    steps: Sequence[int | Collection[str]] = ()
    # The next step whose skip set is not known.
    position: int = 0
    # The files that the steps before *position* own.
    skip: set[str] = field(default_factory=set)
    reads: dict[int, UnitReads | None] = field(default_factory=dict)
    # {unit: its position in *steps*}
    position_of: dict[int, int] = field(default_factory=dict)


class UnitWorkerPool:
    """The processes of a command that indexes one build or more.  Use it as a context manager.

    The command owns the processes, thus they end with it, whatever stops a
    run.  A run starts them when it has units to parse, and stops them after
    its last parse: they hold memory, and the embeddings and the analysis
    after the parses need it.
    """

    def __init__(self, jobs: int) -> None:
        """*jobs* is the count of processes that the user set, 0 for the automatic count (``_jobs``)."""
        self._jobs = jobs
        self._workers: UnitWorkers | None = None

    def __enter__(self) -> UnitWorkerPool:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def start(
        self, units: Sequence[Any], *, to_parse: int,
        project_root: Path, build_dir_patterns: list[str] | None, with_refs: bool,
    ) -> UnitWorkers | None:
        """Start the processes for a run that parses *to_parse* of *units*, or give None for one process."""
        from ._jobs import count_jobs

        self.stop()
        jobs = count_jobs(self._jobs, units=to_parse)
        if jobs == 1:
            return None
        log.info("%d processes prepare the units", jobs)
        self._workers = UnitWorkers(
            units, jobs, project_root=project_root, build_dir_patterns=build_dir_patterns, with_refs=with_refs,
        )
        self._workers.open()
        return self._workers

    def stop(self) -> None:
        """End the processes; without processes, do nothing.

        The pool forgets the processes last: a signal can interrupt this
        function, and the end of the command then calls it again.
        """
        workers = self._workers
        if workers is None:
            return
        workers.close()
        self._workers = None
        if workers.prepared_again:
            log.info("%d unit(s) were prepared again: they own other files than planned", workers.prepared_again)


class UnitWorkers:
    """The processes of one index run (see ``UnitWorkerPool``).

    One thread of the main process talks with all processes, thus they work
    also while the main thread stores a unit.  Each change of the state is
    under ``_changed``.
    """

    def __init__(
        self, units: Sequence[Any], jobs: int, *,
        project_root: Path, build_dir_patterns: list[str] | None, with_refs: bool,
    ) -> None:
        self._units = units
        self._jobs = jobs
        self._settings = _Settings(
            project_root, build_dir_patterns, with_refs,
            logging.getLogger("fw_context_mcp").getEffectiveLevel(),
        )
        self._changed = threading.Condition()
        self._workers: list[_Worker] = []
        # The units that no process has yet: a skip set, or None for a unit of
        # the plan, whose skip set comes later.
        self._queue: deque[tuple[int, frozenset[str] | None]] = deque()
        self._plan = _Plan()
        self._sent: dict[int, frozenset[str]] = {}
        self._answers: dict[int, _Answer] = {}
        self._open = 0  # units that a process has, or whose answer waits
        self._plan_is_wrong = False
        self._error: str | None = None
        self._closed = False
        # The units that the main process prepared after a wrong prediction.
        self.prepared_again = 0
        self._wake_read, self._wake_write = multiprocessing.get_context("spawn").Pipe(duplex=False)
        self._thread = threading.Thread(target=self._serve, name="unit-workers", daemon=True)

    def open(self) -> None:
        """Start the processes and the thread that talks with them."""
        # "spawn" on each system: a fork of a process with threads and an open
        # database is not safe, and one method means one behaviour.
        context = multiprocessing.get_context("spawn")
        try:
            for number in range(self._jobs):
                here, there = context.Pipe()
                process = context.Process(
                    target=_run_worker, args=(there, self._settings), name=f"fw-context-unit-{number}", daemon=True,
                )
                # In the list before the start: a signal between the two must
                # not leave a process that nobody stops.
                self._workers.append(_Worker(process, here))
                process.start()
                there.close()
        except BaseException:
            self.close()
            raise
        self._thread.start()

    def close(self) -> None:
        """End the processes, also in the middle of their work.  A second call does nothing more.

        This function takes no lock.  A signal handler raises in the main
        thread at any point, also between the moment when it takes the lock
        and the moment when it would give it back.  The lock is then never
        free, and a function that waits for it here would wait for ever.  The
        processes end first: the thread then reads the end of each pipe.
        """
        self._closed = True
        self._wake()
        for worker in self._workers:
            if worker.process.pid is not None:
                worker.process.terminate()
        for worker in self._workers:
            if worker.process.pid is None:
                continue
            worker.process.join(5)
            if worker.process.is_alive():
                worker.process.kill()
                worker.process.join()
        if self._thread.ident is not None:
            self._thread.join(_JOIN_S)
            if self._thread.is_alive():
                log.debug("the thread of the unit workers still waits for the lock; it ends with this process")
                return
        for worker in self._workers:
            worker.connection.close()

    # ── The main thread ──

    def start(self, steps: Sequence[int | Collection[str]], decisions: TypeDecisions) -> None:
        """Prepare the units of *steps*: the first pass, with skip sets from predictions.

        *steps* is the order of the run: the index of each unit to parse, and
        the canonical paths of the files that an unchanged unit owns.
        """
        with self._changed:
            self._plan = _Plan(
                steps=steps, position_of={step: at for at, step in enumerate(steps) if isinstance(step, int)},
            )
            self._begin(((step, None) for step in steps if isinstance(step, int)), decisions)
        self._wake()

    def start_known(self, units: Iterable[tuple[int, frozenset[str]]], decisions: TypeDecisions) -> None:
        """Prepare each ``(unit, skip set)`` of *units*: a later pass, whose skip sets are known."""
        with self._changed:
            self._plan = _Plan()
            self._begin(units, decisions)
        self._wake()

    def _begin(self, queue: Iterable[tuple[int, frozenset[str] | None]], decisions: TypeDecisions) -> None:
        self._queue = deque(queue)
        self._sent.clear()
        self._answers.clear()
        self._plan_is_wrong = False
        for worker in self._workers:
            self._send(worker, ("decisions", decisions))

    def take(self, index: int, skip_files: Collection[str]) -> UnitResult | None:
        """Wait for the unit at *index* and return its result, or None when the caller must prepare it.

        *skip_files* is the real skip set of the unit.  None also for a unit
        that is not in the work of the processes, for example one that the run
        set to parsed in its loop.
        """
        with self._changed:
            planned = index in self._plan.position_of
            if planned and self._plan_is_wrong:
                self._correct_plan(index, skip_files)
            while index not in self._answers:
                if self._error is not None:
                    raise UnitWorkerError(self._error)
                if not self._is_expected(index):
                    return None
                self._changed.wait(_WAIT_S)
            answer = self._answers.pop(index)
            self._open -= 1
            usable = not planned or self._check(index, answer, skip_files)
        self._wake()
        if not usable:
            return None
        for record in answer.records:
            logger = logging.getLogger(record.name)
            if logger.isEnabledFor(record.levelno):
                logger.handle(record)
        return UnitResult(answer.prepared, answer.seconds)

    def _is_expected(self, index: int) -> bool:
        return any(worker.unit == index for worker in self._workers) or any(unit == index for unit, _ in self._queue)

    def _check(self, index: int, answer: _Answer, skip_files: Collection[str]) -> bool:
        """Tell if the skip set of *answer* was right, and note when the plan after it is wrong."""
        if not answer.is_complete:
            self._plan_is_wrong = True
            self.prepared_again += 1
            return False
        reads = self._plan.reads.get(index)
        if reads is None:
            return True  # not parsed: it claims nothing, with each skip set
        skipped = {path for path in reads.reads if path in skip_files}
        # A unit that failed after its parse claims nothing.
        claimed = answer.prepared.result.newly_seen_files if answer.prepared is not None else set()
        if skipped != answer.skipped or not claimed <= reads.reads:
            self._plan_is_wrong = True
            self.prepared_again += 1
            log.debug("%s: another skip set than planned, it is prepared again", self._name(index))
            return False
        if answer.prepared is None:
            self._plan.reads[index] = None
        if claimed != reads.claimed_with(skip_files):
            self._plan_is_wrong = True
        return True

    def _correct_plan(self, index: int, skip_files: Collection[str]) -> None:
        """Set the skip set of the plan from the real one of the unit at *index*.

        The units between it and the position of the plan have their skip set
        already; the check of ``take`` finds the ones that are wrong.
        """
        plan = self._plan
        start = plan.position_of[index]
        if start > plan.position:
            return
        skip = set(skip_files)
        for step in plan.steps[start:plan.position]:
            if isinstance(step, int):
                reads = plan.reads.get(step)
                skip |= reads.claimed_with(skip) if reads is not None else set()
            else:
                skip.update(step)
        plan.skip = skip
        self._plan_is_wrong = False

    # ── The thread that talks with the processes ──

    def _wake(self) -> None:
        try:
            self._wake_write.send_bytes(b"x")
        except OSError:
            log.debug("the thread of the unit workers is gone", exc_info=True)

    def _serve(self) -> None:
        try:
            self._serve_until_closed()
        except Exception:  # the boundary of the thread: the main thread waits for it, and must get the error
            with self._changed:
                self._error = f"the thread of the unit workers failed:\n{traceback.format_exc()}"
                self._changed.notify_all()

    def _serve_until_closed(self) -> None:
        connections = {worker.connection: worker for worker in self._workers}
        while True:
            with self._changed:
                if self._closed or self._error is not None:
                    self._changed.notify_all()
                    return
                self._give_work()
                self._advance_plan()
            ready = wait([*connections, self._wake_read])
            if self._wake_read in ready:
                self._wake_read.recv_bytes()
            for connection, worker in connections.items():
                if connection not in ready:
                    continue
                try:
                    # Outside the lock: a large result takes time to read.
                    message = connection.recv()
                except (EOFError, OSError):
                    message = None
                with self._changed:
                    if message is None:
                        self._died(worker)
                    else:
                        self._receive(worker, *message)
                    self._changed.notify_all()

    def _give_work(self) -> None:
        for worker in self._workers:
            if not self._queue or self._open >= self._jobs * (1 + _AHEAD_PER_JOB):
                return
            if worker.unit is None:
                index, skip = self._queue.popleft()
                worker.unit = index
                self._open += 1
                self._send(worker, ("unit", index, self._units[index], skip))

    def _advance_plan(self) -> None:
        """Send the skip set to each unit whose units before it are known, in order."""
        plan = self._plan
        while plan.position < len(plan.steps):
            step = plan.steps[plan.position]
            if isinstance(step, int):
                if step not in plan.reads:
                    return
                reads = plan.reads[step]
                if reads is not None:
                    skip = frozenset(path for path in reads.reads if path in plan.skip)
                    self._sent[step] = skip
                    for worker in self._workers:
                        if worker.unit == step:
                            self._send(worker, ("skip", skip))
                    plan.skip |= reads.claimed_with(plan.skip)
            else:
                plan.skip.update(step)
            plan.position += 1

    def _receive(self, worker: _Worker, kind: str, *content: Any) -> None:
        if kind == "reads":
            (self._plan.reads[worker.unit if worker.unit is not None else -1],) = content
        elif kind == "failed":
            (text,) = content
            self._error = f"cannot prepare {self._name(worker.unit)}:\n{text}"
        else:
            index, prepared, seconds, records = content
            if prepared is None and index in self._plan.position_of:
                self._plan.reads.setdefault(index, None)
            self._answers[index] = _Answer(
                prepared, seconds, records, is_complete=kind == "done", skipped=self._sent.pop(index, None),
            )
            worker.unit = None

    def _send(self, worker: _Worker, message: tuple) -> None:
        try:
            worker.connection.send(message)
        except OSError:
            self._died(worker)

    def _died(self, worker: _Worker) -> None:
        if self._error is not None or self._closed:
            return
        worker.process.join(1)
        code = worker.process.exitcode
        self._error = (
            f"the process that prepared {self._name(worker.unit)} ended with exit code {code}. "
            "A signal of the system (for example too little memory) or a crash of libclang ends it so. "
            "Use fewer processes ('fw-context index --jobs N'); with --jobs 1 the run uses no processes."
        )

    def _name(self, index: int | None) -> str:
        return "no unit" if index is None else str(self._units[index].file)


def _taken(records: queue.SimpleQueue[logging.LogRecord]) -> list[logging.LogRecord]:
    """Return the records of *records* and empty it."""
    taken = []
    while not records.empty():
        taken.append(records.get_nowait())
    return taken


def _run_worker(connection: Connection, settings: _Settings) -> None:
    """The main function of a process: answer the messages until the pipe ends."""
    # The main process handles these signals and then ends its processes.
    # Ctrl-C and a closed terminal reach each process of the group.
    for name in ("SIGINT", "SIGHUP", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, signal.SIG_IGN)
    # A QueueHandler gives a record the form that goes through a pipe.
    records: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
    root = logging.getLogger()
    root.handlers[:] = [logging.handlers.QueueHandler(records)]
    root.setLevel(settings.log_level)
    try:
        _answer(connection, settings, records)
    except (EOFError, BrokenPipeError, ConnectionResetError):
        return  # the main process is gone


def _answer(connection: Connection, settings: _Settings, records: queue.SimpleQueue[logging.LogRecord]) -> None:
    from ._unit_processor import skip_unparseable

    decisions: TypeDecisions | None = None
    while True:
        message = connection.recv()
        if message[0] == "decisions":
            decisions = message[1]
            continue
        _, index, unit, skip = message
        work = _Work(connection, settings, unit, skip, decisions)
        try:
            prepared = skip_unparseable(unit, work)
        except _NoPrediction:
            log.debug("%s: the files that it claims are not known early", unit.file, exc_info=True)
            connection.send(("no prediction", index, None, work.seconds, _taken(records)))
            continue
        except Exception:  # the boundary of the process: the text goes to the main process, which stops the run
            connection.send(("failed", traceback.format_exc()))
            continue
        connection.send(("done", index, prepared, work.seconds, _taken(records)))


class _NoPrediction(Exception):
    """``read_unit`` failed.  No subclass of the errors that mean "this unit cannot be parsed"."""


@dataclass
class _Work:
    """The preparation of one unit; a call does it, in one step or in the two steps of the module text."""

    connection: Connection
    settings: _Settings
    unit: Any
    skip: frozenset[str] | None
    decisions: TypeDecisions | None
    seconds: float = 0.0

    def __call__(self) -> PreparedUnit:
        from ._claims import read_unit
        from ._prepare import prepare_unit
        from .symbols import parse_unit

        parsed = self._timed(lambda: parse_unit(self.unit))
        skip = self.skip
        if skip is None:
            try:
                reads = self._timed(lambda: read_unit(parsed, self.unit.file.resolve()))
            except Exception as exc:  # each fault: the prediction is only a help, and the unit itself can be good
                raise _NoPrediction from exc
            self.connection.send(("reads", reads))
            _, skip = self.connection.recv()
        return self._timed(lambda: prepare_unit(
            self.unit, self.settings.project_root, with_refs=self.settings.with_refs, skip_files=skip,
            decisions=self.decisions, build_dir_patterns=self.settings.build_dir_patterns, parsed=parsed,
        ))

    def _timed(self, call: Callable[[], Any]) -> Any:
        """Run *call* and add its time: the time of the wait for the skip set is no work."""
        start = time.monotonic()
        try:
            return call()
        finally:
            self.seconds += time.monotonic() - start
