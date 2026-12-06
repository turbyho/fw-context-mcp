"""The watch of the source tree of one project, for the daemon.

The task sets the pending flag for each change of a C/C++ file of the
project (:func:`_watch_scope.is_source_file`), until shutdown.

A watch is a "generation": one ``awatch`` over a fixed list of paths.  On
Linux the list is each directory that :func:`_watch_scope.watch_tree`
keeps, each with a watch that is not recursive.  Elsewhere it is the
project root, with one recursive watch.  The module docstring of
``_watch_scope`` gives the reasons.

On Linux the list changes: a new directory, a renamed directory, or new
patterns after an index run.  watchfiles cannot add a path to a running
watch, thus a new generation starts, and the old one stops when the new
one is ready.  The old generation keeps the events of the existing
directories during that time.  After the start, the task reads the new
directories, because a file written before their watch existed has no
event.

When the watch cannot start because the inotify quota of the user is full,
the task does not try again every 5 s.  Each try fills the quota of the
user for each other program, and a try over a large tree costs seconds of
CPU.  The task tries again only when an input changes: the limit, the
directories, the patterns, or more free watches than at the last failure
(decision of the user, 2026-12-06).  The problem goes to the LLM through
the marker of :class:`shared.watch_problem.WatchProblems`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import _watch_scope
from .shared.watch_problem import WatchProblems

if TYPE_CHECKING:
    from watchfiles import Change

    #: One batch of changes of ``awatch``.
    _Changes = set[tuple[Change, str]]

#: The name of this watch in the marker of the watch problems.
WATCH_NAME = "tree"

#: The waiting state walks the tree again after this many times the
#: duration of the last walk.  WHY: in the waiting state no watch tells
#: that the tree changed, thus only a walk finds a smaller tree.  A walk of
#: a large tree takes seconds, and this ratio keeps the walks at 5 % of one
#: core at most.
_WALK_INTERVAL_FACTOR = 20

#: The time before a new try after an error that is not the quota (seconds).
#: The value of the daemon before this module.
_ERROR_RETRY_S = 5.0


@dataclass
class _Generation:
    """One ``awatch`` over a fixed list of paths."""

    tree: _watch_scope.WatchTree
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    error: BaseException | None = None


@dataclass(frozen=True)
class _Failure:
    """The inputs of the last start that the inotify quota stopped.

    The quota stops a start in two ways: the prediction (the free watches
    are fewer than the watch needs, and no ``awatch`` runs), or the error
    of a real ``awatch``.  ``tried_free`` is the number of free watches at
    the last real ``awatch`` that failed with these inputs, and None when
    only the prediction stopped the start.  Free watches are the limit,
    less the watches of the user, plus the watches of the generation that
    the new one replaces.
    """

    limit: int | None
    keys: frozenset[str]
    patterns: tuple[str, ...]
    tried_free: int | None


class TreeWatch:
    """The state of the watch of one project tree.  :meth:`run` is the task."""

    def __init__(
        self,
        project_root: Path,
        build_patterns: list[str],
        pending: asyncio.Event,
        shutdown: asyncio.Event,
        dlog: logging.LoggerAdapter,
        problems: WatchProblems,
        *,
        debounce_ms: int,
        timeout_s: float,
    ) -> None:
        self._root = project_root
        self._roots = _watch_scope.project_roots(project_root)
        # The caller refreshes this list in place after an index run.
        self._patterns = build_patterns
        self._pending = pending
        self._shutdown = shutdown
        self._dlog = dlog
        self._problems = problems
        self._debounce_ms = debounce_ms
        self._timeout_s = timeout_s
        self._queue: asyncio.Queue[_Changes] = asyncio.Queue()
        self._generation: _Generation | None = None
        self._patterns_seen: tuple[str, ...] = tuple(build_patterns)
        # The watch must look at the tree again (a new start, or a change
        # of a directory).
        self._dirty = True
        self._tree: _watch_scope.WatchTree | None = None
        self._next_walk = 0.0
        self._retry_at = 0.0
        self._failure: _Failure | None = None
        # A time without a watch after the first try: the changes of that
        # time have no event.
        self._gap = False

    # ── The task ────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Watch until shutdown.  The generations stop at the end, also at a cancel."""
        try:
            while not self._shutdown.is_set():
                self._check_generation()
                if tuple(self._patterns) != self._patterns_seen:
                    self._patterns_seen = tuple(self._patterns)
                    self._dirty = _watch_scope.PER_DIRECTORY_WATCH or self._generation is None
                if self._dirty and time.monotonic() >= self._retry_at:
                    await self._refresh()
                changes = await self._next_changes()
                if changes:
                    await self._handle(changes)
        finally:
            await self._stop_all()

    async def _next_changes(self) -> _Changes | None:
        """Return the next changes, or None after one timeout or at shutdown."""
        if not self._queue.empty():
            return self._queue.get_nowait()
        getter = asyncio.ensure_future(self._queue.get())
        stopper = asyncio.ensure_future(self._shutdown.wait())
        try:
            done, _ = await asyncio.wait(
                {getter, stopper}, timeout=self._timeout_s, return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for waiter in (getter, stopper):
                if not waiter.done():
                    waiter.cancel()
        if getter in done:
            return getter.result()
        return None

    async def _handle(self, changes: _Changes) -> None:
        """Set the pending flag for a source file, and mark a changed directory."""
        from watchfiles import Change

        patterns = tuple(self._patterns)
        keys = self._generation.tree.keys if self._generation is not None else frozenset()
        # Paths that can be a new directory.  One thread call for all of
        # them: a checkout gives hundreds of new files in one batch.
        candidates: list[str] = []
        for change, path in changes:
            if not self._pending.is_set() and _watch_scope.is_source_file(path, self._roots, patterns):
                self._pending.set()
            if not _watch_scope.PER_DIRECTORY_WATCH or self._dirty:
                continue
            key = _key_of(path, self._roots)
            if change == Change.deleted and key in keys:
                self._dirty = True
            elif change == Change.added and key not in keys and not _watch_scope.is_excluded(key, patterns):
                candidates.append(path)
        if candidates and not self._dirty:
            self._dirty = await asyncio.to_thread(_any_directory, candidates)

    # ── Generations ─────────────────────────────────────────────────────

    def _check_generation(self) -> None:
        """Handle the end of a generation that stopped on its own (an error)."""
        generation = self._generation
        if generation is None or generation.task is None or not generation.task.done():
            return
        self._generation = None
        self._gap = True
        self._dirty = True
        error = generation.error or RuntimeError("the watch stopped")
        self._dlog.info("The watch of the tree stopped: %s: %s", type(error).__name__, error)
        self._on_error(error, generation.tree, None, 0)

    async def _refresh(self) -> None:
        """Walk the tree when necessary, and start a generation when the paths changed."""
        loop = asyncio.get_running_loop()
        tree = await self._walk()
        if tree is None:
            return
        held = self._generation.tree if self._generation is not None else None
        if held is not None and held.keys == tree.keys:
            self._dirty = False
            if self._failure is not None:
                # The tree is back to the directories that the running
                # generation watches: no directory is without a watch.
                self._failure = None
                self._problems.clear(WATCH_NAME)
            return
        quota = await loop.run_in_executor(None, _watch_scope.read_inotify_quota)
        need = len(tree.paths)
        held_count = len(held.paths) if held is not None else 0
        free = quota.limit - quota.used + held_count if quota is not None else None
        if not self._may_try(tree, quota, free):
            return
        if quota is not None and free is not None and free < need:
            self._wait_for_quota(tree, quota, free, tried=False)
            return
        overlap = quota is None or quota.limit - quota.used >= need
        if held is not None and not overlap:
            # The quota holds the new watch only without the old one.  The
            # changes between the two have no event: the index run that the
            # flag starts compares each file.
            await self._stop(self._generation)
            self._generation = None
            self._gap = True
        await self._start(tree, quota, free)

    async def _walk(self) -> _watch_scope.WatchTree | None:
        """Return the paths to watch; in the waiting state, the last walk until its interval ends."""
        if not _watch_scope.PER_DIRECTORY_WATCH:
            if self._tree is None:
                self._tree = _watch_scope.WatchTree((str(self._root),), frozenset({"/"}))
            return self._tree
        if self._failure is not None and self._tree is not None and time.monotonic() < self._next_walk:
            return self._tree
        started = time.monotonic()
        try:
            tree = await asyncio.to_thread(_watch_scope.watch_tree, self._root, tuple(self._patterns))
        except OSError as exc:
            self._report_error(exc)
            return None
        duration = time.monotonic() - started
        self._next_walk = time.monotonic() + max(self._timeout_s, _WALK_INTERVAL_FACTOR * duration)
        if not tree.paths:
            self._report_error(FileNotFoundError(f"cannot read the project root {self._root}"))
            return None
        self._tree = tree
        return tree

    def _may_try(
        self, tree: _watch_scope.WatchTree, quota: _watch_scope.InotifyQuota | None, free: int | None,
    ) -> bool:
        """Return True when a start can give a different result than the last failure.

        A new limit, new directories or new patterns are new inputs.  With
        the same inputs, a start comes only when the prediction says that
        the watch fits, and, after a real ``awatch`` that failed, only with
        more free watches than at that failure.  WHY: programs of the user
        that do not show in /proc can hold watches (``InotifyQuota.used`` is
        a lower bound), thus the same number of free watches fails again.
        Each real try fills the quota of the user for a moment.  The number
        of free watches at a real failure only grows, thus the tries end.
        """
        failure = self._failure
        if failure is None:
            return True
        if failure.keys != tree.keys or failure.patterns != tuple(self._patterns):
            return True
        if quota is None:
            return False
        if failure.limit != quota.limit:
            return True
        if free is None or free < len(tree.paths):
            return False
        return failure.tried_free is None or free > failure.tried_free

    async def _start(
        self, tree: _watch_scope.WatchTree, quota: _watch_scope.InotifyQuota | None, free: int | None,
    ) -> None:
        """Start a generation over *tree*; stop the old one when the new one is ready."""
        previous = self._generation
        generation = _Generation(tree)
        generation.task = asyncio.create_task(self._run_generation(generation))
        try:
            await _wait_any(generation.ready, self._shutdown)
        except asyncio.CancelledError:
            # The daemon cancels this task at its end (``_stop_watcher``).
            # The new generation is not ``self._generation`` yet, thus the
            # end of :meth:`run` does not stop it, and its watches stay
            # until the thread of watchfiles returns.
            await self._stop(generation)
            raise
        if self._shutdown.is_set():
            await self._stop(generation)
            return
        if generation.error is not None or generation.task.done():
            await self._stop(generation)
            self._gap = self._gap or previous is None
            self._on_error(generation.error or RuntimeError("the watch stopped"), tree, quota, free)
            return
        self._generation = generation
        if previous is not None:
            await self._stop(previous)
        # One more walk at the next turn: a directory that came after the
        # walk of this start, and before its watch, has no event and no
        # watch.  The walk finds it, and a new generation watches it.
        self._dirty = _watch_scope.PER_DIRECTORY_WATCH
        self._failure = None
        self._problems.clear(WATCH_NAME)
        self._dlog.info("Watching %d director%s of %s", len(tree.paths), "y" if len(tree.paths) == 1 else "ies", self._root)
        if self._gap:
            self._gap = False
            self._pending.set()
        elif previous is not None:
            added = [path for path in tree.paths if _key_of(path, self._roots) not in previous.tree.keys]
            if added:
                found = await asyncio.to_thread(
                    _watch_scope.source_files_in, added, self._roots, tuple(self._patterns)
                )
                if found:
                    self._pending.set()

    async def _run_generation(self, generation: _Generation) -> None:
        """Feed the changes of one ``awatch`` into the queue, until its stop event."""
        from watchfiles import awatch

        try:
            async for changes in awatch(
                *generation.tree.paths,
                watch_filter=None,
                debounce=self._debounce_ms,
                recursive=not _watch_scope.PER_DIRECTORY_WATCH,
                rust_timeout=int(self._timeout_s * 1000),
                yield_on_timeout=True,
                stop_event=generation.stop,
            ):
                generation.ready.set()
                if changes:
                    self._queue.put_nowait(changes)
        except (OSError, RuntimeError) as exc:
            generation.error = exc
        finally:
            generation.ready.set()

    async def _stop(self, generation: _Generation | None) -> None:
        """Stop *generation*, and wait for its task."""
        if generation is None or generation.task is None:
            return
        generation.stop.set()
        try:
            await generation.task
        except asyncio.CancelledError:
            if not generation.task.cancelled():
                raise

    async def _stop_all(self) -> None:
        """Stop the running generation."""
        generation, self._generation = self._generation, None
        await self._stop(generation)

    # ── Problems ────────────────────────────────────────────────────────

    def _on_error(
        self,
        exc: BaseException,
        tree: _watch_scope.WatchTree,
        quota: _watch_scope.InotifyQuota | None,
        free: int | None,
    ) -> None:
        """Handle an error of a start or of a running generation."""
        self._dirty = True
        if _watch_scope.is_watch_limit_error(exc):
            self._wait_for_quota(tree, quota, free, tried=True)
            return
        if isinstance(exc, FileNotFoundError) and self._root.is_dir():
            # A directory went away between the walk and the start.  The
            # next turn walks again.
            self._dlog.debug("A watched directory went away (%s); walking again", exc)
            return
        self._report_error(exc)

    def _report_error(self, exc: BaseException) -> None:
        self._retry_at = time.monotonic() + _ERROR_RETRY_S
        self._problems.report(
            WATCH_NAME,
            f"error:{type(exc).__name__}",
            "The fw-context daemon cannot watch the source files of this project "
            f"({type(exc).__name__}: {exc}). Until the watch starts, a change of a "
            "source file does not start an index run. The daemon tries again every "
            f"{_ERROR_RETRY_S:.0f} s. After a change of the code, run `fw-context index`.",
        )

    def _wait_for_quota(
        self,
        tree: _watch_scope.WatchTree,
        quota: _watch_scope.InotifyQuota | None,
        free: int | None,
        *,
        tried: bool,
    ) -> None:
        """Enter the waiting state: keep the inputs of this failure, and report it.

        *tried* is True after a real ``awatch`` that failed, and False when
        the prediction stopped the start (see :class:`_Failure`).
        """
        self._dirty = True
        if self._generation is None:
            # No watch: the changes of this time have no event.
            self._gap = True
        limit = quota.limit if quota is not None else None
        patterns = tuple(self._patterns)
        previous = self._failure
        same_inputs = (
            previous is not None
            and (previous.limit, previous.keys, previous.patterns) == (limit, tree.keys, patterns)
        )
        if tried:
            tried_free = free
        else:
            tried_free = previous.tried_free if previous is not None and same_inputs else None
        self._failure = _Failure(limit, tree.keys, patterns, tried_free)
        need = len(tree.paths)
        if quota is not None:
            numbers = (
                f"The watch needs {need} inotify watches. The limit of the user "
                f"(fs.inotify.max_user_watches) is {quota.limit}, and the programs of the "
                f"user hold at least {quota.used}. Tell the user to set the limit to a value "
                f"higher than {quota.used + need}, for example with `sudo sysctl "
                "fs.inotify.max_user_watches=<value>` (a file in /etc/sysctl.d/ keeps the "
                "value after a restart)."
            )
        else:
            numbers = (
                f"The watch needs {need} watches, and the system has no more. Tell the user "
                "to set a higher limit of file watches."
            )
        if self._generation is not None:
            effect = (
                "Until then, the daemon watches only the directories of its last start: a "
                "change in a new directory does not start an index run."
            )
        else:
            effect = "Until then, a change of a source file does not start an index run."
        self._problems.report(
            WATCH_NAME,
            "limit",
            "The fw-context daemon cannot watch the source files of this project: the "
            f"file watch limit is too low. {numbers} The daemon starts the watch when the "
            f"limit, the free watches or the directories of the project change. {effect} "
            "After a change of the code, run `fw-context index`.",
        )


def _key_of(path: str, roots: Sequence[Path]) -> str:
    """Return the key of the watched directory *path* (:func:`_watch_scope.relative_key`)."""
    return _watch_scope.directory_key(_watch_scope.relative_key(path, roots))


def _any_directory(paths: Sequence[str]) -> bool:
    """Return True when one of *paths* is a directory."""
    return any(Path(path).is_dir() for path in paths)


async def _wait_any(*events: asyncio.Event) -> None:
    """Wait until one of *events* is set."""
    waiters = [asyncio.ensure_future(event.wait()) for event in events]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
