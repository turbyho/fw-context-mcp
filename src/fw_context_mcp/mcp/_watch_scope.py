"""Which paths of a project the daemon watches, and the inotify quota of the user.

The daemon reacts only to a C/C++ file outside the excluded directories.
This module holds that rule, and the two parts of the watch that follow
from it:

- :func:`is_source_file` filters the events.
- :func:`watch_tree` walks the project and gives each directory that can
  hold such a file.  On Linux each of these directories gets one watch.

WHY one rule for the two: a directory that the walk removes gets no watch,
thus no event.  When the walk and the filter use the same rule, the walk
removes only directories whose events the filter discards, and the daemon
reacts to the same files as with a watch of the full tree.

WHY the walk is necessary on Linux: inotify needs one watch for each
directory, and the watches of all processes of a user share one limit
(``fs.inotify.max_user_watches``).  A recursive watch of watchfiles adds a
watch for each directory of the tree, the build output included, because
its filter applies to events and not to watches.  A project with 2.16
million directories under ``build/`` never got its watch: each try used the
full quota of the user and about 20 s of CPU, and the daemon tried again
every 5 s.

WHY not on Windows and macOS: the two APIs watch a tree with one handle
(ReadDirectoryChangesW) or one stream (FSEvents), thus the cost does not
grow with the number of directories.  A watch for each directory is also
wrong on Windows: each watch keeps a handle of its directory open, and a
rename of a directory that holds a watched directory then fails with
``WinError 5`` (measured on Windows 11, watchfiles 1.3.0).

WHY the rule reads the path RELATIVE to the project root: a project in a
directory named ``build`` (``/home/u/build/proj``) has ``/build/`` in each
absolute path.  The filter of the absolute path discarded each event of
such a project.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..utils import HEADER_EXTENSIONS, TU_EXTENSIONS

log = logging.getLogger(__name__)

#: True where each directory gets a watch of its own (see the module docstring).
PER_DIRECTORY_WATCH = sys.platform.startswith("linux")

# What the watcher reacts to: a translation unit or a header, by the
# compiler rules.  The hand-written set this replaced was missing `.c++`,
# `.tcc` and every uppercase form — measured against the real manifests,
# `.tcc` alone appears 3 to 18 times per project.
#
# Extension-less headers stay out: the compiler has no rule for them, so
# they belong to the derived set of the project rather than here.
SOURCE_EXTENSIONS: frozenset[str] = TU_EXTENSIONS | HEADER_EXTENSIONS

# `.fw-context/` holds the output of the automatic build (generated
# headers).  A file that fw-context writes itself must never start an index
# run: a build that fails would then start the next build without end.  The
# manifest patterns hold `.fw-context/` too, but an index older than v0.29.0
# has no such pattern, and a daemon without a manifest has none at all.
EXCLUDE_RX = re.compile(r"(/\.git/|/\.pio/|/build/|/\.fw-context/|/__pycache__/|/node_modules/)")


def _default_filter_rules() -> tuple[frozenset[str], tuple[re.Pattern[str], ...]]:
    """Return the directory names and the name patterns of the default filter of watchfiles.

    WHY these: before this module, ``awatch`` applied its default filter to
    each event, thus an event in ``.venv/`` or ``.idea/``, or of an editor
    file such as ``.#main.c`` or ``flycheck_main.c``, started no run.  The
    daemon now gives ``watch_filter=None`` (the default filter reads the
    absolute path, see the module docstring), and applies the same rules to
    the relative path.  They come from the class of watchfiles, thus a new
    version of watchfiles changes them in one place.
    """
    from watchfiles import DefaultFilter

    return (
        frozenset(DefaultFilter.ignore_dirs),
        tuple(re.compile(pattern) for pattern in DefaultFilter.ignore_entity_patterns),
    )


_IGNORE_DIRS, _IGNORE_NAMES = _default_filter_rules()


def project_roots(project_root: Path) -> tuple[Path, ...]:
    """Return the forms of *project_root* that an event path can start with.

    The given path, and its resolved form when that is different: FSEvents
    gives ``/private/var`` for ``/var`` on macOS, and a root through a
    symlink gives the real path there.
    """
    try:
        resolved = project_root.resolve()
    except OSError:
        return (project_root,)
    return (project_root,) if resolved == project_root else (project_root, resolved)


def relative_key(path: str | os.PathLike[str], roots: Sequence[Path]) -> str:
    """Return the key of *path* for the rule: ``/`` and the path relative to the project root.

    The leading ``/`` lets ``/build/`` of :data:`EXCLUDE_RX` match a
    directory at the top of the project too.  The root itself is ``/``.

    A path outside each form of the root (a symlink to a directory outside
    the project, on a platform that reports the target path) gives its full
    path in the ``/`` form.  The rule can then match a name above the
    project root, the defect that the relative key removes for the paths in
    the project.  There is no root to make such a path relative to.
    """
    candidate = Path(path)
    for root in roots:
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            continue
        return "/" + relative.as_posix() if relative.parts else "/"
    return candidate.as_posix()


def is_excluded(key: str, patterns: Sequence[str]) -> bool:
    """Return True when the rule excludes the path with the key *key*.

    *key* comes from :func:`relative_key`.  Give a directory with a
    trailing ``/``: each path under it then contains the same match, thus a
    directory that this function excludes holds no path that it accepts.
    That is what lets :func:`watch_tree` remove the directory.

    *patterns* are the ``build_dir_patterns`` of the manifest, matched as
    parts of the text as before.
    """
    if EXCLUDE_RX.search(key):
        return True
    if patterns and any(pattern in key for pattern in patterns):
        return True
    return any(part in _IGNORE_DIRS for part in key.split("/"))


def is_source_file(path: str, roots: Sequence[Path], patterns: Sequence[str]) -> bool:
    """Return True when *path* is a C/C++ file that the rule does not exclude.

    The name patterns of the default filter of watchfiles (editor files)
    apply to the last part only, as in watchfiles.
    """
    candidate = Path(path)
    if candidate.suffix not in SOURCE_EXTENSIONS:
        return False
    if any(pattern.search(candidate.name) for pattern in _IGNORE_NAMES):
        return False
    return not is_excluded(relative_key(candidate, roots), patterns)


def directory_key(key: str) -> str:
    """Return *key* with one trailing ``/``, the form of a directory for :func:`is_excluded`."""
    return key.rstrip("/") + "/"


@dataclass(frozen=True)
class WatchTree:
    """The directories that get a watch: their paths, and their keys (:func:`relative_key`)."""

    paths: tuple[str, ...]
    keys: frozenset[str]


def watch_tree(project_root: Path, patterns: Sequence[str]) -> WatchTree:
    """Walk *project_root*, and give each directory that :func:`is_excluded` keeps.

    The walk follows a symlink to a directory, as the recursive watch of
    notify does.  The device and the inode of each directory stop a cycle,
    and a directory that two paths reach gets one watch: inotify gives one
    watch descriptor to one inode.

    A directory that cannot be read cannot get a watch either.  The walk
    leaves it out, and logs it at debug level.
    """
    root = str(project_root)
    paths: list[str] = []
    keys: set[str] = set()
    seen: set[tuple[int, int]] = set()
    stack: list[tuple[str, str]] = [(root, "/")]
    while stack:
        path, key = stack.pop()
        try:
            info = os.stat(path)
        except OSError as exc:
            log.debug("watch walk: cannot read %s: %s", path, exc)
            continue
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            with os.scandir(path) as entries:
                children = [
                    (entry.path, f"{key}{entry.name}/")
                    for entry in entries
                    if _is_directory(entry)
                ]
        except OSError as exc:
            log.debug("watch walk: cannot read %s: %s", path, exc)
            continue
        paths.append(path)
        keys.add(key)
        stack.extend(child for child in children if not is_excluded(child[1], patterns))
    return WatchTree(tuple(sorted(paths)), frozenset(keys))


def _is_directory(entry: os.DirEntry[str]) -> bool:
    """Return True when *entry* is a directory, or a symlink to one."""
    try:
        return entry.is_dir()
    except OSError:
        return False


def source_files_in(directories: Sequence[str], roots: Sequence[Path], patterns: Sequence[str]) -> bool:
    """Return True when one of *directories* holds a file that :func:`is_source_file` accepts.

    Only the files directly in each directory: each subdirectory that the
    walk keeps is in the list too.
    """
    for directory in directories:
        try:
            with os.scandir(directory) as entries:
                if any(is_source_file(entry.path, roots, patterns) for entry in entries):
                    return True
        except OSError as exc:
            log.debug("watch scan: cannot read %s: %s", directory, exc)
    return False


# ── The inotify quota of the user ────────────────────────────────────────────


@dataclass(frozen=True)
class InotifyQuota:
    """The inotify watch limit of the user, and the watches that the user holds.

    ``used`` is a lower bound: a process of the user whose ``/proc/<pid>/fd``
    cannot be read (a program that set itself not dumpable) can hold
    watches too.
    """

    limit: int
    used: int


_MAX_USER_WATCHES = Path("/proc/sys/fs/inotify/max_user_watches")


def read_inotify_quota() -> InotifyQuota | None:
    """Return the inotify quota of this user, or None where it does not apply or cannot be read.

    ``used`` counts the lines ``inotify wd:`` in ``/proc/<pid>/fdinfo/<fd>``
    of each inotify instance of each process of this user: the kernel
    writes one line for each watch.  The read costs no watch, thus the
    daemon can see if a watch fits before it adds one.

    The test is on ``sys.platform`` and not on :data:`PER_DIRECTORY_WATCH`:
    inotify is a part of Linux, and a type checker can see that the code
    below (``os.getuid``, ``/proc``) runs only there.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        limit = int(_MAX_USER_WATCHES.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    uid = os.getuid()
    used = 0
    try:
        pids = [name for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return None
    for pid in pids:
        used += _watches_of(pid, uid)
    return InotifyQuota(limit, used)


def _watches_of(pid: str, uid: int) -> int:
    """Return the inotify watches of the process *pid* when it belongs to *uid*, else 0.

    A process that stops during the read, or whose files cannot be read,
    counts 0 (see :class:`InotifyQuota`).
    """
    base = f"/proc/{pid}"
    try:
        if os.stat(base).st_uid != uid:
            return 0
        descriptors = os.listdir(f"{base}/fd")
    except OSError:
        return 0
    count = 0
    for descriptor in descriptors:
        try:
            if os.readlink(f"{base}/fd/{descriptor}") != "anon_inode:inotify":
                continue
            with open(f"{base}/fdinfo/{descriptor}", encoding="ascii", errors="replace") as info:
                count += sum(1 for line in info if line.startswith("inotify wd:"))
        except OSError:
            continue
    return count


def is_watch_limit_error(exc: BaseException) -> bool:
    """Return True when *exc* is the error of watchfiles for a full watch quota.

    WHY the text: watchfiles gives this error as an ``OSError`` with no
    errno, and its text holds the kind of the notify error
    (``OS file watch limit reached. about [...] (Error { kind:
    MaxFilesWatch, ... })``).  watchfiles has no other way to tell it.
    """
    return isinstance(exc, OSError) and "MaxFilesWatch" in str(exc)
