"""Post-processing pipelines that run AFTER libclang parsing is complete.

The indexer loop first extracts symbols from each translation unit via
libclang.  That phase is TU-parallel and focused on raw symbol + reference
extraction.  This module handles everything that must run *sequentially*
after the full symbol table is available:

**Why post-processing is separate from parsing**

1. **Global knowledge required.**  The inheritance graph, the call graph
   and the edges of the indirect calls need the complete symbol table —
   they cannot work on a single TU at a time.

2. **Dependency ordering.**  Steps have strict dependencies:
   FTS5 rebuilding must see the final symbol set, PageRank needs the
   complete call graph, and the resolution of the indirect calls needs
   the slot facts of each unit.  A data-driven pipeline (``_STEPS``) ensures correct ordering
   and skips optional phases based on user configuration.

3. **Idempotency for resilience.**  If a step fails mid-way, the next
   reindex run can pick up where it left off — a step with output for
   each symbol (embeddings, LLM analysis) keeps the rows that are still
   valid.  The steps that derive one result from the whole graph
   (the slot edges, PageRank, the hotspot cache) compute it again in each
   run: an incremental run changes their input, and a "skip when rows
   exist" check then keeps a stale result.

**Pipeline phases (in order)**

1. **Purge missing files** — remove symbols from deleted source files
2. **FTS5 rebuild** — rebuild full-text search indexes for symbols,
   files, and macros
3. **Orphan cleanup** — remove dangling rows in related tables
4. **Project alignment** — mark which files belong to the project
   vs. The vendor SDK
5. **Manifest update** — write ``manifest.json`` for incremental
   reindex tracking
6. **Macro expansion** — resolve ``#define`` values via libclang
   preprocessing
7. **Slot edges** — give each indirect call its targets, with the rules
   of the SDK model (a task that the scheduler starts, a callback of a
   library without source)
8. **Embeddings** — compute vector embeddings for semantic search
9. **LLM analysis** — generate natural-language symbol explanations
10. **PageRank + hotspot cache** — compute call-graph centrality
    and pre-aggregate caller counts
11. **Finalize manifest** — stamp build config with verification status
12. **Cleanup old builds** — delete data from previous indexing runs
    (unless a reindex is paused)
13. **WAL checkpoint** — flush SQLite write-ahead log to disk

The virtual-method override map is no step: the parse of each unit gives
it from the compiler (``_overrides.py``).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from ..mcp.shared.pid_file import PidFile
from ..path_key import index_key, is_absolute_key
from ..utils import SAFE_EXCEPT, is_fatal
from . import _force_llm_marker as force_llm_marker
from ._embedding import _build_embeddings
from ._llm_analysis import ContextChoice, _build_llm_analysis
from ._manifest_updater import _backfill_header_source_hashes, _update_manifest_after_index, mark_pending_units
from .db import (
    CURRENT_ROW_FORMAT,
    CURRENT_SCHEMA_VERSION,
    WriteLockTimeout,
    clear_embedding_stash,
    delete_build_data,
    full_text_in_step,
    rebuild_full_text,
    transaction,
    upsert_build_config,
    write_lock,
)
from .db._chunking import chunked
from .manifest import PARSE_FATAL, _is_generated_header
from .manifest import save as save_manifest

log = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════
# SECTION: Post-processing pipeline (→ postprocessor.py)
# ═══════════════════════════════════════════════════════════════

#: Clears only the scores that are not 0.  Each UPDATE of a symbols row
#: fires the trigger ``symbols_au``, which tokenizes the row again into
#: ``symbols_fts`` with its ``source``.  A write of 0 over 0 would pay that
#: cost for each symbol of the config and change nothing.
_CLEAR_PAGERANK_SQL = "UPDATE symbols SET pagerank = 0.0 WHERE config_hash = ? AND pagerank != 0.0"


def _build_pagerank(conn, config_hash: str, *, write_lock_held: bool = False) -> None:
    """Compute PageRank scores for function/method symbols from the call graph.

    Iterates until convergence (max 50 iterations, damping factor 0.85).
    Scores are normalized to 0.0–1.0 and stored in ``symbols.pagerank``.

    PageRank gives each function a centrality score — how many callers
    (direct and indirect, weighted) depend on it.  This powers the
    ``find_hotspots`` tool: functions with high PageRank have the most
    architectural weight and are the best candidates for refactoring,
    testing, or optimization.

    Damping factor 0.85 is the standard value from the original PageRank
    paper, balancing the random-surfer probability with the link-following
    probability.  Max 50 iterations covers even large codebases (10k+
    functions) because the call graph is sparse — almost all call graphs
    converge within 20-30 iterations.  The convergence threshold of
    1e-6 is sufficient for a stable ordering; higher precision adds
    iterations without changing relative rankings.

    Each call computes all scores of the config again, and first sets every
    score of the config to 0.  An incremental run inserts the symbols of a
    parsed file again with pagerank 0, thus a "skip when scores exist" check
    kept them at 0.  A symbol that left the call graph must not keep the
    score of an earlier run.  The computation takes at most 2 s on an index
    of 60 000 symbols.
    Requires the reference index (``fw-context index`` — refs on by default).
    """
    # Load edges: only `call` ref_kind to avoid inflating scores with
    # indirect/constructor edges.  JOIN on symbols ensures both endpoints
    # are indexed functions — filters out refs to variables and macros.
    edges = conn.execute(
        """SELECT DISTINCT r.from_usr, r.to_usr
           FROM refs r
           JOIN symbols fs ON fs.usr = r.from_usr AND fs.config_hash = r.config_hash
           JOIN symbols ts ON ts.usr = r.to_usr AND ts.config_hash = r.config_hash
           WHERE r.config_hash = ?
             AND r.ref_kind = 'call'
             AND fs.kind IN ('function', 'method', 'constructor', 'destructor', 'lambda')
             AND ts.kind IN ('function', 'method', 'constructor', 'destructor', 'lambda')
             AND r.from_usr != ''
             AND r.to_usr != ''
        """,
        (config_hash,),
    ).fetchall()

    # Build adjacency lists: outgoing (who-this-calls) for rank distribution,
    # incoming (who-calls-this) for rank accumulation.
    outgoing: dict[str, list[str]] = {}
    incoming: dict[str, list[str]] = {}
    all_nodes: set[str] = set()

    for e in edges:
        frm, to = e["from_usr"], e["to_usr"]
        outgoing.setdefault(frm, []).append(to)
        incoming.setdefault(to, []).append(frm)
        all_nodes.add(frm)
        all_nodes.add(to)

    n = len(all_nodes)
    if n == 0:
        with transaction(conn):
            conn.execute(_CLEAR_PAGERANK_SQL, (config_hash,))
        log.info("No call graph edges — no symbol has a PageRank score")
        return

    damping = 0.85
    scores: dict[str, float] = {node: 1.0 / n for node in all_nodes}

    # Standard PageRank iteration: each function distributes its score
    # equally among outgoing call edges.  The |outgoing| for
    # undirected-graph nodes defaults to [1] so they don't divide by zero —
    # their score dissipates into the (1-damping)/n base term.
    for iteration in range(50):
        new_scores: dict[str, float] = {}
        for node in all_nodes:
            rank = (1 - damping) / n
            for caller in incoming.get(node, []):
                out_count = len(outgoing.get(caller, [1]))
                rank += damping * scores[caller] / out_count
            new_scores[node] = rank
        diff = sum(abs(new_scores[node] - scores[node]) for node in all_nodes)
        scores = new_scores
        if diff < 1e-6:
            log.info("PageRank converged after %d iterations", iteration + 1)
            break

    # Normalize to 0.0–1.0 so scores are human-readable and comparable
    # across reindex runs.  Division by max_score preserves relative
    # ordering while bounding values in [0, 1].
    max_score = max(scores.values()) if scores else 1.0
    if max_score > 0:
        for node in scores:
            scores[node] /= max_score

    # One transaction: a reader never sees the scores cleared and not yet
    # written again.
    with transaction(conn):
        conn.execute(_CLEAR_PAGERANK_SQL, (config_hash,))
        conn.executemany(
            "UPDATE symbols SET pagerank = ? WHERE config_hash = ? AND usr = ?",
            [(scores[usr], config_hash, usr) for usr in scores],
        )

    log.info("PageRank stored: %d nodes", n)


def _build_hotspot_cache(conn, config_hash: str, *,
                         write_lock_held: bool = False, db_dir: Path | None = None) -> None:
    """Pre-compute hotspot caller counts for instant ``find_hotspots`` queries.

    The ``find_hotspots`` tool must return a ranked list of functions by
    caller count in under a second.  Computing ``COUNT(*) ... GROUP BY``
    on the ``refs`` table at query time would require a full scan of
    millions of refs rows — tens of seconds on large codebases.  This
    cache stores pre-aggregated counts keyed by ``symbol_id`` so the
    tool does a simple ``ORDER BY caller_count DESC LIMIT N``.

    Counts both ``call`` and ``indirect`` reference kinds so that
    function-pointer callbacks and ISR vector registrations are included
    in the caller count.

    Each call builds the cache of the config again.  An incremental run
    deletes the symbols of each file that it parses again, and
    ``ON DELETE CASCADE`` removes their cache rows.  The rows of the other
    files stay, thus a "skip when rows exist" check left the functions of
    each changed file out of ``find_hotspots``.  The build takes at most
    2 s on an index of 60 000 symbols.
    Requires the reference index.
    """
    with write_lock(db_dir, timeout=5.0) if not write_lock_held and db_dir is not None else nullcontext():
        with transaction(conn):
            conn.execute("DELETE FROM hotspot_cache WHERE config_hash = ?", (config_hash,))
            conn.execute(
                """INSERT INTO hotspot_cache (config_hash, symbol_id, caller_count)
                   SELECT r.config_hash, s.id, COUNT(r.rowid)
                   FROM refs r
                   JOIN symbols s ON s.usr = r.to_usr AND s.config_hash = r.config_hash
                   WHERE r.config_hash = ?
                     AND s.is_definition = 1
                     AND r.ref_kind IN ('call', 'indirect', 'implicit_construct')
                   GROUP BY s.usr
                """,
                (config_hash,),
            )

    cnt = conn.execute("SELECT COUNT(*) FROM hotspot_cache WHERE config_hash = ?", (config_hash,)).fetchone()[0]
    log.info("Hotspot cache stored: %d entries", cnt)


# ── Content-hash helpers ────────────────────────────────────────────



# ═══════════════════════════════════════════════════════════════
# SECTION: Post-processing pipeline steps
# ═══════════════════════════════════════════════════════════════


def _step_purge_missing_files(conn: sqlite3.Connection, ctx: dict) -> None:
    """Purge ghost records of files that no longer exist on disk.

    Runs first in the pipeline so FTS, embeddings, the slot edges, and
    PageRank are not built on ghost nodes that are deleted moments later.

    Uses a ThreadPoolExecutor for parallel ``os.path.exists()`` checks
    because file-existence is I/O-bound — the GIL does not block it and
    checking thousands of files sequentially would add seconds of latency
    while the I/O scheduler is idle.

    The threshold guard prevents accidental mass-deletion: if >20% of
    indexed files are missing, the index is likely pointing at a
    disconnected mount or stale project root, not genuinely deleted files.
    """
    from ..utils import abs_path

    config_hash = ctx["config_hash"]
    project_root = ctx["project_root"]
    build_patterns = ctx.get("build_dir_patterns") or []

    rows = conn.execute(
        "SELECT id, path FROM files WHERE config_hash = ?",
        (config_hash,),
    ).fetchall()

    # Collect candidates: skip empty paths (header-less TU markers) and
    # build-output files (regenerated independently of source control).
    candidates: list[tuple[int, str, str]] = []  # (id, db_path, abs_path)
    for r in rows:
        db_path = r["path"]
        if not db_path:
            continue
        if any(pat in db_path for pat in build_patterns):
            continue
        # An absolute key is a file outside project_root (system headers
        # etc.): skip it.  path_key.index_key gives a relative key to each
        # file inside the root.
        if is_absolute_key(db_path):
            continue
        abs_p = abs_path(project_root, db_path)
        candidates.append((r["id"], db_path, abs_p))

    if not candidates:
        return

    # Guard: abort when too many files are missing (offline mount etc.)
    threshold_pct = ctx.get("purge_max_missing_percent", 20)
    total = len(candidates)
    if total == 0:
        return

    missing: list[tuple[int, str]] = []
    with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as ex:
        futures = {
            ex.submit(os.path.exists, abs_p): (file_id, db_path)
            for file_id, db_path, abs_p in candidates
        }
        for f in as_completed(futures):
            if not f.result():
                missing.append(futures[f])

    if not missing:
        return

    missing_pct = (len(missing) / total) * 100
    if missing_pct > threshold_pct:
        log.warning(
            "Ghost-file purge aborted: %d/%d files (%.1f%%) missing from disk "
            "(threshold %d%%). Possible offline mount or wrong project root.",
            len(missing), total, missing_pct, threshold_pct,
        )
        return

    from .db import purge_missing_files_batch

    removed = purge_missing_files_batch(
        conn, config_hash, missing,
        db_dir=ctx["db_dir"],
    )
    # The macros step reads it: see _needs_macros.
    ctx["removed_files"] = ctx.get("removed_files", 0) + len(missing)
    preview = ", ".join(p for _, p in missing[:5])
    if len(missing) > 5:
        preview += f", … (+{len(missing) - 5} more)"
    log.info("Purged %d ghost file(s), %d symbol(s): %s", len(missing), removed, preview)


def _step_rebuild_fts(conn: sqlite3.Connection, ctx: dict) -> None:
    """Make the full-text index again when rows went past it: this run stored units, or an earlier run stopped.

    A run without a change keeps it: the triggers put its few writes there.
    """
    if full_text_in_step(conn):
        return
    rebuild_full_text(conn)


def _step_orphan_cleanup(conn: sqlite3.Connection, ctx: dict) -> None:
    """Remove orphaned files, embeddings, and LLM analysis rows."""
    from .db import clean_orphan_embeddings, clean_orphan_embeddings_vec, delete_orphan_files

    delete_orphan_files(conn, ctx["config_hash"], ctx["project_root"])
    clean_orphan_embeddings(conn)
    clean_orphan_embeddings_vec(conn)
    conn.execute(
        "DELETE FROM llm_analysis WHERE symbol_id NOT IN (SELECT id FROM symbols)"
    )


def _step_align_is_project(conn: sqlite3.Connection, ctx: dict) -> None:
    """Mark project files in the ``files`` table based on project/vendor patterns.

    A file row with ``is_project = 0`` gets 1 when
    :func:`~fw_context_mcp.indexer.sdk_detect.classify_key` gives 1 for its
    key: a project pattern matches it, or it is inside the project root and
    no vendor pattern matches it.  A key outside the root (a system header,
    an SDK outside the project) stays 0 unless a project pattern claims it.

    WHY this step after the symbols: a file row can come from the content
    pass or from a macro header, which set no ``is_project`` of their own.
    The step never lowers 1 to 0: a file that holds a project symbol stays
    project code.
    """
    config_hash = ctx["config_hash"]
    project_patterns_list: list[str] = ctx["project_patterns_list"]
    vendor_patterns: list[str] = ctx["vendor_patterns"]

    # The rule of classify_key, the rule that set is_project of each symbol.
    # WHY not SQL: the step had a second copy of the rule, with GLOB for the
    # project patterns (case-sensitive), LIKE for the vendor patterns (not
    # case-sensitive) and "NOT LIKE '/%'" for a key outside the root, which
    # missed the Windows keys ("C:/...").  The step only raises 0 to 1: a
    # file with a project symbol keeps 1.
    from .sdk_detect import classify_key

    rows = conn.execute(
        "SELECT id, path FROM files WHERE config_hash = ? AND is_project = 0",
        (config_hash,),
    ).fetchall()
    project_ids = [
        row["id"] for row in rows
        if classify_key(row["path"], vendor_patterns, project_patterns_list) == 1
    ]
    for batch in chunked(project_ids):
        marks = ",".join("?" * len(batch))
        conn.execute(f"UPDATE files SET is_project = 1 WHERE id IN ({marks})", batch)
    conn.commit()


def _step_update_manifest(conn: sqlite3.Connection, ctx: dict) -> None:
    """Update manifest.json and refresh header mtimes from it."""
    config_hash = ctx["config_hash"]
    updated_manifest = _update_manifest_after_index(
        manifest=ctx["manifest"],
        units=ctx["units"],
        project_root=ctx["project_root"],
        db_dir=ctx["db_dir"],
        compile_commands=ctx["compile_commands"],
        updated_count=ctx["updated"],
         tu_headers=ctx["tu_headers"] if ctx["tu_headers"] else None,
         build_dir_patterns=ctx["build_dir_patterns"],
         vendor_patterns=ctx.get("vendor_patterns"),
         config_hash=config_hash,
         scope=ctx.get("scope"),
         reparsed_tus=ctx.get("reparsed_tus"),
         fatal_listings=ctx.get("fatal_listings", ()),
         transient_defines=ctx["transient_defines"],
         flags_hashes=ctx.get("flags_hashes"),
     )
    # Keep whichever manifest is now authoritative so the coverage purge does
    # not have to re-read it.  A no-op run returns None and leaves the
    # on-disk manifest (already loaded into ctx) current.
    ctx["effective_manifest"] = updated_manifest or ctx.get("manifest")
    # After each branch of the update above, also the one that keeps the
    # manifest as it is: a run whose second parse failed can store no unit.
    # A unit whose parse or store failed keeps the rows of its last parse,
    # and its entry keeps the hashes of that parse: without the mark, the
    # status read an index without the result of the unit as current.
    to_parse = ctx["odr_pending"] | ctx["failed_units"]
    if to_parse and ctx["effective_manifest"] is not None:
        flagged = mark_pending_units(ctx["effective_manifest"], to_parse, ctx["project_root"])
        if flagged:
            save_manifest(ctx["effective_manifest"], ctx["db_dir"], config_hash)
            log.info(
                "manifest.json: %d entr(ies) of units to parse again (the places of C++ types, a failed parse)",
                flagged,
            )
    # Each run, also a run that parsed nothing: the rows of an older index
    # stay without a hash until something writes them.  In a transaction of
    # its own: the writes stayed open, and the first later step that rolled
    # back its own transaction (macros, finalize_manifest) took them too.
    with transaction(conn):
        _backfill_header_source_hashes(
            conn,
            config_hash,
            ctx["project_root"],
            ctx["effective_manifest"],
            hash_cache=ctx.get("header_hash_cache"),
        )


@dataclass(frozen=True)
class _Coverage:
    """The files that this build reads.

    *complete* is True when the list names each file that the units of the
    build read.  A file that is not in a complete list left the build.
    """

    files: set[str]
    complete: bool


def _coverage_of_build(conn: sqlite3.Connection, ctx: dict) -> _Coverage | None:
    """Return the files that belong to this build, or None if unknown.

    A file belongs to the build when it is a unit of the current
    ``compile_commands.json``, or a header that one of those units includes,
    or a file that the assembly pass or the linker script pass read.

    The units come from *units*, never from the manifest: when no unit was
    re-parsed the manifest is not rewritten, so a unit dropped from the build
    would still be listed there.  The headers can only come from the
    manifest, the sole record of what each unit includes.  Only the entries
    of the current units count, so a dropped unit takes its headers with it
    (unless another unit includes them too).

    The list is complete when these are true:

    * Each listing of a unit has an entry with a source hash and without
      ``needs_reparse``.  A preliminary entry has no hash and no headers.
      The mark says that the entry and the rows of the unit can differ, or
      that libclang did not load the unit.
    * The last parse of no listing stopped at a fatal error.  Such a parse
      reads no include after a header that it does not find, thus its header
      list is too short, for example when the SDK is on a disk that is
      offline.  A unit that asks for a header with ``__has_include`` gives no
      error: without the header it is a complete unit of an other text.
    * The preprocessor read each assembly unit: a unit that failed gives no
      paths.

    None: the list is not complete, and no entry names a header.  To delete
    rows on that basis would remove every header of the index.
    """
    entries = (ctx.get("effective_manifest") or {}).get("entries") or []
    if not entries:
        return None

    # A count, not a set: compile_commands.json can list one file more than
    # once with other flags, and each listing reads its own headers.
    listings = Counter(index_key(unit.file, ctx["project_root"]) for unit in ctx["units"])
    described: Counter[str] = Counter()
    headers_of_build: set[str] = set()
    for entry in entries:
        path = entry.get("file")
        if path not in listings:
            continue
        # Built from the lists of the units, never from the shared headers
        # map of the manifest: an orphan left in the map by a re-parse that
        # stopped including a header would keep that file in the build, and
        # its rows would stay.
        headers_of_build.update(entry.get("headers") or ())
        if entry.get("source_hash") and not entry.get("needs_reparse") and not entry.get(PARSE_FATAL):
            described[path] += 1

    # An entry of an older version does not say that its parse was fatal; the
    # row of the unit does.
    fatal = {
        row["path"] for row in conn.execute(
            "SELECT path FROM files WHERE config_hash = ? AND parse_fatal = 1", (ctx["config_hash"],),
        )
    }
    complete = (
        not listings - described
        and fatal.isdisjoint(listings)
        and not ctx.get("asm_failed", 0)
    )
    if not complete and not headers_of_build:
        return None
    # The files of the assembly units and the linker scripts are part of the
    # build and of neither source above: libclang never parsed them.  They
    # were written and then deleted again in the same run until this union
    # existed.
    return _Coverage(listings.keys() | headers_of_build | set(ctx.get("asm_paths") or ()), complete)


def _step_purge_files_outside_build(conn: sqlite3.Connection, ctx: dict) -> None:
    """Delete index rows for files that no longer belong to the build.

    WHY this step exists: ``config_hash`` identifies the compilation dialect,
    so dropping a source file from ``compile_commands.json`` no longer mints a
    new build.  Nothing else notices the file left — ``purge_missing`` only
    looks for files gone from DISK, and ``delete_orphan_files`` only removes
    rows with no symbols, no macros and empty content.  Without this step a
    removed TU keeps its symbols, macros, refs and file content forever.

    When the list of the files is complete (:func:`_coverage_of_build`),
    each file outside it goes, also when a large library left the build.
    WHY no limit there: a limit kept the text of such a library in the
    index in every run, and ``search_content`` gave code that the build
    does not compile.

    When the list is not complete, a file outside it can still belong to
    the build.  Then the guard of ``purge_missing`` applies: the step
    deletes nothing when more than ``purge_max_missing_percent`` of the
    files are outside the list.
    """
    config_hash = ctx["config_hash"]
    coverage = _coverage_of_build(conn, ctx)
    if coverage is None:
        log.debug("coverage purge skipped: the manifest does not name the headers of the build")
        return

    # Vendor and SDK files are candidates too, not just project sources: a
    # framework upgrade replaces headers, and the ones it dropped must go with
    # it.  That only works because the manifest now records every file an
    # #include reached, extensionless C++ standard headers and .tcc template
    # bodies included.  While it carried an extension whitelist this step
    # deleted 29 real files and 1810 symbols on the ESP32 project.
    rows = conn.execute(
        "SELECT id, path FROM files WHERE config_hash = ? AND path != ''",
        (config_hash,),
    ).fetchall()
    stale = [(r["id"], r["path"]) for r in rows if r["path"] not in coverage.files]
    if not stale:
        return

    threshold_pct = ctx.get("purge_max_missing_percent", 20)
    stale_pct = (len(stale) / len(rows)) * 100
    if not coverage.complete and stale_pct > threshold_pct:
        log.warning(
            "Coverage purge aborted: %d/%d files (%.1f%%) are outside the build "
            "(threshold %d%%), and the list of the files of the build is not complete: "
            "a unit did not parse, or its parse stopped at a fatal error.",
            len(stale), len(rows), stale_pct, threshold_pct,
        )
        return

    from .db import purge_missing_files_batch

    removed = purge_missing_files_batch(conn, config_hash, stale, db_dir=ctx["db_dir"])
    # The macros step reads it: see _needs_macros.
    ctx["removed_files"] = ctx.get("removed_files", 0) + len(stale)
    preview = ", ".join(p for _, p in stale[:5])
    if len(stale) > 5:
        preview += f", … (+{len(stale) - 5} more)"
    log.info(
        "Purged %d file(s) no longer in the build, %d symbol(s): %s",
        len(stale), removed, preview,
    )


def _step_internal_usrs(conn: sqlite3.Connection, ctx: dict) -> None:
    """Give each reference to a `static` function the USR of its symbol (``_internal_usrs``).

    WHY before the slot edges: the keys of the slot facts name the USR,
    and the resolution joins the facts of the C units and of the C++ units
    by it.  WHY in each run: each parse writes the USR of its own language.
    """
    from ._internal_usrs import unify_internal_functions

    conn.commit()
    with transaction(conn):
        counts = unify_internal_functions(conn, ctx["config_hash"])
    if counts["refs"] or counts["slot_values"] or counts["declarations"]:
        log.info(
            "Internal functions: %d reference(s) and %d slot value(s) moved to the USR of their symbol, "
            "%d declaration row(s) of an other USR deleted",
            counts["refs"], counts["slot_values"], counts["declarations"],
        )


def _step_resolve_slots(conn: sqlite3.Connection, ctx: dict) -> None:
    """Give each indirect call its targets: the call edges of the slot facts and of the SDK model.

    WHY in each run, also an incremental one: a fact of one unit can change
    the targets of a call in an other unit, thus the step replaces the
    edges of the whole build (``_slot_resolution``).  The rules of the SDK
    model (``_sdk_model``) name symbols of the build, thus the step writes
    their links again first.  So does it with the slot facts of the
    interrupt registrations of the build artifact (``_isr_facts``): the
    build makes the artifact again.
    """
    from ._isr_facts import write_isr_slot_facts
    from ._sdk_model import project_rules, write_links
    from ._slot_resolution import resolve_slot_edges

    rules = project_rules(ctx.get("project_root"))
    # One transaction: a failure leaves the edges of the last run, and not
    # a delete that the commit of a later step would store alone.  The
    # commit before it keeps the rows of the steps before out of its
    # rollback.
    conn.commit()
    with transaction(conn):
        write_links(conn, ctx["config_hash"], rules)
        write_isr_slot_facts(conn, ctx["config_hash"], ctx.get("project_root"))
        counts = resolve_slot_edges(conn, ctx["config_hash"])
    log.info(
        "Slot edges: %d edge(s) for %d indirect call(s): %d by slot, %d by type only, "
        "%d to an address, %d unresolved; %d edge(s) of an SDK rule",
        counts["edges"], counts["sites"], counts["slot"], counts["type_only"], counts["address"],
        counts["unresolved"], counts["sdk"],
    )


def _needs_macros(ctx: dict) -> bool:
    """Say if the values of the macros can differ from the last run.

    They come from the units (``clang -dM -E`` of each one), and the value
    of a row is the definition of its name at the end of each unit that
    reads its file (``macros.store_values_of_build``).  The values change
    only when a unit was re-parsed (its source, its headers or its flags
    changed, or the build is new) or when a file left the index.  Otherwise
    the step gives the stored values again: measured on a Mbed project of
    878 units, 104 s in each run that changed nothing.  A partial step over
    the re-parsed units cannot give the value of a row that an unchanged
    unit reads too, thus the step runs over all units or not at all.

    ``pending_run`` says that rows of the build exist that no macros step
    saw (``_run_marker``): an earlier run stored rows and stopped before
    this step, or its macros step failed, or ``reindex_file`` stored rows.
    Their units now read as unchanged, and their values are not in the
    index.
    """
    return bool(ctx.get("updated")) or bool(ctx.get("removed_files")) or bool(ctx.get("pending_run"))


@dataclass(frozen=True)
class PostprocessOutcome:
    """What the runner needs of the post-processing: the steps that failed, and the units with no macro answer."""

    failed_steps: frozenset[str]
    macro_no_answer: tuple[tuple[str, str], ...]


def _step_expand_macros(conn: sqlite3.Connection, ctx: dict) -> None:
    """Store the value of each macro row: the definition of its name at the end of each unit that reads its file.

    Each unit of the build runs ``clang -dM -E`` once
    (``macros.store_values_of_build``).  A unit with no answer is a
    warning with its reason, its rows say ``no_answer``, and the step puts
    the units in ``ctx["macros_no_answer"]``: the runner then writes them
    into the marker of the run, thus the next run asks again and the state
    of the index names them (``_run_postprocess``).  WHY no
    silent ``pass``: an error of a unit or of SQLite left the values of the
    run before, or none, and no line said so.  An error of SQLite goes to
    the loop of the steps, which logs it.
    """
    from .macros import store_values_of_build

    # The writes of the steps before (the backfill of the header hashes)
    # are not committed yet: an error of this step must not roll them back.
    conn.commit()
    with transaction(conn):
        report = store_values_of_build(
            conn, ctx["config_hash"], ctx["units"], ctx["project_root"],
            manifest=ctx.get("effective_manifest"), flags_hashes=ctx.get("flags_hashes"),
        )
    ctx["macros_no_answer"] = tuple(report.no_answer)
    if report.no_answer:
        shown = "; ".join(f"{key}: {reason}" for key, reason in report.no_answer[:3])
        more = f" (and {len(report.no_answer) - 3} more)" if len(report.no_answer) > 3 else ""
        log.warning(
            "Macro values: %d of %d units gave no definitions, their macro rows say no_answer — %s%s",
            len(report.no_answer), report.units, shown, more,
        )


def _step_build_embeddings(conn: sqlite3.Connection, ctx: dict) -> None:
    """Compute symbol embeddings via the configured LLM backend.

    Embeddings are high-dimensional vectors (1024D for mxbai-embed-large)
    computed from each symbol's signature and docstring.  They power the
    ``semantic_search`` tool — finding symbols by meaning rather than
    by exact keyword match.

    When ``force`` is True, existing embeddings for this config are deleted
    first.  This is necessary after incremental reindex because removed
    symbols would leave orphaned embedding rows that reference stale
    ``symbol_id`` values.

    ``force`` also empties the stash of the re-parsed symbols: a forced run
    re-parses each unit, thus the stash holds each vector of the build, and
    the step took all of them back.  ``--force`` promises a new embedding of
    each symbol, also when nothing that the content hash holds changed (a
    new model under the same name, for example).  The start of the forced run
    recorded that the vectors from before the command serve no other symbol
    (``db.renew_embeddings``).  A vector that the same command made for an
    earlier build is new, and a later build takes it.
    """
    config_hash = ctx["config_hash"]
    llm_config = ctx["llm_config"]
    if ctx["force"]:
        clear_embedding_stash(conn)
        conn.execute(
            "DELETE FROM embeddings WHERE symbol_id IN (SELECT id FROM symbols WHERE config_hash = ?)",
            (config_hash,),
        )
        try:
            conn.execute(
                "DELETE FROM vec_symbols WHERE symbol_id IN (SELECT id FROM symbols WHERE config_hash = ?)",
                (config_hash,),
            )
        except sqlite3.OperationalError:
            pass
        conn.commit()
    _build_embeddings(conn, config_hash, llm_config, ctx["db_dir"])
    conn.commit()


def _step_llm_analysis(conn: sqlite3.Connection, ctx: dict) -> None:
    """Generate natural-language symbol explanations via the configured LLM.

    Each function/method/class definition gets an ``llm_analysis`` row
    with a summary, inputs, and outputs description.  This powers the
    ``explain_symbol`` tool and the pre-computed analysis fields in
    ``search_code`` results.

    The optional ``CacheClient`` avoids re-analyzing symbols that have
    not changed since the last index run — it checks a remote cache
    server (if configured) for existing analyses keyed by symbol USR
    and content hash.  This saves minutes of LLM calls on incremental
    reindexes where only a handful of files changed.
    """
    from ..cache_client import CacheClient

    config_hash = ctx["config_hash"]
    llm_config = ctx["llm_config"]
    cache_server_config = ctx.get("cache_server_config")

    cc = None
    if cache_server_config is not None and cache_server_config.url:
        try:
            cc = CacheClient(
                url=cache_server_config.url,
                token=cache_server_config.token,
                force=cache_server_config.force,
                batch_size=cache_server_config.batch_size,
            )
        except SAFE_EXCEPT as e:
            if is_fatal(e):
                raise
            pass
    # ``--force`` keeps the analyses: a new analysis of each symbol takes
    # hours, an index run minutes (``--force-llm``, ``force_llm_since``).
    # A forced run deletes nothing first: each analysis is replaced when
    # its new one is stored.  Before, a stopped run left the build without
    # the analyses that it did not reach, and the next run took them back
    # from the old entries of the cache.
    finished = _build_llm_analysis(
        conn, config_hash, llm_config, ctx["db_dir"],
        project_root=ctx["project_root"],
        project_only=not ctx["analyze_vendor"],
        cache_client=cc,
        retry_unparseable=True,
        force_since=ctx["force_llm_since"],
        context_choice=ctx.get("context_choice"),
    )
    if ctx["force_llm_since"] is not None and not finished:
        force_llm_marker.mark_unfinished(ctx["db_dir"])
    if cc:
        cc.close()
    conn.commit()


#: The innermost CALLABLE definition that contains ``refs.from_line``.
#:
#: The kind filter is the whole point.  Without it the innermost
#: definition around a reference is very often not a caller at all, and
#: the smallest span wins, which favours exactly the wrong symbols.
#: Measured on one firmware index over the call-like references that had
#: no caller: a ``varglobal`` would have been named 1219 times, a ``class``
#: 455 and a ``struct`` 105, against 629 real callables.  The two shapes
#: behind those numbers are ordinary embedded C and C++ — a static table of
#: function pointers, which is a variable whose initializer holds the
#: callee, and a member initializer inside a class body.  Neither calls
#: anything.
#:
#: A false edge here is permanent: ``refs`` has no column that records
#: where a row came from, thus nothing downstream can tell a repaired edge
#: from one that libclang made.  A missing edge shows up as an empty
#: answer, which a reader can test.
#:
#: The text is one constant because the UPDATE below runs it in the SET and
#: again in the WHERE.  Two copies would drift, and the step would then
#: count rows it did not repair.
#:
#: ``end_line >= s.line`` reaches a body that begins and ends on ONE line.
#: An embedded header carries that shape by habit — ``bool ready() const {
#: return r_; }`` — and ``is_definition = 1`` already keeps a declaration
#: out, thus a span of one line needs no guard of its own.  The guard that
#: asked for a span of more than one line lost only the inline accessors:
#: measured over seven indexed projects, 66 to 1158 such definitions per
#: index and 54 caller-less references that no other body can claim.
#: ``end_line > 0`` stays, because a row with no extent describes no body.
#:
#: The order ends at ``s.usr``.  Two definitions can share a span — one
#: line that holds both, or generated code — and the span alone then ties.
#: This step WRITES an edge into ``refs``, thus a tie that SQLite settles
#: by its scan order would give two index runs two different graphs.
_ENCLOSING_CALLABLE_SQL = """
    SELECT s.usr FROM symbols s
    WHERE s.config_hash = refs.config_hash
      AND s.file_path = refs.from_file
      AND s.is_definition = 1
      AND s.kind IN ('function', 'method', 'constructor', 'destructor')
      AND s.end_line >= s.line
      AND s.end_line > 0
      AND s.line <= refs.from_line
      AND s.end_line >= refs.from_line
    ORDER BY (s.end_line - s.line) ASC, s.usr
    LIMIT 1"""


def _step_repair_from_usr(conn: sqlite3.Connection, ctx: dict) -> None:
    """Give a caller to each reference that the AST walk left without one.

    ``_build_refs`` tracks the enclosing function on a
    stack, and it pops that stack on the line number and on the file of
    each cursor.  Both conditions are heuristics, thus the stack can go
    empty while the walk is still inside a body.  The reference that the
    walk then makes has the correct target, but it has no ``from_usr``.

    Such a reference is not only incomplete, it is invisible.  The
    recursive CTE of ``find_all_callers_recursive`` starts at
    ``SELECT from_usr ... WHERE to_usr = ?`` and ends at
    ``WHERE COALESCE(s_def.name, s_any.name) IS NOT NULL``, thus a NULL
    ``from_usr`` falls out of the graph.  Measured on one firmware index:
    738 call references had no caller, and 697 of them were inside a known
    definition.

    The repair takes the innermost CALLABLE definition that contains the
    line — see ``_ENCLOSING_CALLABLE_SQL`` for why the kind filter carries
    the correctness of this step.  The innermost one is right, because a
    lambda inside a method is the real caller.  A reference with no
    enclosing callable keeps its NULL: it is at file scope, or inside a
    variable initializer or a class body, and none of those calls
    anything.  That is a fact, not a gap.

    Every reference kind is repaired and not only ``call``.  A ``member``
    or a plain ``ref`` answers ``find_references``, which reports the
    caller of each row, thus a NULL there is the same hole in a different
    tool.

    The AST walk itself does not change.  Its docstring records an earlier
    regression from a change to those pop conditions, and a repair after
    the fact cannot cause one.
    """
    config_hash = ctx["config_hash"]

    # ``idx_refs_site`` covers ``from_usr`` (a macro that defines several
    # functions on one line gives each a call at one place).  A gap row and
    # its already-resolved twin can therefore both exist, and writing the
    # caller into the gap row would collide and abort the whole index run.
    # The gap row is the redundant one, thus it goes.  The twin is the row
    # of the same site: the column and the slot match too, thus a gap row
    # of another slot or of another call on the line stays (an earlier key
    # had no slot, and this DELETE then removed a slot of a table).
    conn.execute(
        f"""DELETE FROM refs
            WHERE config_hash = ? AND from_usr IS NULL
              AND EXISTS (
                  SELECT 1 FROM refs other
                  WHERE other.config_hash = refs.config_hash
                    AND other.to_usr     = refs.to_usr
                    AND other.from_file  = refs.from_file
                    AND other.from_line  = refs.from_line
                    AND other.from_col   = refs.from_col
                    AND other.ref_kind   = refs.ref_kind
                    AND ifnull(other.slot_index, -1) = ifnull(refs.slot_index, -1)
                    AND other.from_usr   = ({_ENCLOSING_CALLABLE_SQL}))""",
        (config_hash,),
    )

    # No ``OR IGNORE``: the DELETE above removed each row that this write
    # could collide with.  Two gap rows of one site cannot exist, because
    # the index reads two NULL callers as one value.  An earlier key read
    # them as two, and the clause then skipped the second write.
    #
    # The WHERE repeats the subquery so that a row with no enclosing
    # callable is not "updated" to the NULL it already holds.  Without it
    # ``rowcount`` would report every gap as repaired.
    cur = conn.execute(
        f"""UPDATE refs SET from_usr = ({_ENCLOSING_CALLABLE_SQL})
            WHERE config_hash = ? AND from_usr IS NULL
              AND ({_ENCLOSING_CALLABLE_SQL}) IS NOT NULL""",
        (config_hash,),
    )
    conn.commit()
    if cur.rowcount:
        log.info("Repaired the caller of %d reference(s)", cur.rowcount)


def _step_pagerank_hotspot(conn: sqlite3.Connection, ctx: dict) -> None:
    """Compute PageRank scores and build the hotspot cache from the call graph.

    Runs after every step that writes call edges (slot edges, caller repair)
    to see the complete call graph.
    Two outputs are computed sequentially from the same call-graph data:
    PageRank scores (centrality) and the pre-aggregated hotspot cache
    (caller counts for instant ``find_hotspots`` queries).

    The step computes the two in each run, not only with ``--force``: the
    call graph of an incremental run changes too (see the two builders).
    """
    config_hash = ctx["config_hash"]
    _build_pagerank(conn, config_hash)
    conn.commit()
    _build_hotspot_cache(conn, config_hash, db_dir=ctx.get("db_dir"))
    conn.commit()


class IndexIntegrityError(Exception):
    """The finished index contradicts itself.

    Deliberately outside :data:`SAFE_EXCEPT`, so the post-process loop cannot
    swallow it as "a step failed, carry on".  An index that disagrees with
    itself answers queries wrongly, and a wrong answer is worse than a
    missing one — the run must fail and say why.
    """


_FTS_TABLES = ("symbols_fts", "files_fts", "macros_fts")


def fts_inconsistencies(conn: sqlite3.Connection) -> list[str]:
    """Public alias — a run over several builds does this check one time, after the last build."""
    return _fts_inconsistencies(conn)


def full_text_is_damaged(conn: sqlite3.Connection) -> bool:
    """Say if the full-text index of an earlier run is damaged, and log it.

    The caller asks before the first write of the run and drops the triggers
    then, thus the run makes the index again.  WHY before the first write: a
    trigger that writes into a damaged table raises "database disk image is
    malformed", and each run stopped there.
    """
    problems = _fts_inconsistencies(conn)
    if problems:
        log.warning("The full-text index is damaged, and this run makes it again: %s", "; ".join(problems))
    return bool(problems)


def _fts_inconsistencies(conn: sqlite3.Connection) -> list[str]:
    """Return a message per FTS index that disagrees with its content table.

    WHY ``rank`` is passed as 1: these are external-content FTS5 tables, and
    the plain ``integrity-check`` command only validates the index's internal
    structure.  Measured against a deliberately broken index — a row deleted
    from ``symbols`` with the ``symbols_ad`` trigger dropped, leaving a
    dangling FTS entry that ``MATCH`` still finds — the bare form and
    ``rank = 0`` both reported "ok".  Only ``rank = 1``, which compares the
    index against the content table, detected it.  A check that cannot see
    the failure it exists for is worse than no check: it grants confidence.
    """
    problems: list[str] = []
    for table in _FTS_TABLES:
        try:
            conn.execute(
                f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)"  # noqa: S608
            )
        except sqlite3.OperationalError as exc:
            # No such table — the FTS index was never created in this DB.
            #
            # This catch is DELIBERATELY wider than that one case.
            # OperationalError is a subtype of DatabaseError and this except
            # comes first, so a locked database or a disk error also lands
            # here and reaches log.debug alone.  A narrower catch would need
            # to read the message text, which is not a stable interface.  The
            # cost is one silent skip; the check runs again on the next run.
            log.debug("FTS integrity check skipped for %s: %s", table, exc)
        except sqlite3.DatabaseError as exc:
            problems.append(f"{table} disagrees with its content table: {exc}")
    return problems


def _step_verify_integrity(conn: sqlite3.Connection, ctx: dict) -> None:
    """Fail the run when the finished index contradicts itself.

    Two checks, both cheap enough to always run:

    - ``PRAGMA foreign_key_check`` — a row pointing at a parent that no
      longer exists.  This is what a cleanup path that missed a table looks
      like from the outside, which is the defect class this whole series of
      changes was about.
    - FTS index versus content table.  A dangling FTS entry makes a deleted
      symbol searchable, so ``search_code`` reports code that is not there.

    Placed BEFORE ``finalize_manifest`` on purpose: raising here means the
    build is never stamped ``"full"``.  For a new ``config_hash`` it keeps the
    ``"indexing"`` marker, so ``get_active_config`` hides it and readers stay
    on the last complete build instead of being served a broken one.  It also
    runs before ``cleanup_old``, so the previous build survives for
    comparison.

    WHAT THIS DOES NOT CATCH: both checks test whether the index agrees with
    ITSELF, not whether it agrees with the source.  An index can be perfectly
    self-consistent and still be missing data.  Measured: on the ESP32 project, a
    coverage purge that deleted 145 files and 6698 symbols — the entire C++
    standard library — passed both checks, because the deletes were clean and
    fired the FTS triggers.  Completeness against the sources is a different
    question, answered by the manifest and by the per-file hashes, not here.

    TWO CONSEQUENCES OF THE DB-WIDE SCOPE, both deliberate and both a cost:

    - ``PRAGMA foreign_key_check`` reads the WHOLE database, not the current
      config_hash.  The pragma takes a table name at most, so it cannot be
      scoped to one build.  On a multi-build project a violation left by
      ANOTHER build therefore fails a build that is itself correct.  The
      error message says so; real scoping is an open question, not something
      this function can do.
    - When this raises, the pipeline stops here, so ``finalize_manifest`` is
      skipped — which is the intent — but ``cleanup_old`` and
      ``wal_checkpoint`` are skipped too.  The WAL stays without a
      checkpoint.  The schema version is set anyway: ``open_db`` at the
      start of the run stamps it.
    """
    problems: list[str] = []

    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        # Row shape: (child table, child rowid, parent table, fkid).
        preview = "; ".join(
            f"{r[0]} rowid={r[1]} -> missing {r[2]}" for r in violations[:5]
        )
        if len(violations) > 5:
            preview += f"; … (+{len(violations) - 5} more)"
        problems.append(f"{len(violations)} foreign key violation(s): {preview}")

    # The check reads the full-text tables of all builds.  A run over several
    # builds does it one time, after the last one (cli._index._run_multi).
    # Damage from before the run is repaired by now (full_text_is_damaged),
    # thus a problem here is a defect of this run.
    if not ctx.get("defer_fts_check"):
        problems.extend(_fts_inconsistencies(conn))

    if problems:
        for p in problems:
            log.error("Index integrity: %s", p)
        raise IndexIntegrityError(
            f"index verification failed for config_hash="
            f"{ctx['config_hash'][:12]}: " + "; ".join(problems)
            + " (the foreign-key check reads the whole database, so the "
            "violation can belong to a different build of this project)"
        )


def _step_finalize_manifest(conn: sqlite3.Connection, ctx: dict) -> None:
    """Stamp the build config with manifest verification status.

    The ``manifest_verification`` field records how complete the index is:

    - ``"full"`` — manifest.json exists and no critical steps failed;
      all data (symbols, embeddings, FTS) is consistent.
    - ``"partial"`` — manifest exists but the embeddings are not complete
      (``EmbeddingsIncomplete``, or another error of that step).  The
      symbols, the references and the header tracking are complete.  A
      failed FTS rebuild stops the run, thus it never gets this stamp.
    - ``"none"`` — no manifest.json was written (e.g. build system
      detection failed); the index cannot support incremental updates.
    """
    from .manifest import _manifest_path

    manifest_path = _manifest_path(ctx["db_dir"], ctx["config_hash"])
    manifest_verification: str
    if manifest_path.exists():
        failed = ctx.get("failed_critical", set())
        manifest_verification = "partial" if failed else "full"
    else:
        manifest_verification = "none"
    with transaction(conn):
        upsert_build_config(
            conn, ctx["config_hash"], ctx["project_id"],
            str(ctx["compile_commands"]),
            # None for both after a checkout that the run did not build:
            # the recorded tree stays (`runner.run`, `record_git`).
            description=ctx["git_description"],
            git_head=ctx["git_head"],
            manifest_verification=manifest_verification,
            analyze_vendor=int(ctx["analyze_vendor"]),
            variant=ctx.get("variant", ""),
            image=ctx.get("image", ""),
            board=ctx.get("board", ""),
            # The only place that stamps the row format.  This runs after the
            # last translation unit, thus the stored text now carries the
            # meaning this version writes.  `runner.run` must not stamp it:
            # that write happens before any unit is read, and a run that
            # failed would leave the new format over the old rows.
            #
            # WARNING: this stamps at the end of EVERY run, and a run that
            # rewrote no row reaches it too.  Nothing here can tell the two
            # apart, thus a bump of CURRENT_ROW_FORMAT alone would be stamped
            # over the old text and the staleness check would go quiet for
            # good.  `ROW_FORMAT_PAIRED_WITH` carries that rule, and a test
            # holds the two versions together.
            row_format=CURRENT_ROW_FORMAT,
        )


def _cleanup_old_for_pair(
    conn: sqlite3.Connection,
    project_id: str,
    db_dir: Path,
    variant: str,
    image: str,
    keep_hash: str,
) -> list[str]:
    """Delete older builds of one ``(variant, image)`` pair, keeping *keep_hash*.

    Returns the list of deleted ``config_hash`` values.  Also removes the
    debug artifacts ``<db_dir>/compile_commands.<hash>.json``
    so no orphaned files survive retention.
    """
    old_rows = conn.execute(
        """SELECT config_hash FROM build_configs
           WHERE project_id = ? AND variant = ? AND image = ? AND config_hash != ?
           ORDER BY created_at DESC, rowid DESC""",
        (project_id, variant, image, keep_hash),
    ).fetchall()
    return _delete_builds(conn, db_dir, [row["config_hash"] for row in old_rows])


def _delete_builds(conn: sqlite3.Connection, db_dir: Path, hashes: list[str]) -> list[str]:
    """Delete the rows and the on-disk artifacts of each build in *hashes*.

    Returns *hashes*.  One transaction for each build, as the retention of
    one pair does.
    """
    deleted: list[str] = []
    for old_ch in hashes:
        with transaction(conn):
            delete_build_data(conn, old_ch)
        deleted.append(old_ch)

    # Both on-disk artifacts of a retired build go with its rows.  The
    # manifest used to be left behind: nothing reads an abandoned build's
    # manifest since the reuse tier was removed, so it was pure accumulation —
    # one file per dialect change, 52 MB of it on the Mbed project, for the life of
    # the project.  It also made load(db_dir) ambiguous, since that form picks
    # the most recently modified manifest in the directory.
    # The state file of the linker script pass describes the rows of one
    # build too, and nothing reads it once that build is gone.
    from ._linker_pass import state_path
    from .manifest import _manifest_path

    # db_dir is the database directory of the project, where
    # `manifest.compute_config_hash` writes the artifact.  It holds the
    # project id already, and `db_dir / project_id` named a directory that
    # the writer used by mistake.
    for old_ch in deleted:
        for artifact in (
            _manifest_path(db_dir, old_ch),
            db_dir / f"compile_commands.{old_ch}.json",
            state_path(db_dir, old_ch),
        ):
            try:
                artifact.unlink(missing_ok=True)
            except OSError as exc:
                log.debug("could not remove %s: %s", artifact.name, exc)
    return deleted


def cleanup_old_builds_multi(
    conn: sqlite3.Connection,
    project_id: str,
    db_dir: Path,
    touched_pairs: list[tuple[str, str]],
) -> int:
    """Run per-``(variant, image)`` retention after a multi-build run.

    Keeps the newest ``config_hash`` per touched ``(variant, image)`` pair and
    deletes older builds of those pairs ONLY.  Builds of untouched pairs are
    left alone — a narrowed ``--variant`` run must not delete other variants.

    Returns the number of deleted builds.
    """
    if PidFile.is_active_other(db_dir / "reindex.pause"):
        return 0
    deleted = 0
    for variant, image in dict.fromkeys(touched_pairs):
        row = conn.execute(
            """SELECT config_hash FROM build_configs
               WHERE project_id = ? AND variant = ? AND image = ?
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (project_id, variant, image),
        ).fetchone()
        if row is None:
            continue
        deleted += len(
            _cleanup_old_for_pair(conn, project_id, db_dir, variant, image, row["config_hash"])
        )
    return deleted


def cleanup_retired_builds(
    conn: sqlite3.Connection,
    project_id: str,
    db_dir: Path,
    variants: set[str],
    built: set[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Delete the builds of each ``(variant, image)`` that the project no longer makes.

    Call this only after a run over the WHOLE set of builds of the project,
    never after a run that ``--variant`` or ``--image`` narrowed: such a run
    does not know the other builds.

    *variants* is the set of the run, ``{""}`` for a project without
    variants.  *built* is the pairs that this run built and indexed.  A pair
    is retired when its variant is not in *variants* (the config or
    platformio.ini dropped it, or the project changed between one build and
    variants), or when its variant built in this run and that build made no
    such image (a sysbuild that stopped making ``app_alt``).  A
    variant of the set whose build failed in this run keeps its builds: the
    failure says nothing about the images that it makes.

    WHY: ``resolve_build`` reads the variants of the index, thus a retired
    variant stayed queryable with old data, and a project that went from
    two environments to one could not reach its new build without
    ``variant``.  Returns the retired pairs.
    """
    if PidFile.is_active_other(db_dir / "reindex.pause"):
        return []
    built_variants = {variant for variant, _ in built}
    retired: list[tuple[str, str]] = []
    for row in conn.execute(
        "SELECT DISTINCT variant, image FROM build_configs WHERE project_id = ? ORDER BY variant, image",
        (project_id,),
    ).fetchall():
        pair = (row["variant"] or "", row["image"] or "")
        if pair[0] not in variants or (pair[0] in built_variants and pair not in built):
            retired.append(pair)
    for variant, image in retired:
        hashes = conn.execute(
            "SELECT config_hash FROM build_configs WHERE project_id = ? AND variant = ? AND image = ?",
            (project_id, variant, image),
        ).fetchall()
        _delete_builds(conn, db_dir, [row["config_hash"] for row in hashes])
    return retired


def _step_cleanup_old_builds(conn: sqlite3.Connection, ctx: dict) -> None:
    """Delete older builds of the current ``(variant, image)`` pair.

    Each reindex of the same (variant, image) produces a new ``config_hash`` —
    the old hash's data is deleted to reclaim disk space.  Retention is scoped
    to the pair: builds of OTHER variants/images are preserved (multi-build).

    The reindex-pause guard prevents deletion when ANOTHER process paused a
    background reindex mid-stream: that process's data is still the active
    index.  It must test ``is_active_other``, not ``is_active`` — ``fw-context
    index`` writes ``reindex.pause`` with its own PID for the whole run, so
    the plain liveness check is always true here and retention never ran at
    all: every reindex left its predecessor's build in the database forever.
    """
    config_hash = ctx["config_hash"]
    project_id = ctx["project_id"]
    db_dir = ctx["db_dir"]
    variant = ctx.get("variant", "")
    image = ctx.get("image", "")

    if PidFile.is_active_other(db_dir / "reindex.pause"):
        return

    _cleanup_old_for_pair(conn, project_id, db_dir, variant, image, config_hash)


def _step_wal_checkpoint(conn: sqlite3.Connection, ctx: dict) -> None:
    """Run a passive WAL checkpoint and stamp the schema version.

    SQLite WAL (Write-Ahead Log) accumulates changes during indexing.
    Without a checkpoint, the WAL file grows without bound — every
    ``INSERT/UPDATE/DELETE`` appends to it.  PASSIVE mode merges WAL
    pages into the main database file without blocking concurrent
    readers, so the server can serve queries during checkpoint.

    The ``user_version`` pragma stamps the schema version into the
    database header so the startup code can detect schema mismatches
    (stale indexes from older fw-context versions) and trigger a
    reindex automatically.
    """
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except SAFE_EXCEPT as e:
        if is_fatal(e):
            raise
        pass
    conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")


# ── Pipeline definition ─────────────────────────────────────────────

# Each entry: (step_name, step_fn, condition | None)
# condition(ctx) → bool — when None, the step always runs.
#
# Ordering constraints (why steps are in this exact order):
#  • purge_missing MUST run before fts5 — FTS must not index ghost symbols.
#  • coverage_purge MUST run after manifest — it needs the current header
#    lists to know which files the build still includes.  It runs after fts5
#    rather than before, which is safe: its deletes fire the symbols_ad /
#    files_ad / macros_ad triggers, so the FTS indexes follow.
#  • fts5 MUST run before embeddings and llm_analysis — both query FTS.
#  • is_project MUST run before embeddings — embedding source selection
#    depends on project/vendor classification.
#  • llm_analysis MUST run before embeddings — the embedding content hash
#    includes the LLM summary, so summaries must exist before embeddings are
#    hashed.  Otherwise the first run stores a hash without summaries, the
#    analysis step fills them, and the NEXT run re-embeds every analyzed
#    symbol (a spurious full re-embed on every run that follows analysis).
#  • slot_edges and repair_from_usr MUST run before pagerank_hotspot —
#    PageRank needs the complete call graph.
#  • verify_integrity MUST run before finalize_manifest and cleanup_old.
#    Before finalize so a failing index is never stamped "full"; before
#    cleanup so the previous build is still there to fall back on.
#  • cleanup_old runs LAST with data mutation — it deletes old-build tables
#    that earlier steps might reference.
#  • wal_checkpoint runs LAST — flushes all accumulated changes to disk.
def _step_reconcile_generated(conn: sqlite3.Connection, ctx: dict) -> None:
    """Make ``files.generated`` agree with THIS run's build_dir_patterns.

    upsert_file() takes MAX so that the one caller who knows the patterns
    cannot be overwritten by the four who do not.  That is right inside a
    run and wrong across two: a row can only gain the flag, never lose it.

    Its docstring used to say the case could not arise, because a change to
    build_dir_patterns mints a new config_hash.  Measured, that is false:
    narrowing PlatformIO from ``.pio/`` to ``.pio/build/`` left the
    config_hash of the ESP32 project and of the STM32 project byte for byte identical, because the
    path pass drops in-project paths anyway.  57 rows would have kept a flag
    the manifest no longer gives them, and the structural check that compares
    the two would fail on every existing index until a --force.

    So the run reconciles instead of hoping.  This is the authoritative
    write: the patterns of the run decide, in both directions, and the step
    is idempotent.  It runs after the manifest is written, so the two
    describe the same boundary.
    """
    build_dir_patterns = ctx.get("build_dir_patterns")
    config_hash = ctx["config_hash"]

    rows = conn.execute(
        "SELECT path, generated FROM files WHERE config_hash = ?", (config_hash,)
    ).fetchall()

    to_set: list[str] = []
    to_clear: list[str] = []
    for row in rows:
        want = _is_generated_header(row["path"], build_dir_patterns)
        if want and not row["generated"]:
            to_set.append(row["path"])
        elif not want and row["generated"]:
            to_clear.append(row["path"])

    for value, paths in ((1, to_set), (0, to_clear)):
        for batch in chunked(paths):
            placeholders = ",".join("?" * len(batch))
            conn.execute(
                f"UPDATE files SET generated = ? "  # noqa: S608 — placeholders only
                f"WHERE config_hash = ? AND path IN ({placeholders})",
                (value, config_hash, *batch),
            )
    if to_set or to_clear:
        conn.commit()
        log.info(
            "files.generated reconciled: %d set, %d cleared",
            len(to_set), len(to_clear),
        )


_STEPS: list[tuple[str, Callable[..., None], Callable[..., bool] | None]] = [
    ("purge_missing",    _step_purge_missing_files, None),
    ("fts5",             _step_rebuild_fts,       None),
    ("orphans",          _step_orphan_cleanup,     None),
    ("is_project",       _step_align_is_project,   None),
    ("manifest",         _step_update_manifest,    None),
    ("generated_flag",   _step_reconcile_generated, None),
    ("coverage_purge",   _step_purge_files_outside_build, None),
    ("macros",           _step_expand_macros,      lambda c: c["units"] and _needs_macros(c)),
    ("internal_usrs",    _step_internal_usrs,       lambda c: c["index_refs"]),
    ("slot_edges",       _step_resolve_slots,       lambda c: c["index_refs"]),
    ("llm_analysis",     _step_llm_analysis,       lambda c: c["analyze_symbols"] and c["llm_config"] is not None and c["llm_config"].enabled),
    ("embeddings",       _step_build_embeddings,   lambda c: c["index_embeddings"] and c["llm_config"] is not None and c["llm_config"].enabled),
    ("repair_from_usr",  _step_repair_from_usr,    lambda c: c["index_refs"]),
    ("pagerank_hotspot", _step_pagerank_hotspot,   lambda c: c["index_refs"]),
    ("verify_integrity", _step_verify_integrity,   None),
    ("finalize_manifest", _step_finalize_manifest,  None),
    ("cleanup_old",      _step_cleanup_old_builds,  None),
    ("wal_checkpoint",   _step_wal_checkpoint,      None),
]


def _run_postprocess(
    conn,
    config_hash: str,
    project_root: Path,
    db_dir: Path,
    units: list,
    tu_headers: dict[int, list[dict]],
    manifest: dict | None,
    compile_commands: Path,
    updated: int,
    build_dir_patterns: list[str] | None,
    vendor_patterns: list[str],
    project_patterns_list: list[str],
    project_id: str,
    git_description: str | None,
    *,
    git_head: str | None = None,
    asm_paths: set[str] | None = None,
    asm_failed: int = 0,
    index_refs: bool,
    index_embeddings: bool,
    analyze_symbols: bool,
    analyze_vendor: bool,
    llm_config=None,
    cache_server_config=None,
    force: bool = False,
    force_llm_since: str | None = None,
    context_choice: ContextChoice | None = None,
    purge_max_missing_percent: int = 20,
    variant: str = "",
    image: str = "",
    board: str = "",
    scope: list[str] | None = None,
    defer_fts_check: bool = False,
    defer_cleanup: bool = False,
    header_hash_cache: dict[str, str] | None = None,
    reparsed_tus: Mapping[int, str] | None = None,
    fatal_listings: Collection[int] = (),
    transient_defines: Collection[str],
    pending_run: bool = False,
    flags_hashes: list[str] | None = None,
    odr_pending: frozenset[str] = frozenset(),
    failed_units: frozenset[str] = frozenset(),
) -> PostprocessOutcome:
    """Run all post-processing phases via a data-driven pipeline, and return what the runner needs of it.

    Each step in ``_STEPS`` is executed in order.  Conditional steps
    are skipped when their guard returns ``False``.

    **Error classification:**
    - *Fatal* (``fts5``): the error stops the run.  WHY: a text search of
      the build then misses each symbol, and the integrity check that
      follows does not see a full-text table that the failure left out.
    - *Critical* (``embeddings``): the error is logged, the other steps
      continue, and ``finalize_manifest`` stamps the build ``"partial"``.
      The status tools then tell the user that the search by meaning can
      miss symbols.
    - *Non-critical*: the error is logged at WARNING level, and the stamp
      does not change.

    The outcome (:class:`PostprocessOutcome`) holds the steps that failed
    and the units to which the macros step had no answer.  WHY: the runner
    keeps the marker of the run (``_run_marker``) when the ``macros`` step
    failed, and writes the units into it when a unit gave no answer.  That
    step runs only on a signal (``_needs_macros``), and the next run, which
    parses nothing, had no signal: the values of the macros stayed empty,
    or stayed ``no_answer``, also after the cause went away.
    """
    ctx = {
        "config_hash": config_hash,
        "project_root": project_root,
        "db_dir": db_dir,
        "units": units,
        "asm_paths": asm_paths or set(),
        # The count of the assembly units that gave no paths in this run.
        "asm_failed": asm_failed,
        "tu_headers": tu_headers,
        "manifest": manifest,
        "compile_commands": compile_commands,
        "updated": updated,
        "build_dir_patterns": build_dir_patterns,
        "transient_defines": transient_defines,
        "vendor_patterns": vendor_patterns,
        "project_patterns_list": project_patterns_list,
        "project_id": project_id,
        "git_description": git_description,
        "git_head": git_head,
        "index_refs": index_refs,
        "index_embeddings": index_embeddings,
        "analyze_symbols": analyze_symbols,
        "analyze_vendor": analyze_vendor,
        "llm_config": llm_config,
        "cache_server_config": cache_server_config,
        "force": force,
        "force_llm_since": force_llm_since,
        "context_choice": context_choice,
        "purge_max_missing_percent": purge_max_missing_percent,
        "variant": variant,
        "image": image,
        "board": board,
        "scope": scope,
        "defer_fts_check": defer_fts_check,
        "defer_cleanup": defer_cleanup,
        # Header hashes already computed by the runner's staleness pre-pass —
        # reused by the mtime refresh so no project header is read twice.
        "header_hash_cache": header_hash_cache,
        # TUs re-parsed in this run — only they may refresh their manifest entry.
        "reparsed_tus": reparsed_tus,
        # The re-parsed listings whose parse stopped at a fatal error.
        "fatal_listings": fatal_listings,
        # An earlier run of this build stopped after it stored rows.
        "pending_run": pending_run,
        # The flags hash of each unit, as the decision of the run computed it.
        "flags_hashes": flags_hashes,
        # The units whose rows do not follow the places of the C++ types
        # (``odr_pending_units``): the next run must parse them.
        "odr_pending": odr_pending,
        # The units whose parse or store failed in this run: they keep the
        # rows of their last parse, and the next run must parse them.
        "failed_units": failed_units,
    }

    defer_skip: set[str] = set()
    if defer_cleanup:
        defer_skip.add("cleanup_old")

    # In the context before the loop: `finalize_manifest` is a step of the
    # loop, and it reads the set to stamp "partial".  The set was copied in
    # after the loop, thus the stamp saw it empty and wrote "full" also
    # after failed embeddings.
    failed_critical: set[str] = set()
    ctx["failed_critical"] = failed_critical
    failed_steps: set[str] = set()
    critical_steps = {"embeddings"}
    # A failed full-text index stops the run: each text search of the build
    # then misses, and the integrity check does not see a table that the
    # failure left out.  The run that stops leaves the marker of a failed
    # run, which names the error and the command.
    fatal_steps = {"fts5"}

    for step_name, step_fn, guard in _STEPS:
        if step_name in defer_skip:
            continue
        if guard is not None and not guard(ctx):
            continue
        t0 = time.monotonic()
        try:
            step_fn(conn, ctx)
            elapsed = time.monotonic() - t0
            log.info("Post-process: %s (%.1fs)", step_name, elapsed)
        except SAFE_EXCEPT as e:
            if is_fatal(e) or step_name in fatal_steps:
                raise
            failed_steps.add(step_name)
            if step_name in critical_steps:
                failed_critical.add(step_name)
                log.error("Postprocess CRITICAL step %s failed: %s", step_name, e)
            else:
                log.warning("Postprocess step %s failed: %s", step_name, e)

    # The stash of the re-parsed symbols serves the embedding step of this
    # run only, also when the step did not run (no embeddings) or failed.
    # A run that stops before this point leaves the stash, and the next run
    # empties it at its start (runner.run).  For the same reason a lock
    # timeout here does not fail a run whose steps are done: the rows stay
    # for the next run to remove.
    try:
        with write_lock(db_dir, timeout=30.0), transaction(conn):
            clear_embedding_stash(conn)
    except WriteLockTimeout as e:
        log.warning("The embedding stash stays until the next index run: %s", e)
    return PostprocessOutcome(frozenset(failed_steps), tuple(ctx.get("macros_no_answer", ())))

