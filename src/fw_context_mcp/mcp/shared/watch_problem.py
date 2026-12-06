"""The marker of a watch of the daemon that does not work, and its text for the LLM.

When a watch of the daemon cannot start, a change of the project starts no
index run, and the index becomes old without a notice.  A line in the log
of the daemon does not reach anyone: the LLM and the user do not read it.
Thus the daemon writes the problem into ``watch_problem.json`` in the index
directory, and each answer of a tool and ``get_project_status`` give its
text as ``watch_warning`` while the problem lasts (decision of the user,
2026-12-06).

The marker holds the PID of the daemon.  A daemon that a kill stopped
cannot remove it, thus a reader removes a marker whose process does not
run: the next daemon writes it again when its watch fails too.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ...processes import pid_exists
from ...utils import remove_file, write_text_atomic

log = logging.getLogger(__name__)

WATCH_PROBLEM_MARKER = "watch_problem.json"


class WatchProblems:
    """The problems of the watches of this daemon, kept in the marker.

    Each watch has a name (``"tree"``, ``"head"``) and at most one problem:
    a kind and a text.  The log gets a warning when the kind of a problem
    changes, and a debug record when only the text changes.  WHY the kind
    and not the text: the text of an error can hold a path that changes at
    each try.  A comparison of the text wrote the same warning 264 times.
    """

    def __init__(self, db_dir: Path, dlog: logging.LoggerAdapter) -> None:
        self._path = db_dir / WATCH_PROBLEM_MARKER
        self._dlog = dlog
        self._items: dict[str, tuple[str, str]] = {}

    def report(self, watch: str, kind: str, text: str) -> None:
        """Keep the problem *kind* with *text* for the watch *watch*."""
        old = self._items.get(watch)
        level = logging.DEBUG if old is not None and old[0] == kind else logging.WARNING
        self._dlog.log(level, "watch of the %s: %s", watch, text)
        if old != (kind, text):
            self._items[watch] = (kind, text)
            self._write()

    def clear(self, watch: str) -> None:
        """Remove the problem of the watch *watch*: the watch works."""
        if self._items.pop(watch, None) is None:
            return
        self._dlog.info("watch of the %s works", watch)
        self._write()

    def _write(self) -> None:
        """Write the marker, or remove it when no problem is left.

        WHY an error of the file is only logged: the marker is a notice
        about the watch.  The watch must continue without it.
        """
        try:
            if self._items:
                data = {"pid": os.getpid(), "problems": [text for _, text in self._items.values()]}
                write_text_atomic(self._path, json.dumps(data, indent=2))
            else:
                remove_file(self._path)
        except OSError as exc:
            self._dlog.warning("Cannot write %s: %s", self._path, exc)


def remove_watch_problem_if_ours(db_dir: Path) -> None:
    """Remove the marker when this process wrote it, at the end of the daemon."""
    path = db_dir / WATCH_PROBLEM_MARKER
    if _read(path)[0] != os.getpid():
        return
    try:
        remove_file(path)
    except OSError as exc:
        log.warning("Cannot remove %s: %s", path, exc)


def read_watch_problem(db_dir: Path) -> str | None:
    """Return the text of the watch problems of the daemon of *db_dir*, or None.

    None when there is no marker, when it cannot be read, or when its
    daemon does not run.  A marker of a daemon that does not run goes.
    """
    path = db_dir / WATCH_PROBLEM_MARKER
    pid, problems = _read(path)
    if pid is None or not problems:
        return None
    try:
        alive = pid_exists(pid)
    except OSError:
        alive = False
    if not alive:
        try:
            remove_file(path)
        except OSError:
            log.debug("Cannot remove the marker %s of a daemon that does not run", path, exc_info=True)
        return None
    return " ".join(problems)


def _read(path: Path) -> tuple[int | None, list[str]]:
    """Return the PID and the texts of the marker *path*; ``(None, [])`` when it is not usable.

    A damaged marker reads as no marker: the daemon writes it again at its
    next change.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, []
    if not isinstance(data, dict):
        return None, []
    pid = data.get("pid")
    problems = data.get("problems")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None, []
    if not isinstance(problems, list) or not all(isinstance(text, str) for text in problems):
        return None, []
    return pid, problems
