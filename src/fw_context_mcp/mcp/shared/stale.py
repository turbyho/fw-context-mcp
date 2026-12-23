"""Stale detection and recovery — file content checks, auto-reindex, query staleness wrapping.

WHY stale detection cannot be a simple "compare index timestamp to latest file
mtime": compile_commands.json changes may require a full reindex even if no source
file changed (new defines, changed include paths, different compiler).  Conversely,
source files may change without modifying compile_commands.json.  Both triggers are
independent and must be checked separately.

WHY there are two staleness helpers (``_stale_files`` vs ``_count_modified_files``):
- ``_stale_files`` operates on a small set of result files — it checks "are THESE
  specific files stale?"  Used after every search/lookup to warn the assistant.
- ``_count_modified_files`` scans ALL files in the database — it answers "how many
  files are stale overall?"  Used by ``get_project_status`` for the dashboard count
  and by the daemon's startup check.

WHY the project-wide count can be cached: it hashes every indexed file (0.02 to
0.12 s on the largest test projects, and more on a network mount).  The daemon's
check takes the ``_modified_cache`` with a 30-second TTL.  The ``MAX(mtime)``
verification before serving cached values catches external modifications by the
daemon's background reindex (which is a separate OS process and cannot call
``_invalidate_modified_cache``).  get_project_status does not take the cache: an
edit on disk leaves it valid.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path, PurePosixPath

from ...indexer import _run_marker
from ...indexer.manifest import _hash_with_cache, load_tu_extensions
from ...path_key import is_absolute_key
from ...utils import (
    MTIME_TOLERANCE_S,
    TU_EXTENSIONS,
    abs_path,
    build_dir_patterns_with_fw_context,
    compute_source_hash,
)
from .context import get_executor
from .paging import holds_past_end_info

log = logging.getLogger(__name__)

# ── Mtime cache ──
# Cache for _count_modified_files results with a 30-second TTL.
# Invalidation is done explicitly by _invalidate_modified_cache after
# write operations (reindex_file, file watcher).  The background
# reindex is a separate OS process and cannot invalidate this cache;
# the TTL ensures staleness is bounded to at most 30 seconds.
#
# Cache entries are (timestamp, count, max_stored_mtime) — the last
# field is the MAX(mtime) from the files table at cache time.  Before
# serving a cached value we verify this hasn't changed, catching
# external DB modifications by bg-reindex / manual fw-context index.
_modified_cache: dict[str, tuple[float, int, float]] = {}
_CACHE_TTL_S: float = 30.0  # shared TTL for mtime cache and header staleness cache


def _invalidate_modified_cache(config_hash: str | None = None) -> None:
    """Invalidate the mtime cache.  If *config_hash* is None, clear all entries.

    NOTE on who calls this: reindex_file and reset_index, both in
    mcp/handlers/maintenance.py.  The file watcher does NOT and cannot — it
    reindexes in a subprocess, as the module docstring says — so the TTL is
    the only bound on an edit the daemon picked up.
    """
    if config_hash:
        _modified_cache.pop(config_hash, None)
    else:
        _modified_cache.clear()


def _path_matches_patterns(path: str, patterns: list[str]) -> bool:
    """Return True if *path* contains any of the build-directory *patterns*.

    The patterns use ``/`` (``build/``, ``.pio/build/``), as the index keys
    do.  *path* can also be a path of the disk (``os.walk``), which has
    ``\\`` on Windows, thus it gets ``/`` first.
    """
    if not patterns:
        return False
    if os.name == "nt":
        path = path.replace("\\", "/")
    return any(pat in path for pat in patterns)


# ── Structural staleness ──────────────────────────────────────────────────
# daemon._staleness_check uses `check_structural_staleness`.  The state of
# the index in each query answer (`index_state`) uses `quick_structural_reasons`,
# the part without the count of refs.


def check_structural_staleness(
    conn,
    config_hash: str,
    cfg: dict,
    root: Path,
) -> list[str]:
    """Check structural staleness — compile_commands.json, schema, row format, refs.

    Returns a list of human-readable reasons the index needs a reindex.
    The check at the start of the daemon (`daemon._staleness_check`) uses
    these reasons.  It adds the check of each file (the stored hash against
    the file on disk) and the other reasons itself.

    All imports are lazy to avoid circular dependencies at module level.
    """
    from ...config import load as load_config

    reasons = quick_structural_reasons(conn, cfg)

    # 4. Missing refs (and indirect call sites when refs are missing)?
    # Not in quick_structural_reasons: the count reads each reference row
    # of the build, and a query answer cannot pay for that.
    proj_cfg = load_config(root)
    if proj_cfg.index.index_refs:
        ref_count = conn.execute(
            "SELECT COUNT(*) FROM refs WHERE config_hash=?",
            (config_hash,),
        ).fetchone()[0]
        if ref_count == 0:
            reasons.append("refs missing")
            ics_count = conn.execute(
                "SELECT COUNT(*) FROM slot_sites WHERE config_hash=?",
                (config_hash,),
            ).fetchone()[0]
            if ics_count == 0:
                reasons.append("indirect call sites missing")

    return reasons


def quick_structural_reasons(conn, cfg) -> list[str]:
    """Return the structural reasons of the build *cfg* that cost no scan.

    *cfg* is a ``build_configs`` row.  The checks are one stat of
    compile_commands.json, the schema version and one column of the row.
    WHY a function of its own: each query answer gives the state of the
    index of its build (`index_state.annotate_index_state`), and it can pay
    for these checks only.
    """
    from ...indexer.db import (
        CURRENT_ROW_FORMAT,
        CURRENT_SCHEMA_VERSION,
        get_db_schema_version,
        row_format_is_older,
    )
    from .context import _is_stale

    reasons: list[str] = []

    # 1. compile_commands.json changed? (one stat call)
    cc_path = cfg["compile_commands_path"]
    if _is_stale(cfg, cc_path)[0]:
        reasons.append("compile_commands.json changed")

    # 2. Schema version mismatch?
    # A difference, not `<`: the version is a hash without a direction.
    schema_ver = get_db_schema_version(conn)
    if schema_ver != CURRENT_SCHEMA_VERSION:
        reasons.append(f"schema {schema_ver} != {CURRENT_SCHEMA_VERSION}")

    # 3. Does the stored text still mean what this version reads it to mean?
    # The columns can keep every name while their content changes — the text
    # of files.content and symbols.source became ifdef-filtered, and the
    # schema version above could not see it, thus an index went on answering
    # with dead code.  One column read, no recomputation.
    # stored_row_format and not cfg["row_format"]: a caller builds *cfg*
    # with SELECT *, thus the key is there for any database that open_db()
    # migrated.  An absent key reads as "no format", which asks for the
    # reindex — the safe direction.
    #
    # Only an OLDER format belongs here, and the test is therefore an
    # ordinal one and not a plain inequality.  A NEWER format means that the
    # index is right and this process is the old reader, thus a reindex
    # writes the same new format again and the reason comes back.  This
    # function feeds the daemon (`daemon.py:_staleness_check`), which acts on
    # what it returns, and a plain `!=` put that daemon into a loop over an
    # index nothing was wrong with.  `get_project_status` reports that
    # direction as a warning instead, because the repair is a restart of the
    # LLM client and not a command against the index.
    stored_format = stored_row_format(cfg)
    if row_format_is_older(stored_format):
        reasons.append(
            f"row format {stored_format or '(none)'} != {CURRENT_ROW_FORMAT}"
        )

    # 4. Rows that no post-processing of the build saw (`_run_marker`, the
    # state rows unseen): a run that stopped, a macros step that failed, or
    # rows that reindex_file stored.  Their macro values are not in the
    # index, and an index run writes them.  WHY here: the status tools and
    # each query answer said "current", and the daemon did not start the
    # run.  The state "no answer" is not here (see `macro_no_answer_fact`).
    # One stat of a file.  An in-memory database (a test) has no marker.
    db_dir = _database_directory(conn)
    if db_dir is not None and _run_marker.rows_unseen(db_dir, cfg["config_hash"]):
        reasons.append(POST_PROCESSING_REASON)
    return reasons


#: The reason of the marker of the run in the state rows unseen.
POST_PROCESSING_REASON = "the post-processing of an index run is not complete (macro values)"


def _database_directory(conn) -> Path | None:
    """Return the directory of the database of *conn*, or None for an in-memory database."""
    db_file = conn.execute("PRAGMA database_list").fetchone()[2]
    return Path(db_file).parent if db_file else None


#: The action of the marker of the run in the state no answer.
MACRO_NO_ANSWER_ACTION = "repair the cause, then run `fw-context index`"


def macro_no_answer_fact(state: _run_marker.MarkerState | None) -> str:
    """Return the fact of the marker of the run *state* (``_run_marker.read_state``) in the state no answer, or "".

    The preprocessor of the last macros step gave no answer for some units
    (a missing header, no clang): their macro rows say ``no_answer``.  An
    index run alone repairs nothing, thus the fact names the units and the
    errors, and the action (:data:`MACRO_NO_ANSWER_ACTION`) is to repair the
    cause first.  WHY not in `quick_structural_reasons`: the start check of
    the daemon reads that function, and a run at each start of the daemon
    repaired nothing.
    """
    units = [] if state is None else list(state.no_answer)
    if not units:
        return ""
    shown = "; ".join(f"{unit}: {reason}" for unit, reason in units[:3])
    more = f"; and {len(units) - 3} more" if len(units) > 3 else ""
    return f"the preprocessor gave no macro values for {len(units)} unit(s) ({shown}{more})"


def checkout_reason(cfg, live_head: str, root: Path) -> str:
    """Return the reason "checkout changed" of the build *cfg*, or "".

    *cfg* is a ``build_configs`` row, and *live_head* is the text of the
    file HEAD of the tree now (`git_context.read_head`).  The daemon and
    the query answers give the same words for the same fact.
    """
    from ...indexer.git_context import head_moved, stored_head

    description = str(cfg["description"] or "") if "description" in cfg.keys() else ""
    indexed, live = head_moved(stored_head(cfg), description, live_head, root)
    return f"checkout changed from {indexed} to {live}" if indexed else ""


def _stale_files(conn, config_hash: str, file_paths: list[str], root: Path) -> list[str]:
    """Return the subset of *file_paths* whose content no longer matches the index."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from ...indexer.manifest import load_build_dir_patterns
    from ...indexer.ops import _normalize_file_path

    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    # This runs on every query routed through _with_stale_recovery, and the
    # patterns are all it needs — see load_build_dir_patterns for why parsing
    # the whole manifest here was the most expensive thing on that path.
    build_patterns = load_build_dir_patterns(db_path.parent, config_hash)

    # Build work items: batch-fetch stored mtimes in one query (was N+1).
    normalized: list[tuple[str, str]] = []  # (abs_path, db_key)
    seen: set[str] = set()
    for path in dict.fromkeys(file_paths):
        if path in seen:
            continue
        seen.add(path)
        if _path_matches_patterns(path, build_patterns):
            continue
        db_key = _normalize_file_path(path, root)
        normalized.append((path, db_key))

    if not normalized:
        return []

    # Batch lookup: one SELECT for all keys
    keys = [db_key for _, db_key in normalized]
    placeholders = ",".join("?" * len(keys))
    rows = conn.execute(
        f"SELECT path, mtime, source_hash FROM files WHERE config_hash = ? AND path IN ({placeholders})",  # noqa: S608 — placeholders only
        (config_hash, *keys),
    ).fetchall()
    stored_map: dict[str, tuple[float, str]] = {
        r["path"]: (r["mtime"], r["source_hash"] or "") for r in rows
    }

    # Build work items with the stored mtime and hash
    work_items: list[tuple[str, float, str]] = []  # (abs_path, mtime, hash)
    for file_path, db_key in normalized:
        stored = stored_map.get(db_key)
        if stored is not None:
            work_items.append((file_path, stored[0], stored[1]))

    if not work_items:
        return []

    # This path checks the files that a result names, and a result names at
    # most `limit` of them — 50 by default, 200 at the ceiling.  Hashing all
    # of them costs 0.67 ms at 50 files, thus the timestamp is not consulted
    # at all: it is wrong after a git checkout, and it misses a write that
    # kept the old stamp.  The project-wide counter hashes every file too.
    stale: list[str] = []
    with ThreadPoolExecutor(max_workers=min(8, len(work_items))) as ex:
        futures = {
            ex.submit(_file_differs, path, mtime, digest): path
            for path, mtime, digest in work_items
        }
        for f in as_completed(futures):
            try:
                if f.result():
                    stale.append(futures[f])
            except OSError:
                pass
    return stale


def _file_differs(path: str, stored_mtime: float, stored_hash: str = "") -> bool:
    """Tell whether *path* no longer matches what the index holds.

    The content decides whenever a hash exists.  It is the only signal that
    survives git: ``checkout``, ``pull`` and ``stash pop`` rewrite the mtime
    of every file they touch without regard to content, and a write that
    lands in the same second as the index run leaves the stamp alone
    altogether.

    Without a stored hash the timestamp is all there is, and only one
    direction is readable from it: newer than the index means changed.  A
    stamp that moved backwards cannot be told from one the index never saw,
    and a write that kept the old stamp leaves nothing to see.  Each writer
    of a row stores a hash, thus a row without one comes from an older index
    or from a run that stopped (see ``_count_modified_files``).

    A missing file is a change: it was deleted since indexing.  A row with
    neither a hash nor a time says nothing, as in ``_count_modified_files``:
    the two helpers must give one answer for one file.

    This used to be three functions in a row.  ``_check_file_stale`` gated
    on the timestamp and read the content only for a file the stamp called
    suspect, and ``_in_racy_window`` widened that gate.  Once the batch path
    stopped using them, the gate had one caller left — this one — which
    never passed it a hash, so the branch the gate protected was
    unreachable and the widening changed no answer at all.
    """
    differs = _content_differs(path, stored_hash)
    if differs is not None:
        return differs
    try:
        if not stored_hash and not stored_mtime:
            return not os.path.exists(path)
        return os.path.getmtime(path) > stored_mtime + MTIME_TOLERANCE_S
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _content_differs(path: str, stored_hash: str, hash_cache: dict[str, str] | None = None) -> bool | None:
    """Compare the file at *path* against *stored_hash*.

    Returns True when the bytes differ, False when they match, and None when
    the question cannot be answered — no stored hash, or the file cannot be
    read.  The caller then falls back to the timestamp.

    *hash_cache* is the ``{resolved path: sha256}`` memo of the header check
    (``_check_header_staleness``): the builds of one project share most
    files, and one cache hashes each of them once.

    This is the only signal that survives git.  ``checkout``, ``pull`` and
    ``stash pop`` rewrite the mtime of every file they touch, without regard
    to content, thus a checkout back to the original branch restores the same
    bytes with a fresh time.
    """
    if not stored_hash:
        return None
    current = _hash_with_cache(Path(path), hash_cache)
    if not current:
        return None  # unreadable — compute_source_hash swallows the OSError
    return current != stored_hash


def _count_modified_files(
    conn,
    config_hash: str,
    root: Path,
    *,
    use_cache: bool = False,
    hash_cache: dict[str, str] | None = None,
) -> int:
    """Count the indexed files whose content no longer matches the index.

    The hash decides, for each file: the stored ``source_hash`` against the
    file on disk.  For a row with a hash, no file time takes part.  In
    earlier versions, the time was a filter: fw-context did not hash a file
    whose time was the stored time.  The index run and its content pass do not always
    write the time of the text that the row describes (a file saved during
    the parse), and such a row read as unchanged.  To hash every file costs
    0.02 to 0.12 s on the largest test projects (measured: 1914 files,
    26.6 MB, and 1453 files, 38.6 MB).

    A row without a hash has only its time, and only one direction is
    readable from it: newer than the stored time is a change.  Each writer
    stores a hash, and the index run gives one to an old header row
    when the manifest proves it (``_backfill_header_source_hashes``).  A run
    removes the hash of a header without an owner until it has its text
    (``db.mark_texts_without_owner``), and a run that stopped leaves it so.  A row
    with neither a hash nor a time says nothing about a file that exists.  A
    file that is gone is a change, for every row: ``_file_differs`` gives the
    same answers.

    *hash_cache* is shared with the header check and the other builds of
    the project (``_build_health`` in ``mcp/handlers/maintenance.py``):
    measured on a project of 7 builds, 5821 rows were 1483 files, and each
    build hashed them again.

    Deduplicates by resolved absolute path, keeping the row with a hash,
    then the one with the newest stored mtime.  This prevents false positives from duplicate ``files`` rows
    (e.g. one with an absolute path whose mtime was updated and one with
    a relative path whose mtime is stale).

    When *use_cache* is True and a cached value is less than
    ``_CACHE_TTL_S`` seconds old AND the DB hasn't been modified
    externally (verified via ``MAX(mtime)`` from the files table),
    the cached value is returned.
    Call ``_invalidate_modified_cache(config_hash)`` after any write
    operation that changes file mtimes.  The cache holds a count for
    ``_CACHE_TTL_S`` seconds: a file saved in that time shows at the next
    count after it.
    """
    if use_cache:
        cached = _modified_cache.get(config_hash)
        if cached is not None:
            ts, count, max_stored = cached
            if time.monotonic() - ts < _CACHE_TTL_S:
                # Verify DB hasn't been modified externally (bg reindex,
                # manual fw-context index from another process, etc.)
                try:
                    row = conn.execute(
                        "SELECT MAX(mtime) FROM files WHERE config_hash=? AND mtime > 0",
                        (config_hash,),
                    ).fetchone()
                    current_max = row[0] if row else 0.0
                    if current_max == max_stored:
                        return count
                except sqlite3.Error:
                    pass  # query failed — fall through to recompute
            # Cache stale — remove and recompute
            _modified_cache.pop(config_hash, None)

    # Deduplicate by resolved absolute path: the row with a hash, then the newest stored mtime.
    # Duplicate rows arise when the same file was indexed under different
    # path formats (absolute vs relative) — e.g. after a reindex with a
    # different working directory or compile_commands.json format.
    best_mtime: dict[str, tuple[float, str]] = {}
    rows = conn.execute(
        "SELECT path, mtime, source_hash FROM files WHERE config_hash=?", (config_hash,)
    ).fetchall()
    for r in rows:
        path = r["path"]
        stored = r["mtime"] or 0.0
        p = Path(path)
        if not p.is_absolute():
            p = (root / path).resolve()
        key = str(p)
        candidate = (stored, r["source_hash"] or "")
        current = best_mtime.get(key)
        if current is None or (bool(candidate[1]), candidate[0]) > (bool(current[1]), current[0]):
            best_mtime[key] = candidate

    # Load build_dir_patterns from manifest to skip build-generated files
    from ...indexer.manifest import load_build_dir_patterns

    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    build_patterns = load_build_dir_patterns(db_path.parent, config_hash)

    # NOTE: TOCTOU — file may change between DB read and stat() below.
    # Not a security issue: worst case is missed detection until next query.
    modified = 0
    for key, (stored_mtime, stored_hash) in best_mtime.items():
        if build_patterns and _path_matches_patterns(key, build_patterns):
            continue  # build-generated file — skip
        try:
            if not os.path.exists(key):
                modified += 1
                continue
            differs = _content_differs(key, stored_hash, hash_cache)
            if differs is None:
                # No stored hash (or no readable file): the time is all
                # there is, and only one direction is readable from it.
                if (
                    not stored_hash
                    and stored_mtime
                    and os.path.getmtime(key) > stored_mtime + MTIME_TOLERANCE_S
                ):
                    modified += 1
            elif differs:
                modified += 1
        except FileNotFoundError:
            modified += 1
        except OSError:
            pass

    if use_cache:
        max_stored = max((mtime for mtime, _ in best_mtime.values()), default=0.0)
        _modified_cache[config_hash] = (time.monotonic(), modified, max_stored)
    return modified


# ── New source files ──
# A file that the build system never saw has no translation unit, thus a
# reindex cannot pick it up: it is absent from compile_commands.json, and
# only a build puts it there.  Detection therefore needs the file tree, not
# the mtimes of the rows the index already holds.

# Which suffixes count as a candidate is a question about THIS project, not
# about the compiler: a build that compiles `.S` should have `.S` looked
# for, and one that never does should not.  The answer comes from the
# manifest, which derives it from compile_commands.json; utils.TU_EXTENSIONS
# is the fallback for a project that has no manifest yet.
#
# A new header is deliberately out of scope either way: one that nothing
# includes stays out of the index even after a build, thus reporting it
# would give a warning with no cure, and one that some unit includes
# reaches the index on its own.

# Cap on the number of reported paths.  The count is what matters to the
# caller; a full list of a hundred paths would only crowd the message.
_UNINDEXED_REPORT_LIMIT = 20


def db_dir_of(conn) -> Path:
    """Return the directory that holds the database this connection opened.

    The manifest lives beside it, and the staleness helpers reach it the
    same way everywhere — through PRAGMA database_list rather than a path
    threaded down from the caller.
    """
    return Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent


def _project_scan_roots(scan_roots: set[str], build_patterns: list[str]) -> set[str]:
    """Drop the build-output directories from the scan roots.

    ``_indexed_paths`` collects the roots from the index, because the layouts
    differ: the Mbed project keeps code in ``lib``, ``src`` and ``targets_custom``,
    the second Mbed project adds ``mbed_target_stm`` and ``components``.  A fixed
    list of ``src``/``lib``/``include`` would miss those.

    A build directory can hold a project file — a generated config header —
    and thus reach the set.  Walking it would cost a lot and find only build
    output, so it goes out here.

    ``"."`` means that the project holds source files in its root directory,
    and it never matches a build pattern.

    The trailing separator is necessary.  ``load_build_dir_patterns`` gives
    directory patterns with one — ``"BUILD/"``, ``".pio/build/"`` — and
    ``_path_matches_patterns`` does a substring test, thus a bare ``"BUILD"``
    matched nothing and the walk descended into the build output.
    """
    return {
        root
        for root in scan_roots
        if root == "." or not _path_matches_patterns(f"{root}/", build_patterns)
    }


# How long git may take to list the files of the project.  It is a local
# read of the index file; a project big enough to need longer than this has
# something else wrong, and the walk below is the answer either way.
_GIT_LS_TIMEOUT_S: float = 30.0


def _git_tu_candidates(root: Path, tu_exts: frozenset[str]) -> list[str] | None:
    """Return the source files of the project, or None when git cannot say.

    ``git ls-files -co --exclude-standard`` gives the tracked files plus the
    untracked ones that .gitignore does not cover — which is the code of the
    user and nothing else.  A gitignored vendor tree drops out on its own:
    measured, that is ``ncs/`` on the Zephyr project, where the directory walk
    found 109,687 candidates in 4.0 s and this finds 12 in 1 ms, and
    ``.pio/`` on the ESP32 project.

    It also answers what the walk could not.  ``scan_roots`` comes from
    files the index already holds, so a whole new top-level directory named
    no root, and the walk from "." does not descend — a new module arriving
    as ``tests/`` or ``components/`` was reported by nothing at all.  An
    untracked file in a new directory is in this listing.

    Returns None when git cannot answer: no repository, no git binary, a
    non-zero exit, a timeout.  The caller then walks, which is what a
    project without a repository needs.

    A vendored SDK that IS committed stays in the listing — mbed-os/ on
    the Mbed project is 6,215 source files in git — so the caller still applies
    the vendor roots it takes from the index.
    """
    import subprocess

    # WHY -z and bytes: without -z git quotes a name with a byte above 127
    # ("src/\\305\\276lu\\305\\245.c"), and the test of the extension then
    # read `.c"`.  With -z git gives each name as it is, after a NUL.  git
    # stores a name as the bytes of the file system, thus ``os.fsdecode``
    # gives the name that the other code of this process uses: UTF-8 with
    # surrogateescape on POSIX, UTF-8 on Windows (Git for Windows writes
    # UTF-8).  ``text=True`` decoded it in the locale, the ANSI code page
    # on Windows.
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "-co", "--exclude-standard"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_LS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    names = (os.fsdecode(raw) for raw in result.stdout.split(b"\0") if raw)
    return [rel for rel in names if Path(rel).suffix in tu_exts]


def _vendor_roots(conn, config_hash: str) -> set[str]:
    """Return the top-level directories that hold vendor code only.

    Taken from ``files.is_project``: a root that carries non-project rows
    and no project row is the SDK.  The manifest's own vendor patterns are
    not enough — measured, the Zephyr project has none at all — and this
    question has an answer in the index for every project that indexed the
    vendor tree.

    Only relative paths count.  An absolute one names a file outside the
    project, which has no top-level directory inside it.
    """
    project: set[str] = set()
    vendor: set[str] = set()
    for row in conn.execute(
        "SELECT path, is_project FROM files WHERE config_hash=?", (config_hash,)
    ):
        stored = row["path"]
        if is_absolute_key(stored):
            continue
        parts = PurePosixPath(stored).parts
        first = parts[0] if len(parts) > 1 else "."
        (project if row["is_project"] else vendor).add(first)
    return vendor - project


def find_unindexed_sources(
    conn,
    config_hash: str,
    root: Path,
    cc_path: Path,
    *,
    limit: int | None = _UNINDEXED_REPORT_LIMIT,
    apply_exclusions: bool = True,
) -> list[str]:
    """Return source files that ``compile_commands.json`` does not cover.

    A file qualifies when BOTH conditions hold:

    1. The index holds no row for it.
    2. Its mtime is newer than ``compile_commands.json``.

    Both are necessary.  Condition 1 alone is useless: a project keeps many
    source files out of the build on purpose — library headers that nothing
    includes, tests outside the build, ``secrets.example.h``.  On
    the second Mbed project that is 726 files, and every one of them is correct.

    Condition 2 must compare against ``compile_commands.json``, never against
    the index timestamp.  A reindex moves the index timestamp even when it
    ignores the new file, thus the file would look old on the next run and
    stay invisible forever.  Only a build writes compile_commands.json.

    The same property stops a loop: after a successful build the file is
    older than the regenerated compile_commands.json, thus a file that the
    build system never accepts is reported once, not forever.

    Each build of the project counts, each ``(variant, image)``: a file that
    one of them indexes is covered, and the reference time is the OLDEST of
    their compile_commands.json — a build whose database is older than the
    file never saw it.  The newest would miss a file after a run that
    ``--variant`` narrowed: that run writes only the database of its variant.
    A build of each variant makes every database newer than the file, thus
    the loop still stops.  A file that only the bootloader compiles
    is not in the index of the application, and an edit to it made it a
    "source missing from compile_commands.json" — a build of each variant
    for a file that every build already had.  A file that no build indexes
    is new, and the build of each variant gives it to the builds that
    compile it.

    Args:
        conn: Open connection to the index database.
        config_hash: Active build configuration.
        root: Project root.
        cc_path: Path of the compile_commands.json of this build.
        limit: Maximum number of paths to return, or None for all of them.
            The cap serves the caller that REPORTS the count — a list of a
            hundred paths only crowds the message.  The caller that RECORDS
            the set must pass None: record_excluded replaces the marker
            wholesale, thus a truncated list silently drops every entry past
            the cap and those files are reported again on every edit.
        apply_exclusions: When True (default), leave out the files that a
            build already ran for and still did not cover — see
            ``indexer.autobuild.load_excluded``.  The caller that writes
            that marker passes False, or it would filter out the very files
            it is about to record.

    Returns:
        list[str]: Paths relative to *root*, sorted, at most *limit* long.
        Empty when compile_commands.json is absent — without a reference
        point every file would look new, and a warning on every query is
        worse than none.
    """
    from ...indexer.autobuild import load_excluded
    from ...indexer.manifest import load_build_dir_patterns
    from ...indexer.ops import _normalize_file_path

    try:
        cc_mtime = os.path.getmtime(cc_path)
    except OSError:
        return []

    known, scan_roots = _indexed_paths(conn, config_hash)
    for other_hash, other_cc in _other_builds(conn, config_hash):
        other_known, other_roots = _indexed_paths(conn, other_hash)
        known |= other_known
        scan_roots |= other_roots
        try:
            cc_mtime = min(cc_mtime, os.path.getmtime(other_cc))
        except OSError:
            continue  # a build without its database is the missing-build check
    tu_exts = load_tu_extensions(db_dir_of(conn), config_hash) or TU_EXTENSIONS
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    # The directory fw-context writes into is not a place to look for the
    # source files of the user: it holds the generated compile_commands.json
    # and the output of the automatic build.  The shared helper adds it,
    # because the same gap bites _is_generated_header — see its docstring
    # for the measurement.
    build_patterns = build_dir_patterns_with_fw_context(
        load_build_dir_patterns(db_path.parent, config_hash)
    )
    # Read once, before the walk.  The caller that WRITES the marker passes
    # apply_exclusions=False, or it would filter out the very files it is
    # about to record.
    excluded = load_excluded(db_path.parent) if apply_exclusions else {}

    found: list[str] = []
    for candidate in _tu_candidates(
        conn, config_hash, root, scan_roots, build_patterns, tu_exts
    ):
        # _normalize_file_path decides the one spelling that every
        # path-keyed lookup uses, thus the comparison must go through it.
        # It runs on the candidates only — resolving every indexed path
        # instead cost one syscall per row and made the scan 7x slower.
        key = _normalize_file_path(candidate, root)
        if key in known:
            continue
        try:
            if os.path.getmtime(candidate) <= cc_mtime:
                continue
        except OSError:
            continue  # vanished between the listing and the stat
        # A build already ran for this file and the build system still
        # did not take it.  Reporting it again only tells the caller to
        # run a command that changes nothing, and it would hold
        # get_project_status on "reindex_needed" for ever.  The hash is
        # what expires the record: an edit means the user may have just
        # added the file to the build, thus it earns one more report.
        recorded = excluded.get(key)
        if recorded and recorded == compute_source_hash(Path(candidate)):
            continue
        found.append(key)

    return sorted(found) if limit is None else sorted(found)[:limit]


def _tu_candidates(
    conn,
    config_hash: str,
    root: Path,
    scan_roots: set[str],
    build_patterns: list[str],
    tu_exts: frozenset[str],
):
    """Yield the absolute path of every source file that could need a build.

    Git first, the directory walk as the fallback.  See _git_tu_candidates
    for why git is the better question and _walk_tu_candidates for what the
    walk cannot reach.
    """
    listed = _git_tu_candidates(root, tu_exts)
    if listed is not None:
        vendor = _vendor_roots(conn, config_hash)
        for rel in listed:
            top = rel.split("/")[0] if "/" in rel else "."
            if top in vendor:
                continue  # a vendored SDK that is committed to the repository
            if _path_matches_patterns(rel, build_patterns):
                continue
            yield str((root / rel).resolve())
        return

    # No repository, or git could not answer.  The walk sees only the roots
    # the index already knows, thus a new top-level directory stays
    # invisible here — that is the cost of having no git to ask.
    for scan_root in sorted(_project_scan_roots(scan_roots, build_patterns)):
        start = root if scan_root == "." else root / scan_root
        yield from _walk_tu_candidates(start, scan_root == ".", build_patterns, tu_exts)


def _other_builds(conn, config_hash: str) -> list[tuple[str, Path]]:
    """Return ``(config_hash, compile_commands.json)`` of the other current builds of the project.

    The project is the one of *config_hash*; the builds are the newest
    completed build of each other ``(variant, image)``, see
    :func:`latest_builds`.
    """
    row = conn.execute(
        "SELECT project_id FROM build_configs WHERE config_hash = ?", (config_hash,),
    ).fetchone()
    if row is None:
        return []
    return [
        (build["config_hash"], Path(build["compile_commands_path"]))
        for build in latest_builds(conn, row["project_id"])
        if build["config_hash"] != config_hash and build["compile_commands_path"]
    ]


def _indexed_paths(conn, config_hash: str) -> tuple[set[str], set[str]]:
    """Return what the index knows, as ``(paths, scan_roots)``.

    *paths* holds the ``files.path`` column verbatim.  The indexer writes it
    through ``_normalize_file_path``, thus a caller that normalises its own
    candidate the same way can compare the two directly, with no syscall per
    row.

    *scan_roots* holds the first path component of every project file, which
    seeds the directory walk.  A vendor file adds nothing: a new file lands
    beside the code of the team, not inside the SDK.
    """
    paths: set[str] = set()
    scan_roots: set[str] = set()
    for row in conn.execute(
        "SELECT path, is_project FROM files WHERE config_hash=?", (config_hash,)
    ):
        stored = row["path"]
        paths.add(stored)
        if row["is_project"] and not is_absolute_key(stored):
            parts = PurePosixPath(stored).parts
            scan_roots.add(parts[0] if len(parts) > 1 else ".")
    return paths, scan_roots


def _walk_tu_candidates(
    start: Path, root_only: bool, build_patterns: list[str], tu_exts: frozenset[str]
):
    """Yield the absolute path of every translation-unit candidate under *start*.

    With *root_only* the walk covers the directory itself and no child: the
    named scan roots already cover the subtrees, and a recursive walk from
    the project root would cross the vendor tree.
    """
    if not start.is_dir():
        return

    if root_only:
        for entry in start.iterdir():
            if entry.is_file() and entry.suffix in tu_exts:
                yield str(entry.resolve())
        return

    for dirpath, dirnames, filenames in os.walk(start):
        if build_patterns and _path_matches_patterns(dirpath, build_patterns):
            dirnames[:] = []  # build output — do not descend
            continue
        for filename in filenames:
            if Path(filename).suffix in tu_exts:
                yield str(Path(dirpath, filename).resolve())




# ── Header dependency staleness ──
# Cache for _check_header_staleness results.  Keyed as "headers:{config_hash}".
# Uses the same TTL as _modified_cache (30 seconds).
_header_staleness_cache: dict[str, tuple[float, int]] = {}


def _check_header_staleness(
    conn,
    config_hash: str,
    root: Path,
    *,
    use_cache: bool = True,
    hash_cache: dict[str, str] | None = None,
) -> tuple[int, list[str]]:
    """Count TUs whose header dependencies have changed since indexing.

    *hash_cache* holds the hashes of the files that a caller already read:
    the builds of one project share most headers (the SDK of all images of
    a board), and one cache for all of them hashes each header once.

    Loads ``manifest.json`` from the index directory, compares stored
    header hashes against current on-disk content for project headers.

    Returns ``(count, affected_files)`` where *affected_files* is the list
    of source file paths with stale headers, each path once, and *count* is
    its length.  A file that compile_commands.json lists more than once has
    one manifest entry for each listing, and the user asks about files: a
    file with three stale listings counted three, and stood three times in
    the list.

    It checks each entry: an index with one unit to parse again is not
    current, wherever that unit is in the manifest.  It read only the first
    200 entries, and a stale unit past them read as current.  Measured on an
    Mbed project (870 entries, 1035 headers): 0.77 s for all entries, 0.37 s
    for the first 200.  When *use_cache* is True (default), results are
    cached for 30 seconds.
    Callers that need fresh results (e.g. ``get_project_status``) should
    pass ``use_cache=False``.
    """
    if use_cache:
        cache_key = f"headers:{config_hash}"
        cached = _header_staleness_cache.get(cache_key)
        if cached is not None:
            ts, count = cached
            if time.monotonic() - ts < _CACHE_TTL_S:
                return count, []

    from ...indexer.manifest import check_tu_staleness, resolve_headers, tus_with_found_header
    from ...indexer.manifest import load as load_manifest

    # Find the DB dir from the conn's path
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    # Load the manifest OF THIS BUILD.  Without the config_hash, load() falls
    # back to the most recently written manifest.*.json — on a project with
    # build variants that is whichever variant was indexed last, so the count
    # returned for variant A could describe variant B's translation units and
    # header hashes, and get cached under A's key.  A missing manifest for
    # this build means there is no header-hash data for it, which is exactly
    # "no header staleness known" rather than someone else's answer.
    manifest = load_manifest(db_path.parent, config_hash)
    if not manifest:
        return 0, []

    project_root = Path(manifest.get("project_root", str(root)))
    # No vendor set is needed here: every header is re-hashed, as the indexer
    # re-hashes it (check_tu_staleness).  This layer used to derive its own
    # set, which differed from the indexer's — it has no compiler flags — and
    # the different answer made this check re-hash headers the indexer had
    # not.  maintenance.py turned that into "stale": true and asked for a
    # reindex that could not clear it.

    # A dict keeps the order of the entries and holds each file once.
    affected_files: dict[str, None] = {}

    # Resolved per entry: each entry names its own headers, and *hash_cache*
    # hashes a header that several entries share once.
    header_table = manifest.get("headers")
    # A header that the last parse did not find: no list names it.
    found = tus_with_found_header(manifest)
    for entry in manifest.get("entries", []):
        stale, _ = check_tu_staleness(
            entry, project_root,
            hash_cache=hash_cache,
            headers=resolve_headers(entry, header_table),
        )
        if stale or entry["file"] in found:
            affected_files[entry["file"]] = None

    affected = list(affected_files)
    stale_count = len(affected)
    if use_cache:
        _header_staleness_cache[cache_key] = (time.monotonic(), stale_count)
    return stale_count, affected


def after_the_run(action: str) -> str:
    """Return the advice to wait for the index run, and then to do *action*.

    The text starts after the article ("an"), thus a caller puts it in the
    middle of a sentence or at its start.  WHY a reason gives this text when
    an index run is in progress or scheduled: the command of the reason is
    often the command that runs, and a caller that follows it asks for the
    same work a second time.  The run can also leave the reason standing,
    for example a run that does not build, thus the action stays in the
    text.

    The text holds no dash and no colon, because a reason can put it after
    either.
    """
    return f"index run is in progress or scheduled; wait for it, and when this reason stays after the run, {action}"


def with_action(fact: str, action: str, bg_running: bool) -> str:
    """Return the sentence *fact* and then *action*, or the advice to wait for the run.

    *action* is an instruction without a subject, in lower case, as
    ``autobuild.build_advice`` gives it.  See :func:`after_the_run` for the
    reason to wait.
    """
    if bg_running:
        return f"{fact}. An {after_the_run(action)}."
    return f"{fact}. {action[0].upper()}{action[1:]}."


def outdated_index_fact(conn) -> str | None:
    """Return the fact of an index that an older version wrote, or None.

    Such an index lacks the columns of this version (`missing_columns`),
    and a read of a build row fails.  Each entry path of the server asks
    this before it reads a row: a query, the state of a query, the status
    tools, the list of the projects and the check at the start of the
    daemon.  When the daemon starts, that check starts the index run whose
    `open_db` adds the columns.  WHY a reason and not columns that read as
    empty: the old rows are not the index of this version, and only a run
    makes them that.
    """
    from ...indexer.db import missing_columns

    missing = missing_columns(conn)
    if not missing:
        return None
    shown = ", ".join(missing[:5]) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
    return f"schema_mismatch: an older version wrote this index; it lacks the columns {shown} of this version"


def outdated_index_reason(conn, bg_running: bool) -> str | None:
    """Return :func:`outdated_index_fact` with its action, or None.

    *bg_running* is the state of an index run of the project, as the
    caller read it: during a run the reason tells the caller to wait
    (`with_action`), because a second run would take over the run that
    adds the columns.
    """
    fact = outdated_index_fact(conn)
    return with_action(fact, "run `fw-context index`", bg_running) if fact else None


def latest_builds(conn, project_id: str) -> list:
    """Return the newest completed build of each ``(variant, image)`` of *project_id*.

    One row for each pair, the build that a query of that pair reads.  An
    older build of a pair is left behind by an interrupted run, and a build
    that is still indexing answers no query, thus neither is here.
    """
    from ...indexer.db import get_builds_for_scope

    seen: set[tuple[str, str]] = set()
    rows = []
    for row in get_builds_for_scope(conn, project_id):
        pair = (row["variant"] or "", row["image"] or "")
        if pair not in seen:
            seen.add(pair)
            rows.append(row)
    return rows


def build_label(row) -> str:
    """Return ``variant/image`` of a build row, as the CLI writes it."""
    return "/".join(part for part in (row["variant"] or "", row["image"] or "") if part)


def stored_row_format(row) -> str:
    """Return the row format that a ``build_configs`` row records.

    An absent column or an empty value gives ``""``.  ``row_format_is_older``
    reads that as an old format, which asks for the reindex — the safe
    direction: a reindex costs one run, and text of an unknown meaning costs
    every answer that quotes it.
    """
    return str((row["row_format"] if "row_format" in row.keys() else "") or "")


def _with_stale_recovery(
    root: Path,
    db_path: Path,
    query_fn,
    *,
    config_hash: str,
    stale_msg: str = "",
) -> list[dict]:
    """Execute *query_fn(conn, config_hash)* on the executor with stale-recovery.

    When the index or result files are stale, kicks off a background
    ``fw-context index`` and returns a warning.  The original (possibly
    stale) results are always returned — the background reindex handles
    the actual fix asynchronously.

    The ENTIRE body (``query_fn`` + ``_stale_files``) runs inside
    ``executor.execute_sync``: the connection is needed for the whole
    search query, not just the staleness check.  A shorter variant that
    released the connection between the two would break every search
    tool — do NOT "optimise" this by splitting the connection usage.

    *config_hash* is the build that the caller resolved from its selector
    (``resolve_build``), fresh for each request: a reindex with a changed
    build config can never leave queries filtering by a stale hash.  WHY it
    is required: without it this function read the newest build of the
    project, and on a project of several builds that is the build that the
    last index run did, not the build that the caller named.
    """
    from ..background import _ensure_daemon_running  # lazy — avoids circular import

    executor = get_executor(db_path)

    def _query(db_conn, cfg_hash):
        # Runs under the executor lock on the single shared connection;
        # must not open its own connection.  Timeout is enforced by
        # _wrap_tool (300 s + interrupt), not here.
        result_rows = query_fn(db_conn, cfg_hash)
        # Ensure plain dicts — rows must be materialised before returning.
        safe_rows: list[dict] = [dict(r) for r in result_rows]
        paths = collect_result_paths(safe_rows, root)
        if paths:
            return safe_rows, _stale_files(db_conn, cfg_hash, paths, root), 0, []
        if holds_past_end_info(safe_rows):
            # A page after the last row: the answer exists, see
            # holds_past_end_info.
            return safe_rows, [], 0, []
        # An empty search result is the case the caller most easily reads as
        # "does not exist".
        dirty, new_sources = diagnose_empty_result(db_conn, cfg_hash, root)
        return safe_rows, [], dirty, new_sources

    safe_rows, stale_f, dirty, new_sources = executor.execute_sync(_query, config_hash)

    if stale_f or dirty or new_sources:
        # Kept here, not in annotate_stale: this path knows that the project
        # has a database, thus _db_path cannot raise.  A new source file
        # starts the daemon too: the check at its start finds the file, and
        # its index run builds it where the backend can build on its own
        # (`cli._index._plan_auto_build`).
        _ensure_daemon_running(root)
    return annotate_stale(
        safe_rows, stale_f, empty_dirty_count=dirty, empty_new_sources=new_sources
    )


# ── shared stale annotation ──
# _with_stale_recovery above serves the search handlers, which always give a
# list of records.  The call-graph, inheritance, and source handlers give
# either a list or a single dict, thus they need a shape-tolerant form.  Both
# use the same detection: compare the mtime of every file that the result
# names against the mtime that the index holds.

# The two texts below give the fact and no action.  The action depends on
# whether an index run is in progress, and the state of the index in the
# same answer gives it (`index_state.annotate_index_state`).  WHY: this text
# said "Background reindex in progress" also when no run was there, and
# "Run 'fw-context index'" also when a run was about to start.
STALE_RESULT_MESSAGE = (
    "Results can be out of date — {count} file(s) changed after the last "
    "index run."
)

# An empty result names no file, thus the per-record check has nothing to
# compare.  Without this second message the caller reads "nothing found" as
# "does not exist", and the empty-result playbook makes that worse: the model
# tries four or five tools, gets nothing every time, and the repetition reads
# as proof.
EMPTY_RESULT_STALE_MESSAGE = (
    "No result, and {count} indexed file(s) changed after the last index run. "
    "What you look for can be in one of them, thus an empty result is not "
    "proof that it does not exist."
)

# A file that compile_commands.json does not cover is a stronger case than a
# changed file: only a build writes that file.  The text names no command:
# the command depends on the backend.  `--build` fails for a database of the
# user (`[index] compile_commands`) and for a build that runs in an IDE.
# The state of the answer (`index_state.annotate_index_state`) and
# `get_project_status` name it, from one function
# (`autobuild.build_advice`).
EMPTY_RESULT_NEW_SOURCE_MESSAGE = (
    "No result, and {count} source file(s) are not in compile_commands.json "
    "(first: {first}). They have no translation unit, and only a build adds "
    "them. When no index run is in progress or scheduled, get_project_status "
    "names the command that adds them."
)

# The handlers do not agree on one name for the path of a record, thus a
# check for a single key silently skips whole tools.  The names below were
# collected from the actual output of every call-graph, inheritance, and
# source tool against an indexed project.
#
# Aliases for the one file that a record is about — the first one present
# wins, because a record that holds two of them names the same file twice.
_PRIMARY_PATH_KEYS = ("file", "file_path", "source_file")
# Keys of records that name more than one file.  ``find_indirect_targets``
# gives the definition of a function and the place that stored it, and they
# can be different files, thus both must be checked.
_EXTRA_PATH_KEYS = ("stored_file",)


def collect_result_paths(result, root: Path, *, _nested: bool = False) -> list[str]:
    """Give the absolute path of every file that *result* names.

    Accepts both result shapes that the handlers use: a list of records, and
    a single record.  A record with no path key adds nothing, thus an error
    dict or a summary dict passes through without a stat() call.

    Which tool uses which key:

    * ``file`` — ``find_callers``, ``find_references``, the search tools,
      ``get_file_map``, ``read_file``, and the ``methods`` of
      ``find_wrapper_callers``
    * ``file_path`` — ``find_dead_code``, ``find_hotspots``,
      ``find_all_callers_recursive``, ``find_callees_recursive``
    * ``source_file`` — ``trace_data_flow``
    * ``file`` + ``stored_file`` — ``find_indirect_targets``

    Args:
        result: A record, or a list of records.
        root: Project root, for the relative paths that the index stores.
        _nested: Internal.  True while the function reads a nested list, and
            it stops a second descent.

    Returns:
        list[str]: The absolute paths, with duplicates.  ``_stale_files``
        removes them before it calls stat().
    """
    records = result if isinstance(result, list) else [result]
    paths: list[str] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        for key in _PRIMARY_PATH_KEYS:
            value = record.get(key)
            if value:
                paths.append(abs_path(root, value))
                break
        for key in _EXTRA_PATH_KEYS:
            value = record.get(key)
            if value:
                paths.append(abs_path(root, value))
        if _nested:
            continue
        # One level down, no more.  ``find_wrapper_callers`` holds its paths
        # in ``methods``, thus a check of the top level alone covers none of
        # its files.  The depth stops at one because no handler nests deeper,
        # and an open recursion would walk large results for nothing.
        for value in record.values():
            if isinstance(value, list) and any(isinstance(v, dict) for v in value):
                paths.extend(collect_result_paths(value, root, _nested=True))
    return paths


def annotate_stale(
    result,
    stale_files: list[str],
    *,
    empty_dirty_count: int = 0,
    empty_new_sources: list[str] | None = None,
):
    """Add a stale warning to *result*.

    Three conditions produce a warning, in this order of precedence:

    * *stale_files* — the result names files, and some of them changed.
    * *empty_new_sources* — the result names no file, and these source files
      are absent from compile_commands.json.  Named first among the empty
      cases, because it is the only one that needs ``--build``.
    * *empty_dirty_count* — the result names no file, and this many indexed
      files changed.

    The last two exist because an empty result gives per-record detection
    nothing to compare, and the caller reads silence as absence.

    A list gets the warning as its first record, which matches the shape that
    ``_with_stale_recovery`` gives.  A dict gets ``stale_warning`` and
    ``stale`` keys instead — a leading record would break the dict contract
    of the source handlers.  The record of a list holds ``stale`` too, and
    the warning about *empty_new_sources* also holds ``unindexed_sources``
    (the count): the state of the index
    (`index_state.annotate_index_state`) reads the keys in the two shapes,
    and it does not parse the text.  WHY a key of its own: such a file did
    not change, and only a build adds it.

    Returns *result* unchanged when no condition holds.

    WHY no daemon start here: ``server.main`` starts the watcher daemon and
    its ping loop keeps it alive, thus a query does not have to.  A side
    effect in this function would also break every caller whose project has
    no database — ``_db_path`` raises there, and a warning must never fail
    the query it describes.
    """
    facts: dict = {"stale": True}
    if stale_files:
        message = STALE_RESULT_MESSAGE.format(count=len(stale_files))
    elif empty_new_sources:
        message = EMPTY_RESULT_NEW_SOURCE_MESSAGE.format(
            count=len(empty_new_sources), first=empty_new_sources[0]
        )
        facts["unindexed_sources"] = len(empty_new_sources)
    elif empty_dirty_count:
        message = EMPTY_RESULT_STALE_MESSAGE.format(count=empty_dirty_count)
    else:
        return result

    if isinstance(result, list):
        return [{"warning": message, **facts}, *result]
    if isinstance(result, dict):
        return {**result, "stale_warning": message, **facts}
    return result


def diagnose_empty_result(conn, config_hash: str, root: Path) -> tuple[int, list[str]]:
    """Explain an empty result: ``(changed_file_count, unindexed_sources)``.

    Runs only when the result names no file, thus its cost falls on the
    queries that returned nothing anyway.

    ``use_cache=False`` on purpose: the cache of ``_count_modified_files``
    validates itself against ``MAX(mtime)`` of the files table, which only a
    reindex changes.  An edit on disk leaves that cache valid, thus a cached
    answer would miss the very edit this check exists for.

    NOT cached either, for the same reason.  A cache on this answer was
    tried and dropped: the scan hashes every file, 46 to 65 ms on the
    largest test projects, and a cached diagnosis outlives the edit it
    describes for as long as its TTL.
    """
    dirty = _count_modified_files(conn, config_hash, root, use_cache=False)
    row = conn.execute(
        "SELECT compile_commands_path FROM build_configs WHERE config_hash=?",
        (config_hash,),
    ).fetchone()
    if row is None or not row["compile_commands_path"]:
        return dirty, []
    return dirty, find_unindexed_sources(
        conn, config_hash, root, Path(row["compile_commands_path"])
    )


def with_stale_annotation(
    root: Path, executor, query_fn, config_hash: str, *, diagnose_empty: bool = True
):
    """Run *query_fn* on *executor* and annotate a stale result.

    The staleness check must share the connection with the query, thus it
    runs inside the same ``execute_sync`` call.  A separate call would take
    the executor lock twice and could see a different index state.

    A result that names files is checked file by file.  A result that names
    none goes to ``diagnose_empty_result``: an empty answer is the case where
    the caller most needs to know that the index is behind, and it is the one
    case where per-record detection has nothing to work with.

    *diagnose_empty* is for the multi-scope caller.  The diagnosis describes
    the project, not one build of it, and every scope would reach the same
    conclusion — ``execute_scoped`` then throws the duplicates away.  Nine
    configs on the Zephyr project meant nine scans of the whole index for one
    message.
    """

    def _query(conn, cfg_hash):
        result = query_fn(conn, cfg_hash)
        paths = collect_result_paths(result, root)
        if paths:
            return result, _stale_files(conn, cfg_hash, paths, root), 0, []
        # A page after the last row names no file, and it is no empty
        # answer either: see holds_past_end_info.
        if not diagnose_empty or holds_past_end_info(result):
            return result, [], 0, []
        dirty, new_sources = diagnose_empty_result(conn, cfg_hash, root)
        return result, [], dirty, new_sources

    result, stale, dirty, new_sources = executor.execute_sync(_query, config_hash)
    return annotate_stale(
        result, stale, empty_dirty_count=dirty, empty_new_sources=new_sources
    )
