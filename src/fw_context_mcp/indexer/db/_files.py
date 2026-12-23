"""File-record storage layer for fw-context-mcp index.

File tracking
─────────────
Every translation unit and header seen by libclang has a row in the
``files`` table, keyed on ``(config_hash, path)``.  The table stores:

  • ``language`` — ``"c"`` or ``"cpp"``, set during compilation-database
    parsing.  Determines which parser flags libclang uses on re-parse.
  • ``mtime`` — the time of the file when the index read it.  The
    staleness checks of the query side skip the hash of a file whose time
    is the stored one.  The index run does not read it.
  • ``content_hash`` — no longer written or read.  It held a hash of the
    source, the flags and the manifest entry, for a decision that the
    manifest entry now makes.  The column stays, so that the schema does
    not change.
  • ``source_hash`` — SHA-256 of the raw source file (without flags).
    The staleness checks of the query side compare it with the file.
  • ``flags_hash`` — SHA-256 of normalized compiler flags of the last
    listing of the file that the index read.  Nothing decides by it: the
    manifest holds one flags hash for each listing.

Content storage
───────────────
The ``content`` column holds ifdef-filtered file text — only code that
actually compiles for the active build config.  Inactive ``#ifdef``
branches are replaced with blank lines to preserve line numbers.  This
is the source of truth for ``search_content`` and the ``files_fts``
FTS5 index.  Content is loaded lazily during indexing and is not
updated on every re-parse of a symbol-only change.

is_project marking
──────────────────
Each file row carries an ``is_project`` flag (0 or 1).  Project files
are those under user-defined project paths (``src/``, ``lib/``,
``app/``, ``include/`` by default) or custom paths from
``config.toml``.  Vendor/SDK paths (e.g. ``mbed-os/``, ``zephyr/``,
``.pio/``) are marked ``is_project=0``.  This flag propagates to the
``symbols.is_project`` column during symbol insertion and enables the
``project_only`` filter in all search, callgraph, and maintenance tools.

Deletion order on file purge
─────────────────────────────
When a source file is removed from the project, all index records
must be cleaned across 8+ tables.  The order is not arbitrary:

  1. **Inheritance/overrides** — deleted first because they reference
     USRs that will be removed.
  2. **Dangling incoming refs** — edges from surviving files that
     pointed at USRs in the purged file.  Cleaned before those USRs
     disappear, using the collected USR list.
  3. **Vector embeddings** — vec_symbols rows referencing symbol IDs.
  4. **Macros** — macros for the file (FTS triggers clean the index).
  5. **Symbols** — the core symbol rows (FTS triggers clean the index).
  6. **References and slot facts** — use file_path, not USR, so they
     are cleaned last (the USRs they referenced are already gone).
  7. **File record** — the ``files`` row itself, deleted last so all
     ``file_id`` foreign-key references are already cleared.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import NamedTuple

from ...utils import escape_like as _escape_like
from ._chunking import chunked

__all__ = [
    "EMPTY_FILE_HASH",
    "TEXT_IS_MISSING_SQL",
    "FileHashRecord",
    "delete_orphan_files",
    "delete_symbols_for_file",
    "get_file_hashes",
    "get_file_map",
    "get_file_map_kind",
    "get_file_mtime_indexed",
    "get_file_mtimes",
    "purge_file_records",
    "purge_missing_files_batch",
    "upsert_file",
]


def upsert_file(
    conn: sqlite3.Connection,
    config_hash: str,
    path: str,
    language: str,
    generated: bool = False,
    mtime: float = 0.0,
    source_hash: str = "",
    flags_hash: str = "",
) -> int:
    """Insert or update a file record, returning its row id.

    ``generated`` is converted from ``bool`` to ``int`` (0/1) for storage.
    ``language`` must be ``"c"`` or ``"cpp"``.

    Uses ``ON CONFLICT`` so re-indexing the same ``(config_hash, path)``
    updates language and mtime without duplication.

    ``generated`` takes MAX for two reasons, one in each direction.

    It could not be RAISED at all: the column was written on INSERT and the
    ON CONFLICT clause never mentioned it, so a row that another caller
    created first kept 0 whatever a later caller knew.  Five callers reach
    this function and only one of them has the build-output patterns; the
    other four pass the default False.  Measured on the ESP32 project once the
    column was first filled: the manifest said 56 generated headers and the
    database said 49, and the seven that differed were exactly the rows some
    other caller had inserted first.

    It must not be CLEARED either, which is what a plain
    ``generated=excluded.generated`` would do the moment one of those four
    callers touched the row again.  ``generated`` is a property of the PATH,
    not of one caller's knowledge.  Same rule, and the same reason, as
    merge_header_records() in manifest.py.

    MAX therefore holds WITHIN a run and cannot heal ACROSS two.  An earlier
    version of this text claimed the case could not arise, because a change
    to build_dir_patterns mints a new config_hash.  Measured, that is false:
    narrowing PlatformIO from ``.pio/`` to ``.pio/build/`` left the
    config_hash of the ESP32 project and of the STM32 project identical, because the path pass drops
    in-project paths anyway.  _step_reconcile_generated() is what makes the
    column right again, and it is the authoritative write.

    The two hash columns follow the same rule for the same reason: an
    EMPTY hash never overwrites a stored one.  Four of the five callers pass
    no hashes at all, and reindex_file is one of them — it re-parses one
    translation unit through store_symbols_for_unit() without them, and that
    used to erase source_hash and flags_hash for that row.  source_hash has
    readers: the staleness checks in mcp/shared/stale.py compare it against
    the file to tell a real change from one where git only rewrote the
    mtime.  flags_hash has none.

    That reader is why source_hash may no longer ride on this rule
    alone.  A caller that MOVES mtime and knows the content must also pass
    source_hash, or the row ends with the hash of the old text beside the
    stamp of the new one, and the staleness checks then call the file
    changed for as long as the pair disagrees.  store_symbols_for_unit()
    computes it for exactly that reason.  The rule here stays as it is: it
    protects a caller that knows NOTHING about the content, which is a
    different case.

    Args:
        conn: Open database connection.
        config_hash: Build config hash the file belongs to.
        path: Relative or absolute file path.
        language: ``"c"`` or ``"cpp"`` — set during compilation database parsing.
        generated: Whether the file is auto-generated (default False).
        mtime: Last-modified timestamp (float, seconds since epoch).
        source_hash: SHA-256 hash of the source file content.
        flags_hash: SHA-256 hash of normalized compiler flags for this TU.

    Returns:
        int: The ``files.id`` of the inserted or updated row.
    """
    cur = conn.execute(
        """INSERT INTO files(config_hash, path, language, generated, mtime,
                             source_hash, flags_hash)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(config_hash, path) DO UPDATE SET
               language=excluded.language,
               mtime=excluded.mtime,
               source_hash=CASE WHEN excluded.source_hash = ''
                           THEN files.source_hash ELSE excluded.source_hash END,
               flags_hash=CASE WHEN excluded.flags_hash = ''
                          THEN files.flags_hash ELSE excluded.flags_hash END,
               generated=MAX(files.generated, excluded.generated)
           RETURNING id""",
        (
            config_hash,
            path,
            language,
            int(generated),
            mtime,
            source_hash,
            flags_hash,
        ),
    )
    row = cur.fetchone()
    if row is not None:
        return row[0]
    # Fallback for SQLite < 3.35 without RETURNING support.
    # Use SELECT instead of last_insert_rowid() — the latter returns
    # the rowid of the last INSERT, which is wrong when ON CONFLICT
    # triggered an UPDATE (rowid stays unchanged or is zero).
    #
    # The SELECT fallback is always correct: it asks for the id of the
    # row that now exists at (config_hash, path), regardless of whether
    # it was created by INSERT or matched by ON CONFLICT.
    return conn.execute(
        "SELECT id FROM files WHERE config_hash=? AND path=?",
        (config_hash, path),
    ).fetchone()[0]


def get_file_mtimes(conn: sqlite3.Connection, config_hash: str) -> dict[str, tuple[int, float]]:
    """Return {path: (file_id, mtime)} for all files under config_hash.

    reindex_file and the store of a unit read the ``file_id`` of each row
    from it.  The index run uses :func:`get_file_hashes`, which returns the
    same rows with their hashes.
    """
    rows = conn.execute("SELECT id, path, mtime FROM files WHERE config_hash=?", (config_hash,)).fetchall()
    return {r["path"]: (r["id"], r["mtime"]) for r in rows}


class FileHashRecord(NamedTuple):
    """The ``files`` row of a path: its id, and what the row says about the file."""
    file_id: int
    mtime: float
    source_hash: str
    flags_hash: str


# What a caller may pass where only ``[0]`` (the file_id) is read.
#
# The runner hands get_file_hashes() output — dict[str, FileHashRecord] — to
# helpers annotated dict[str, tuple[int, float]].  It works because
# FileHashRecord is a NamedTuple with file_id at index 0, and mypy did not
# object because those helpers take the dict positionally through several
# layers.  The annotation was a statement about the data that was false.
FileIdLookup = Mapping[str, "tuple[int, float] | FileHashRecord"]

EMPTY_FILE_HASH = hashlib.sha256(b"").hexdigest()

# The condition on a ``files`` row whose text the index does not hold yet.
#
# WHY not ``content = ''`` alone: a file of 0 bytes has no text at all, thus
# its row is complete with an empty content.  With the short condition, one
# such source file in the project made each index run parse each unit, to
# fill a text that does not exist.  The hash tells the two apart: only a file
# of 0 bytes has this one.  A file with bytes and no active line is no case
# of its own: its text is one newline for each line
# (``ops._build_filtered_file_content``).
TEXT_IS_MISSING_SQL = f"content = '' AND source_hash != '{EMPTY_FILE_HASH}'"


def get_file_hashes(conn: sqlite3.Connection, config_hash: str) -> dict[str, FileHashRecord]:
    """Return ``{path: FileHashRecord}`` for every ``files`` row of the build.

    The runner reads which paths have a row (an unchanged unit needs one)
    and the ``file_id`` of each.  Whether a unit changed is decided from
    ``manifest.json``, by hashes.
    """
    rows = conn.execute(
        """SELECT id, path, mtime, source_hash, flags_hash
           FROM files WHERE config_hash=?""",
        (config_hash,),
    ).fetchall()
    return {
        r["path"]: FileHashRecord(
            r["id"],
            r["mtime"],
            r["source_hash"],
            r["flags_hash"],
        )
        for r in rows
    }


def delete_symbols_for_file(conn: sqlite3.Connection, file_id: int) -> None:
    """Delete all symbols for a file (FTS ad trigger cleans up FTS index)."""
    conn.execute("DELETE FROM symbols WHERE file_id=?", (file_id,))



def delete_orphan_files(
    conn: sqlite3.Connection,
    config_hash: str,
    project_root: Path | None = None,
) -> int:
    """Delete file records that have no symbols, no macros, and no ifdef-filtered
    content for *config_hash*.

    Only deletes truly empty file entries — files with filled ``content``
    are preserved even when they have no symbols (forward-declaration
    headers are still useful for ``search_content``).

    A row whose FILE is genuinely empty on disk is NOT such an entry, and it
    is kept.  Zephyr compiles ``misc/empty_file.c`` — a 0-byte placeholder —
    three times per build, and a 0-byte source yields no symbols, no macros
    and no content, so it matched all three conditions.  Its row went away
    on every run, an unchanged translation unit needs a row, and the
    next run parsed it again: measured on the Zephyr project, all 9 builds
    reported "3 updated" for ever and never reached "0 updated".

    *project_root* resolves a relative stored path.  Without it a relative
    path cannot be checked, and the row is deleted as before — the callers
    that have a root pass it.

    Called after indexing or reindex to clean up stale entries from
    removed source files.  Returns the number of rows deleted.
    """
    candidates = conn.execute(
        """SELECT id, path FROM files WHERE config_hash = ?
           AND id NOT IN (SELECT DISTINCT file_id FROM symbols WHERE config_hash = ?)
           AND id NOT IN (SELECT DISTINCT file_id FROM macros WHERE config_hash = ?)
           AND content = ''""",
        (config_hash, config_hash, config_hash),
    ).fetchall()
    if not candidates:
        return 0
    from ._type_places import file_ids_with_places

    # A file that holds the definition of a type with a merge key (also a C
    # tag) is no orphan, also with no symbol: all its rows can lose to the
    # rows of an other copy of the header (``ON CONFLICT(usr)``), and the
    # merge of the build needs the place (``_type_places.py``).
    with_places = file_ids_with_places(conn, config_hash)
    doomed: list[int] = []
    for row in candidates:
        if row["id"] in with_places:
            continue
        p = Path(row["path"])
        if not p.is_absolute():
            if project_root is None:
                doomed.append(row["id"])
                continue
            p = project_root / p
        try:
            # A file that is gone, or that has text this index did not
            # capture, is a stale row.  A file that really is 0 bytes is not.
            if p.stat().st_size != 0:
                doomed.append(row["id"])
        except OSError:
            doomed.append(row["id"])

    deleted = 0
    for batch in chunked(doomed):
        placeholders = ",".join("?" * len(batch))
        cur = conn.execute(
            f"DELETE FROM files WHERE id IN ({placeholders})",  # noqa: S608 — placeholders only
            batch,
        )
        deleted += cur.rowcount
    return deleted


def get_file_mtime_indexed(conn: sqlite3.Connection, config_hash: str, path: str) -> float | None:
    """Return the stored mtime for a file, or None if not in the index."""
    row = conn.execute(
        "SELECT mtime FROM files WHERE config_hash=? AND path=?",
        (config_hash, path),
    ).fetchone()
    return row["mtime"] if row else None


def get_file_map(
    conn: sqlite3.Connection,
    config_hash: str,
    file_path: str,
    signatures: bool = False,
    max_per_kind: int = 30,
) -> dict:
    """Return all symbols in a file grouped by kind — fast structural overview.

    *file_path* is relative to the project root (e.g. ``src/net_msg.cpp``),
    matching the ``symbols.file_path`` column.  Exact match first, then
    LIKE-based path match so both ``src/main.cpp`` and ``main.cpp`` work.

    *signatures* adds full signatures (off by default to keep output compact).
    *max_per_kind* limits items per kind; the ``count`` field always shows the
    real total.  Set to 0 for no limit.

    The order ends at ``usr``: two symbols of one kind can start on one
    line (two variables in one declaration), and ``get_file_map_kind``
    pages the items of one kind in this same order.
    """
    rows = _file_map_rows(conn, config_hash, file_path)
    return _file_map_groups(rows, file_path, signatures, max_per_kind)


def get_file_map_kind(
    conn: sqlite3.Connection,
    config_hash: str,
    file_path: str,
    kind: str,
    *,
    signatures: bool = False,
    limit: int = 30,
    offset: int = 0,
) -> dict:
    """Return one page of the symbols of one *kind* in a file, and their count.

    WHY: ``get_file_map`` shows at most *max_per_kind* items of each kind,
    and a vendor device header can hold thousands of one kind.  The map
    gives the count, and this page gives the items after the first ones.
    The items are flat, enum constants too: a page of one kind needs no
    second grouping.  *limit* 0 gives every item from *offset* on.
    """
    rows = [r for r in _file_map_rows(conn, config_hash, file_path) if r["kind"] == kind]
    end = None if limit == 0 else offset + limit
    return {
        "file": file_path,
        "kind": kind,
        "count": len(rows),
        "items": [_file_map_item(r, signatures) for r in rows[offset:end]],
    }


def _file_map_item(r: sqlite3.Row, signatures: bool) -> dict:
    """One item of a file map: name, qualified name, line, and what applies of the rest."""
    entry: dict = {"name": r["name"], "qualified_name": r["qualified_name"], "line": r["line"]}
    # The SELECT has always read `end_line`, and nothing gave it to the
    # caller.  A map that gives the start and not the end makes the reader
    # open the file to find where a symbol stops.  0 means a declaration,
    # which has no extent, thus the key appears only when it answers.
    if r["end_line"]:
        entry["end_line"] = r["end_line"]
    if signatures and r["signature"]:
        entry["signature"] = r["signature"]
    if r["enum_value"] is not None:
        entry["enum_value"] = r["enum_value"]
    return entry


def _file_map_rows(conn: sqlite3.Connection, config_hash: str, file_path: str) -> list[sqlite3.Row]:
    """The symbol rows of one file, in the order kind, line, usr."""
    rows = conn.execute(
        """SELECT name, qualified_name, kind, line, col, end_line,
                  is_definition, signature, enum_value
           FROM symbols
           WHERE config_hash = ? AND file_path = ?
           ORDER BY kind, line, usr""",
        (config_hash, file_path),
    ).fetchall()

    # Two-phase path matching — the symbols table stores the relative
    # path as libclang sees it (e.g. "src/net_msg.cpp"), but callers
    # may pass just the filename ("net_msg.cpp") or a partial path.
    #
    # Phase 1: exact file_path match.  Uses the index on (config_hash,
    # file_path), fast for the common case.
    #
    # Phase 2: LIKE-based fallback with escaped wildcards.  The
    # _escape_like call prevents "_" and "%" in the filename itself
    # from matching as wildcards (important for filenames like
    # "hw_config_v2.cpp" where "v2" must be literal).  The prefix "%"
    # allows "net_msg.cpp" to match "src/net/net_msg.cpp".
    if not rows:
        rows = conn.execute(
            """SELECT name, qualified_name, kind, line, col, end_line,
                      is_definition, signature, enum_value
               FROM symbols
               WHERE config_hash = ? AND (file_path = ? OR file_path LIKE ? ESCAPE '\\')
               ORDER BY kind, line, usr""",
            (config_hash, file_path, f"%{_escape_like(file_path)}"),
        ).fetchall()
    return rows


def _file_map_groups(
    rows: list[sqlite3.Row], file_path: str, signatures: bool, max_per_kind: int,
) -> dict:
    """Group the symbol *rows* of a file by kind, at most *max_per_kind* items each."""
    groups: dict[str, dict] = {}
    for r in rows:
        kind = r["kind"]
        if kind not in groups:
            groups[kind] = {"count": 0, "items": []}
        # Count is ALWAYS incremented — it reflects the real total.
        # Items are conditionally appended — bounded by max_per_kind.
        # This separation lets the caller see "methods: 45 (showing 30)"
        # instead of silently truncating to 30 with no indication.
        groups[kind]["count"] += 1

        if kind == "enum_constant":
            # Enum constants are grouped by parent enum to avoid a flat
            # list of hundreds of unrelated constants.  Each parent enum
            # forms a subgroup with its own name, count, and constants.
            #
            # Parent extraction uses the qualified name: everything before
            # the last "::" is the parent enum.  An unqualified constant
            # (C-style enum — no "::") gets "(anonymous)" as the parent
            # label, keeping the grouping uniform.
            # Group by parent enum: extract everything before last "::"
            qn = r["qualified_name"] or ""
            if "::" in qn:
                parent_enum = qn.rsplit("::", 1)[0]
            else:
                parent_enum = "(anonymous)"
            # Initialize subgroup dict — stored in a special key on the kind group
            subgroups = groups[kind].setdefault("_subgroups", {})
            if parent_enum not in subgroups:
                subgroups[parent_enum] = {"name": parent_enum, "count": 0, "constants": []}
            subgroups[parent_enum]["count"] += 1
            if max_per_kind == 0 or subgroups[parent_enum]["count"] <= max_per_kind:
                entry: dict = {
                    "name": r["name"],
                    "qualified_name": r["qualified_name"],
                    "line": r["line"],
                }
                if r["enum_value"] is not None:
                    entry["enum_value"] = r["enum_value"]
                subgroups[parent_enum]["constants"].append(entry)
        else:
            if max_per_kind == 0 or len(groups[kind]["items"]) < max_per_kind:
                groups[kind]["items"].append(_file_map_item(r, signatures))

    # Convert enum_constant subgroups from dict to sorted list
    for group in groups.values():
        if "_subgroups" in group:
            group["subgroups"] = sorted(group.pop("_subgroups").values(), key=lambda g: g["name"])

    return {
        "file": file_path,
        "total_symbols": len(rows),
        "symbols": groups,
    }


def _delete_dangling_incoming_refs(conn: sqlite3.Connection, config_hash: str, purged_usrs: list[str]) -> None:
    """Delete edges from surviving files that point at now-purged symbols.

    Only called from the file-gone-forever purge path. Do NOT fold this
    into delete_inheritance_for_file/delete_overrides_for_file — those
    two are also called from the reindex/reuse path where the file is being
    RE-PARSED, not deleted.
    """
    for batch in chunked(purged_usrs):
        ph = ",".join("?" * len(batch))
        conn.execute(
            f"DELETE FROM inheritance WHERE config_hash = ? AND base_usr IN ({ph})",
            (config_hash, *batch),
        )
        conn.execute(
            f"DELETE FROM overrides WHERE config_hash = ? AND base_usr IN ({ph})",
            (config_hash, *batch),
        )
        conn.execute(
            f"DELETE FROM refs WHERE config_hash = ? AND to_usr IN ({ph})",
            (config_hash, *batch),
        )
        # A slot fact names a function by its code key, which is the USR of
        # its symbol (or the key of a lambda symbol).
        conn.execute(
            f"DELETE FROM slot_sources WHERE config_hash = ? AND function IN ({ph})",
            (config_hash, *batch),
        )
        conn.execute(
            f"DELETE FROM slot_arguments WHERE config_hash = ? AND value_kind = 'function' AND value IN ({ph})",
            (config_hash, *batch),
        )


def _delete_rows_owned_by(
    conn: sqlite3.Connection,
    config_hash: str,
    files: list[tuple[int, str]],
    *,
    stash_embeddings: bool = False,
    keep_instance_edges: bool = False,
) -> list[str]:
    """Delete every row OWNED by *files*; return the USRs that were removed.

    "Owned" means the row's own file is one of *files*: its symbols, macros,
    inheritance edges, the overrides of its methods, embeddings, LLM
    analysis, vectors, the references and slot facts that ORIGINATE in it,
    the definitions of the functions with internal linkage that a unit of
    it names (``internal_decls``), and the links of the SDK model that
    stand at a declaration in it (the
    step ``slot_edges`` writes the links of the build again, as the parse
    writes the references).  The parse of a unit writes the overrides again
    (``indexer/_overrides.py``); a file that left the build loses them.

    Deliberately NOT touched, because the two callers need different things:

    - **Incoming references.** Rows in OTHER files that point at these USRs.
      A re-parse must keep them — the symbols are about to be re-inserted. A
      file that left the build must lose them, so ``purge_files`` and friends
      call :func:`_delete_dangling_incoming_refs` afterwards with the returned
      USRs.
    - **The ``files`` rows themselves.** A re-parse reuses them.

    Order is forced: inheritance resolves USR through ``symbols``, and the
    embedding / analysis deletes select by ``symbol_id``, so both must run
    before the symbols go.  ``vec_symbols`` is a sqlite-vec virtual table and
    may not exist at all.

    *stash_embeddings*: a re-parse inserts the symbols again, mostly with
    the same text.  Their embeddings go to the stash first, and the
    embedding step takes them back by content instead of calling the model
    (see ``stash_embeddings_for_files``).  The purge of a file that left
    the build stashes nothing: nothing inserts its symbols again.  The
    index run also removes the rows of a header that lost its owner through
    ``replace_file_data``; its stash rows are not used, and the end of the
    run removes them.

    *keep_instance_edges*: a re-parse keeps the edges of template instances
    that other units produce (``delete_refs_for_files``), and their slot
    facts (``delete_slot_facts_for_files``).  A purge deletes both.
    """
    from ._embeddings import stash_embeddings_for_files
    from ._inheritance import delete_inheritance_for_file, delete_overrides_for_file
    from ._refs import delete_refs_for_files
    from ._shadows import delete_shadows_for_files
    from ._slots import delete_slot_facts_for_files
    from ._symbols import delete_macros_for_files
    from ._type_places import delete_type_places_for_files

    if stash_embeddings:
        stash_embeddings_for_files(conn, [file_id for file_id, _ in files])
    purged_usrs: list[str] = []
    for file_id, _ in files:
        purged_usrs.extend(
            r[0] for r in conn.execute(
                "SELECT usr FROM symbols WHERE config_hash = ? AND file_id = ?",
                (config_hash, file_id),
            ).fetchall()
        )
        delete_inheritance_for_file(conn, config_hash, file_id)
        delete_overrides_for_file(conn, config_hash, file_id)
        selector = "(SELECT id FROM symbols WHERE file_id = ?)"
        # Explicit rather than relying on ON DELETE CASCADE, so the order
        # holds even if a future schema defers the constraint.
        conn.execute(f"DELETE FROM embeddings WHERE symbol_id IN {selector}", (file_id,))
        conn.execute(f"DELETE FROM llm_analysis WHERE symbol_id IN {selector}", (file_id,))
        try:
            conn.execute(f"DELETE FROM vec_symbols WHERE symbol_id IN {selector}", (file_id,))
        except sqlite3.OperationalError:
            pass  # sqlite-vec not loaded — the virtual table does not exist
        delete_symbols_for_file(conn, file_id)

    delete_macros_for_files(conn, [fid for fid, _ in files])
    # The places of the C++ types of the files (_type_places.py) go with
    # their symbols: a stored place names a definition that the file holds.
    delete_type_places_for_files(conn, [fid for fid, _ in files])
    paths = [path for _, path in files if path]
    delete_shadows_for_files(conn, config_hash, paths)
    delete_refs_for_files(conn, config_hash, paths, keep_instance_edges=keep_instance_edges)
    delete_slot_facts_for_files(conn, config_hash, paths, every_unit=not keep_instance_edges)
    conn.executemany(
        "DELETE FROM sdk_links WHERE config_hash = ? AND file = ?", [(config_hash, path) for path in paths],
    )
    conn.executemany(
        "DELETE FROM internal_decls WHERE config_hash = ? AND from_file = ?", [(config_hash, path) for path in paths],
    )
    return purged_usrs


def replace_file_data(
    conn: sqlite3.Connection,
    config_hash: str,
    file_ids: list[int],
) -> None:
    """Clear the rows of *file_ids* so a fresh parse can re-insert them.

    This is the ONE entry point for the re-parse case.  It used to be three
    separate cleanups keyed three different ways — symbols and inheritance by
    file_id, refs and call sites by path, macros by file_id again — and every
    one of them had to be told which files the parse owned.  Each derived that
    answer itself, and each got it wrong for rows owned by a header.

    Paths for the reference tables are read from ``files.path`` rather than
    supplied, so the string used to delete is by construction the string that
    was stored.  Callers need only the file ids.

    The ``files`` rows survive: the parse is about to refresh them.
    """
    ids = list(dict.fromkeys(file_ids))
    if not ids:
        return
    rows: list[tuple[int, str]] = []
    for chunk in chunked(ids):
        placeholders = ",".join("?" * len(chunk))
        rows.extend(
            (r["id"], r["path"])
            for r in conn.execute(
                f"SELECT id, path FROM files WHERE id IN ({placeholders})",  # noqa: S608
                chunk,
            ).fetchall()
        )
    if rows:
        _delete_rows_owned_by(conn, config_hash, rows, stash_embeddings=True, keep_instance_edges=True)


def purge_file_records(
    conn: sqlite3.Connection,
    config_hash: str,
    file_id: int,
    file_path: str,
    *,
    db_dir: Path | None = None,
    write_lock_held: bool = False,
    transaction_held: bool = False,
) -> int:
    """Delete all index records for a single file across all tables.

    Returns the number of symbols removed.
    """
    from ._connection import transaction
    from ._locking import write_lock

    lock = (
        write_lock(db_dir, timeout=60.0)
        if not write_lock_held and db_dir is not None
        else nullcontext()
    )
    tx = transaction(conn) if not transaction_held else nullcontext()
    with lock, tx:
        purged_usrs = _delete_rows_owned_by(conn, config_hash, [(file_id, file_path)])
        # The file is gone for good, so two things the re-parse path keeps
        # must also go: edges from SURVIVING files that point at its USRs,
        # and the files row.  The overrides of its methods went with its
        # symbols.
        if purged_usrs:
            _delete_dangling_incoming_refs(conn, config_hash, purged_usrs)
        conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
    return len(purged_usrs)


def purge_missing_files_batch(
    conn: sqlite3.Connection,
    config_hash: str,
    files: list[tuple[int, str]],
    *,
    db_dir: Path | None = None,
    write_lock_held: bool = False,
    transaction_held: bool = False,
) -> int:
    """Delete all index records for multiple files in one lock/transaction.

    Same table order as :func:`purge_file_records`, one lock acquisition
    and one transaction for the whole batch.  Dangling incoming references
    are cleaned in a single pass over the union of all purged USRs.

    Returns the total number of symbols removed.
    """
    from ._connection import transaction
    from ._locking import write_lock

    lock = (
        write_lock(db_dir, timeout=60.0)
        if not write_lock_held and db_dir is not None
        else nullcontext()
    )
    tx = transaction(conn) if not transaction_held else nullcontext()
    with lock, tx:
        purged_usrs = _delete_rows_owned_by(conn, config_hash, list(files))
        # One pass over the union of every purged USR, so an edge between two
        # files that both left the build is not looked up twice.
        if purged_usrs:
            _delete_dangling_incoming_refs(conn, config_hash, purged_usrs)
        for file_id, _ in files:
            conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
    return len(purged_usrs)
