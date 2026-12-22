"""Embedding helpers — pack/unpack float vectors as BLOBs for the embeddings
table.  Vector dimension is detected at runtime from the Ollama response;
no hardcoded value.  The ``build_configs.embedding_dim`` column stores
the detected dimension per build for vec0 table compatibility.

Supports two storage backends:
1. BLOB table (``embeddings``) — legacy, kept for backward compatibility
   with databases created before sqlite-vec support was added.
2. vec0 virtual table (``vec_symbols``) — current, uses sqlite-vec for
   efficient KNN queries with cosine distance.

WHY two backends: sqlite-vec is an optional extension that requires a
separate C library.  The BLOB fallback ensures fw-context works without
sqlite-vec installed, at the cost of slower vector search (full scan).
"""

from __future__ import annotations

__all__ = [
    "StashKey",
    "_blob_to_vec",
    "_cosine_sim",
    "_vec_to_blob",
    "clean_orphan_embeddings",
    "clear_embedding_stash",
    "get_embeddings",
    "get_vec_dim",
    "init_vec_table",
    "search_similar_hybrid",
    "search_similar_vec",
    "search_similar_vec_all",
    "stash_embeddings_for_files",
    "stash_embeddings_for_symbols",
    "take_stashed_embeddings",
    "upsert_embeddings",
]

import logging
import re
import sqlite3
import struct
from typing import Literal

from fw_context_mcp.indexer.db._schema import _table_exists
from fw_context_mcp.indexer.db._symbols import search_symbols

log = logging.getLogger(__name__)


def _vec_to_blob(vec: list[float]) -> bytes:
    """Pack a float vector into a BLOB for storage.

    Uses ``struct.pack("f" * N, *vec)`` where each float32 is 4 bytes.
    The embedding dimension is determined at runtime from the model response.

    Args:
        vec: Float vector (list of float32 values).

    Returns:
        bytes: BLOB of packed float32 values.
    """
    return struct.pack("f" * len(vec), *vec)


def _blob_to_vec(blob: bytes) -> list[float]:
    """Unpack a BLOB back into a float vector.

    Inverse of ``_vec_to_blob``.  Each 4-byte chunk is unpacked as a
    float32 via ``struct.unpack("f" * (len(blob) // 4), blob)``.

    Args:
        blob: BLOB of packed float32 values (must be a multiple of 4 bytes).

    Returns:
        list[float]: The reconstructed float vector.
    """
    return list(struct.unpack("f" * (len(blob) // 4), blob))


def _cosine_sim(query_vec: list[float], blob: bytes) -> float | None:
    """Compute cosine similarity between a query vector and a stored BLOB.

    Returns None when the BLOB cannot be unpacked (dimension mismatch,
    corruption, etc.).  Returns 0.0 when either vector has zero norm.

    WHY None on dimension mismatch: silently returning a wrong similarity
    score (e.g., from a different embedding model) is worse than returning
    nothing — the caller can detect the gap and warn the user to reindex.
    """
    import math as _math

    try:
        vec_b = struct.unpack(f"{len(query_vec)}f", blob)
    except (struct.error, TypeError):
        log.warning(
            "Embedding dimension mismatch: query=%d floats, stored=%d bytes. "
            "Run `fw-context index --embeddings` to regenerate with current model.",
            len(query_vec), len(blob),
        )
        return None
    dot = sum(x * y for x, y in zip(query_vec, vec_b, strict=True))
    norm_a = _math.sqrt(sum(x * x for x in query_vec))
    norm_b = _math.sqrt(sum(x * x for x in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def upsert_embeddings(
    conn: sqlite3.Connection,
    rows: list[tuple[int, int, bytes, str, str]],
) -> int:
    """Insert or replace embedding rows.

    Each row is ``(symbol_id, chunk_index, embedding_blob, model, content_hash)``.
    ``content_hash`` is a content-addressable hash of the fields that feed the
    embedding description — used by the incremental re-embedding pass to skip
    symbols whose content did not change.
    Returns number of rows inserted.

    WHY content_hash: regenerating embeddings for all symbols on every
    reindex would be extremely expensive (LLM calls per symbol).  The hash
    enables incremental updates — only changed symbols get new embeddings.

    NOTE: Orphan cleanup moved to clean_orphan_embeddings() — call it once
    after indexing completes, not on every batch insert.  Deleting orphans
    on every batch would be O(n²) with massive constant-factor overhead.
    """
    cur = conn.executemany(
        """INSERT OR REPLACE INTO embeddings(symbol_id, chunk_index, embedding, model, content_hash, updated_at)
           VALUES (?, ?, ?, ?, ?, datetime('now'))""",
        rows,
    )
    return cur.rowcount


def clean_orphan_embeddings(conn: sqlite3.Connection) -> int:
    """Delete embeddings whose symbol no longer exists.

    Safe to call when symbols table is empty — the NOT IN subquery
    returns no rows and the DELETE is a no-op.

    Call ONCE after indexing completes — not inside the per-batch insert
    hot path.  Returns number of rows deleted.
    """
    cur = conn.execute(
        """DELETE FROM embeddings WHERE symbol_id NOT IN (
            SELECT id FROM symbols
        )"""
    )
    return cur.rowcount


def clean_orphan_embeddings_vec(conn: sqlite3.Connection) -> int:
    """Delete vec_symbols rows whose symbol no longer exists.

    The vec0 virtual table lacks ON DELETE CASCADE — orphan rows survive
    after reindex_file or partial reindex that re-creates symbols with
    new IDs.  Call ONCE after indexing completes.

    Returns number of rows deleted.
    """
    if not _table_exists(conn, "vec_symbols"):
        return 0
    cur = conn.execute(
        """DELETE FROM vec_symbols WHERE symbol_id NOT IN (
            SELECT id FROM symbols
        )"""
    )
    return cur.rowcount


def get_embeddings(
    conn: sqlite3.Connection,
    config_hash: str,
    model: str,
) -> dict[int, list[float]]:
    """Return {symbol_id: embedding_vector} for a build config and model.

    For multi-chunk symbols, returns only chunk_index=0 (the primary embedding).

    .. deprecated::
        Prefer ``search_similar_vec`` with the sqlite-vec vec0 table for
        production use.  This BLOB-based path is kept for compatibility
        with databases created before vec0 support was added.
    """
    rows = conn.execute(
        """SELECT e.symbol_id, e.embedding
           FROM embeddings e
           JOIN symbols s ON s.id = e.symbol_id
           WHERE s.config_hash = ? AND e.model = ? AND e.chunk_index = 0""",
        (config_hash, model),
    ).fetchall()
    return {r["symbol_id"]: _blob_to_vec(r["embedding"]) for r in rows}


# ---------------------------------------------------------------------------
# Vector search via sqlite-vec (vec0 virtual table)
# ---------------------------------------------------------------------------

_VEC_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS vec_symbols USING vec0(
    embedding float[{dim}] distance_metric=cosine,
    config_hash TEXT,
    symbol_id INTEGER,
    chunk_index INTEGER
);
"""


#: The rowid of a vector in ``vec_symbols``, from the key of ``embeddings``.  A
#: body has some tens of chunks at most, thus the rowids of two symbols never meet.
VEC_ROWID = "symbol_id * 1000000 + chunk_index"


def init_vec_table(conn: sqlite3.Connection, dim: int | None = None, *, recreate: bool = False) -> None:
    """Create the vec0 virtual table if it does not exist.

    Must be called after ``sqlite_vec.load(conn)``.
    The table stores embeddings keyed by ``symbol_id`` with a per-build
    ``config_hash`` metadata column for filtered KNN queries.

    When *recreate* is ``True`` (and *dim* is a positive int), the table
    is dropped and recreated to match the requested dimension.  Use this
    when the embedding model changed and the dimension no longer matches.

    When *recreate* is ``False`` (default), the table is only created if
    it does not already exist — safe for repeated calls during ``open_db``.
    The *dim* parameter is ignored in this mode.
    """
    if dim is None:
        try:
            row = conn.execute(
                "SELECT embedding_dim FROM build_configs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if row and row["embedding_dim"]:
                dim = row["embedding_dim"]
        except sqlite3.OperationalError:
            pass

    if dim is None:
        dim = 1024

    if recreate:
        if not isinstance(dim, int) or dim < 1:
            raise ValueError(f"Invalid embedding dimension: {dim!r} — must be a positive integer")
        conn.execute("DROP TABLE IF EXISTS vec_symbols")
        conn.commit()
    # NOTE: .format() is used because SQLite CREATE VIRTUAL TABLE does not
    # support parameterized dimension.  *dim* is validated as positive int
    # above — no SQL injection risk.
    conn.execute(_VEC_SCHEMA.format(dim=dim))
    conn.commit()


def get_vec_dim(conn: sqlite3.Connection) -> int | None:
    """Return the dimension of the existing ``vec_symbols`` vec0 table.

    Reads the dimension from the ``sqlite_master`` CREATE statement
    (``embedding float[N]``) — the table itself is the source of truth.
    ``build_configs.embedding_dim`` is NOT used here because it may be
    NULL on a fresh build (first index) while ``ensure_schema`` has
    already created the table with the fallback dimension (1024).  Comparing
    against that stale value would mask a model switch.

    Returns ``None`` when the table does not exist, when the dimension cannot
    be parsed, or when this connection has no sqlite-vec: the table is then
    in the file, and no statement can use it.  The search reads
    ``embeddings`` in this case.
    """
    try:
        conn.execute("SELECT 1 FROM vec_symbols LIMIT 0")
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'vec_symbols'"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or not row["sql"]:
        return None
    m = re.search(r"float\[(\d+)\]", row["sql"])
    return int(m.group(1)) if m else None


def symbols_not_in_search(conn: sqlite3.Connection, model: str, dim: int) -> list[int]:
    """Return the ids of the symbols with a vector of *model* with *dim* numbers that ``vec_symbols`` does not hold.

    For all builds of the database, because one table serves them all.  A
    vector of another model stays out: the query has the model of the config,
    and the numbers of another model have another meaning.
    """
    return [row[0] for row in conn.execute(
        f"""SELECT DISTINCT symbol_id FROM embeddings
            WHERE model = ? AND length(embedding) = ? AND {VEC_ROWID} NOT IN (SELECT rowid FROM vec_symbols)
            ORDER BY symbol_id""",  # noqa: S608 — fixed text only
        (model, dim * 4),
    )]


def copy_vectors_to_search(conn: sqlite3.Connection, symbol_ids: list[int]) -> None:
    """Write each vector of *symbol_ids* in ``embeddings`` into ``vec_symbols``, in the transaction of the caller.

    The copy runs in SQL: the two tables have the same format of a vector,
    and a copy through Python took 20 times longer (measured with vectors of
    4096 numbers).

    WHY the delete first: vec0 has no ``INSERT OR REPLACE``, and a row of an
    earlier symbol can have the same rowid, because SQLite gives the id of a
    deleted symbol to a new one.
    """
    for start in range(0, len(symbol_ids), 500):
        ids = symbol_ids[start:start + 500]
        marks = ",".join("?" * len(ids))
        rowids = conn.execute(f"SELECT {VEC_ROWID} FROM embeddings WHERE symbol_id IN ({marks})", ids).fetchall()  # noqa: S608 — placeholders only
        conn.executemany("DELETE FROM vec_symbols WHERE rowid = ?", [(row[0],) for row in rowids])
        conn.execute(
            f"""INSERT INTO vec_symbols(rowid, embedding, config_hash, symbol_id, chunk_index)
                SELECT e.symbol_id * 1000000 + e.chunk_index, e.embedding, s.config_hash, e.symbol_id, e.chunk_index
                FROM embeddings e JOIN symbols s ON s.id = e.symbol_id
                WHERE e.symbol_id IN ({marks})""",  # noqa: S608 — placeholders only
            ids,
        )


def search_similar_vec(
    conn: sqlite3.Connection,
    query_vec: list[float],
    config_hash: str,
    threshold: float = 0.6,
    limit: int = 30,
) -> list[sqlite3.Row]:
    """KNN search over the vec0 table filtered by *config_hash*.

    Returns rows with ``symbol_id`` and ``distance`` (cosine distance,
    range [0, 2], where 0 = identical).  Results are post-filtered by
    *threshold* and deduplicated by ``symbol_id``.

    WHY overfetching (5×) with iterative widening: multi-chunk symbols
    produce multiple vec0 rows for the same ``symbol_id``.  After dedup,
    the result count may be much smaller than the KNN fetch.  Overfetching
    compensates; iterative widening (max 3 passes, doubling each time)
    handles the worst case without a huge initial fetch.
    """
    import json

    query_json = json.dumps(query_vec)
    # Overfetch by 5× to compensate for multi-chunk dedup (worst case: all
    # candidates have max chunks, but symbols with many chunks don't usually
    # collect *limit* unique symbols.  Uses iterative widening (max 3 passes).

    seen: set[int] = set()
    results: list[sqlite3.Row] = []
    k_mult = 5
    for _ in range(3):  # max 3 iterations — progressively wider fetch
        # sqlite-vec refuses a k above VEC_KNN_MAX_K.  Without the cap, a
        # limit of 1000 asked for k=5000 on the first pass, the query
        # failed, and the caller fell back to the slow scan of the BLOB
        # table.
        k = min(limit * k_mult, VEC_KNN_MAX_K)
        rows = conn.execute(
            """SELECT symbol_id, distance
               FROM vec_symbols
               WHERE embedding MATCH ?
                 AND config_hash = ?
                 AND k = ?
               ORDER BY distance""",
            (query_json, config_hash, k),
        ).fetchall()
        for r in rows:
            if r["distance"] > (1.0 - threshold):
                continue
            sid = r["symbol_id"]
            if sid in seen:
                continue
            seen.add(sid)
            results.append(r)
            if len(results) >= limit:
                return results
        if len(rows) < k or k == VEC_KNN_MAX_K:
            break  # exhausted all candidates, or no wider fetch is possible
        k_mult *= 2  # double overfetch for next iteration
    return results


# The largest k that a sqlite-vec KNN query accepts.  A larger k fails with
# "k value in knn query too large".
VEC_KNN_MAX_K = 4096


def search_similar_vec_all(
    conn: sqlite3.Connection,
    query_vec: list[float],
    config_hash: str,
    threshold: float,
) -> tuple[list[sqlite3.Row], bool]:
    """Give every symbol above *threshold*, as far as one KNN query reaches.

    Returns the rows (``symbol_id``, ``distance``, one row per symbol, in
    distance order) and a flag that is True when the KNN stopped at
    ``VEC_KNN_MAX_K`` with its last row still above the threshold.  Then
    more symbols can be above the threshold, and a total of the rows is a
    lower bound.

    WHY one KNN and not a scan: measured on three indexes of 8 000 to
    25 000 vectors of 4096 dimensions, the KNN at the maximum k took 85 to
    150 ms, and a scan with ``vec_distance_cosine`` took 5.6 to 18 s.  At
    the default threshold of 0.60 no sample reached the cap.
    """
    import json

    rows = conn.execute(
        """SELECT symbol_id, distance
           FROM vec_symbols
           WHERE embedding MATCH ?
             AND config_hash = ?
             AND k = ?
           ORDER BY distance""",
        (json.dumps(query_vec), config_hash, VEC_KNN_MAX_K),
    ).fetchall()
    limit_distance = 1.0 - threshold
    capped = len(rows) == VEC_KNN_MAX_K and rows[-1]["distance"] <= limit_distance
    seen: set[int] = set()
    results: list[sqlite3.Row] = []
    for r in rows:
        if r["distance"] > limit_distance or r["symbol_id"] in seen:
            continue
        seen.add(r["symbol_id"])
        results.append(r)
    return results, capped


def search_similar_hybrid(
    conn: sqlite3.Connection,
    query_vec: list[float],
    config_hash: str,
    fts5_query: str,
    threshold: float = 0.6,
    limit: int = 20,
) -> list[dict]:
    """Hybrid search: combine FTS5 text relevance with vector similarity.

    1. Fetch candidate symbols via FTS5 (broad recall – up to 200 candidates).
    2. Re-rank candidates by cosine distance against *query_vec*.
    3. Return top *limit* results sorted by distance.

    WHY hybrid: pure vector search may miss exact keyword matches (symbol
    names, identifiers); pure FTS5 may miss semantically related concepts.
    Combining both gives the best of both worlds: text recall ensures
    exact matches are found, vector re-ranking surfaces the most relevant.

    This avoids a full-scan of vec_symbols while still leveraging semantic
    similarity for ranking.
    """

    # Phase 1 — text recall (includes declarations + definitions).
    # The direct KNN path filters is_definition=1 but the hybrid path
    # intentionally doesn't — adaptive fusion prefers definitions anyway,
    # and including declarations in the recall set catches cases
    # where a definition was renamed but the old declaration persists.
    text_candidates = search_symbols(conn, fts5_query, config_hash, limit=200)
    if not text_candidates:
        return []

    candidate_ids = [r["id"] for r in text_candidates]
    placeholders = ",".join("?" * len(candidate_ids))

    # Phase 2 — vector re-rank
    rows = conn.execute(
        f"""SELECT vs.symbol_id, distance
            FROM vec_symbols vs
            WHERE vs.symbol_id IN ({placeholders})
              AND vs.config_hash = ?""",
        (*candidate_ids, config_hash),
    ).fetchall()

    # Build distance map, filter by threshold — keep best (lowest) distance
    # per symbol_id for multi-chunk symbols.
    dist_map: dict[int, float] = {}
    for r in rows:
        d = r["distance"]
        if d <= (1.0 - threshold):
            sid = r["symbol_id"]
            if sid not in dist_map or d < dist_map[sid]:
                dist_map[sid] = d

    # Re-rank candidates by vector distance
    scored = [(dist_map[r["id"]], r) for r in text_candidates if r["id"] in dist_map]
    scored.sort(key=lambda x: x[0])

    top = scored[:limit]
    # Embed distance into result dict
    return [dict(r, _similarity=round(float(1.0 - d), 4)) for d, r in top]


# ── Embedding stash: reuse of the vectors of re-parsed symbols ──
#
# A re-parse deletes the symbols of each file that its unit owns and inserts
# them again with new ids.  ON DELETE CASCADE removes their embeddings, and
# the embedding step found no hash for the new ids, thus it called the model
# for each symbol, also when the text of the symbol did not change.  Measured
# on an ESP32 project: 725 symbols of one re-parsed unit, each with the same
# content hash as before the re-parse.
#
# The store of a unit copies the vectors aside before it deletes the symbols
# (stash_embeddings_for_files), and so do the assembly and linker script
# passes before they write their asm: and ld: symbols again
# (stash_embeddings_for_symbols).  The embedding step takes a vector from
# here when the key of a new symbol is equal.  The key is (model,
# content_hash, is_project): is_project selects the docstring of the
# description and is not in content_hash.
#
# The table has no foreign key: the symbol of a donor row is gone.  It is made
# when first used, not in _SCHEMA: _derive_schema_version hashes the tables of
# _SCHEMA, and a new table there sets reindex_needed on every index.  The
# index run (runner.run, _run_postprocess) and reindex_file empty it.
#
# content_hash is in the primary key: symbols.id has no AUTOINCREMENT, thus a
# new symbol can get the id of a deleted one.  When the stash still holds the
# rows of an earlier donor with that id (a run that stopped), a key without
# the hash replaced only the chunks that the new donor has, and the two texts
# shared the other chunks.

_STASH_TABLE = (
    """CREATE TABLE IF NOT EXISTS embedding_stash (
        model        TEXT    NOT NULL,
        content_hash TEXT    NOT NULL,
        is_project   INTEGER NOT NULL,
        donor_id     INTEGER NOT NULL,
        chunk_index  INTEGER NOT NULL,
        embedding    BLOB    NOT NULL,
        PRIMARY KEY (donor_id, content_hash, chunk_index)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_embedding_stash_key
        ON embedding_stash(model, content_hash, is_project)""",
)

StashKey = tuple[str, str, int]
"""``(model, content_hash, is_project)`` of one symbol."""


def stash_embeddings_for_files(conn: sqlite3.Connection, file_ids: list[int]) -> None:
    """Copy the embeddings of the symbols of *file_ids* into the stash.

    Call it before the symbols go.  The copy runs in SQL, thus the vectors
    do not go through Python, and the memory of the process does not grow.
    ``donor_id`` is the old symbol id: it keeps the chunks of one symbol
    together.
    """
    _stash(conn, "s.file_id", file_ids)


def stash_embeddings_for_symbols(conn: sqlite3.Connection, symbol_ids: list[int]) -> None:
    """Copy the embeddings of the symbols *symbol_ids* into the stash.

    For the passes that clear their rows by USR namespace and not by file:
    the assembly pass (``asm:``) writes each of its symbols again on each
    run, and the linker script pass (``ld:``) after each change of its
    inputs, also of the fw-context code.  Measured on an ESP32 project: one
    such run of the linker pass sent 1804 unchanged symbols to the model.
    """
    _stash(conn, "s.id", symbol_ids)


def _stash(conn: sqlite3.Connection, column: Literal["s.file_id", "s.id"], ids: list[int]) -> None:
    """Copy the embeddings of the symbols whose *column* is in *ids* into the stash.

    *column* is one of two fixed names, never input: ``s.file_id`` or ``s.id``.

    A vector from before the last forced run stays out
    (:func:`renew_embeddings`): the symbol that takes a vector back stores it
    with a new time, and the old vector then looked like a new one.
    """
    if column not in ("s.file_id", "s.id"):
        raise ValueError(f"no stash by {column!r}")
    if not ids or not _table_exists(conn, "embeddings"):
        return
    for statement in _STASH_TABLE:
        conn.execute(statement)
    since = _renewed_since(conn)
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" * len(chunk))
        conn.execute(
            f"""INSERT OR REPLACE INTO embedding_stash
                    (model, content_hash, is_project, donor_id, chunk_index, embedding)
                SELECT e.model, e.content_hash, s.is_project, e.symbol_id, e.chunk_index, e.embedding
                FROM embeddings e JOIN symbols s ON s.id = e.symbol_id
                WHERE {column} IN ({placeholders}) AND e.content_hash != '' AND e.updated_at >= ?""",  # noqa: S608 — a fixed column and placeholders only
            (*chunk, since),
        )


def take_stashed_embeddings(
    conn: sqlite3.Connection, model: str, dim: int, keys: set[StashKey],
) -> dict[StashKey, list[tuple[int, bytes]]]:
    """Return the chunks ``[(chunk_index, blob)]`` of one donor for each key in the stash.

    Two donors with one key gave the same text, thus either one serves; the
    donor with the lowest id is taken, so the answer does not depend on the
    order of the rows.  Its vectors have *dim* numbers: an earlier model of
    the same name can have given others.  A donor serves only with each chunk from 0 to its
    last one: a gap would give the symbol a vector set that no embedding
    step wrote.
    """
    if not keys or not _table_exists(conn, "embedding_stash"):
        return {}
    return _whole_donors(conn, keys, """
        SELECT content_hash, is_project, donor_id, chunk_index, embedding
        FROM embedding_stash WHERE model = ? AND length(embedding) = ? AND content_hash IN ({marks})""", (model, dim * 4))


def renew_embeddings(conn: sqlite3.Connection, since: str) -> None:
    """Record that each vector from before *since* (UTC, ``YYYY-MM-DD HH:MM:SS``) gives no vector to another symbol.

    ``fw-context index --force`` promises a new vector for each symbol, for
    example after new weights of a model under the same name.  The vectors
    that it did not reach (a run that stopped, or one variant only) look like
    the new ones: the model and the hash are equal.  Without this time, a
    later run copied them into the build that had lost its old vectors.

    The last command wins, also with an earlier time: a command that ran
    while the clock was ahead would otherwise stop each reuse until the clock
    comes to its time.

    The time stays: a vector that a later run stores comes from the model or
    from a vector after this time, thus it is new too.  This holds for the
    stash also (:func:`_stash`): a symbol with an old vector gets a new one
    when a run parses its file again.  The table is created when first used,
    for the reason that the stash table gives.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS embeddings_renewed (id INTEGER PRIMARY KEY CHECK (id = 1), since TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO embeddings_renewed (id, since) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET since = excluded.since",
        (since,),
    )


def _renewed_since(conn: sqlite3.Connection) -> str:
    """Return the time of :func:`renew_embeddings`, or an empty text, which is before each time."""
    if not _table_exists(conn, "embeddings_renewed"):
        return ""
    row = conn.execute("SELECT since FROM embeddings_renewed").fetchone()
    return row[0] if row is not None else ""


def embeddings_of_equal_symbols(
    conn: sqlite3.Connection, model: str, dim: int, keys: set[StashKey],
) -> dict[StashKey, list[tuple[int, bytes]]]:
    """Return the chunks ``[(chunk_index, blob)]`` of one stored symbol for each key, from any build of the database.

    WHY other builds: the variants and the images of a project compile
    mostly the same SDK, and a change of one ``-D`` makes a new build of the
    same code.  The text of a symbol is then equal, and only its row is new.
    Measured on two projects with variants: 51 % and 69 % of the stored
    vectors were copies that the model had made again.

    A vector from before the last forced run is left out
    (:func:`renew_embeddings`).  A donor serves only with all its chunks, as
    in :func:`take_stashed_embeddings`.
    """
    if not keys or not _table_exists(conn, "embeddings"):
        return {}
    ensure_content_index(conn)
    return _whole_donors(conn, keys, """
        SELECT e.content_hash, s.is_project, e.symbol_id, e.chunk_index, e.embedding
        FROM embeddings e JOIN symbols s ON s.id = e.symbol_id
        WHERE e.model = ? AND length(e.embedding) = ? AND e.updated_at >= ? AND e.content_hash IN ({marks})""",
        (model, dim * 4, _renewed_since(conn)))


def ensure_content_index(conn: sqlite3.Connection) -> None:
    """Create the index that finds a vector by its content when it is not there.

    WHY: a row of ``embeddings`` holds a vector of some KB, thus a scan of the
    table reads the whole of it (hundreds of MB).  When first used and not in
    ``_SCHEMA``: the index of an older version gets it without a migration.
    """
    conn.execute("CREATE INDEX IF NOT EXISTS idx_embeddings_content ON embeddings(content_hash)")


def _whole_donors(
    conn: sqlite3.Connection, keys: set[StashKey], query: str, parameters: tuple[str | int, ...],
) -> dict[StashKey, list[tuple[int, bytes]]]:
    """Return the chunks of the donor with the lowest id for each key, from the rows of *query*.

    *query* is one of the texts of this module.  It takes *parameters* and
    then the hashes at ``{marks}``, and it gives the hash, ``is_project``, the
    id of the donor, the chunk index and the vector.
    """
    model = str(parameters[0])
    hashes = sorted({content_hash for _, content_hash, _ in keys})
    # {key: {donor_id: [(chunk_index, blob)]}}
    by_key: dict[StashKey, dict[int, list[tuple[int, bytes]]]] = {}
    for start in range(0, len(hashes), 500):
        chunk = hashes[start:start + 500]
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(query.format(marks=marks), (*parameters, *chunk)):
            key = (model, row[0], row[1])
            if key in keys:
                by_key.setdefault(key, {}).setdefault(row[2], []).append((row[3], row[4]))
    found: dict[StashKey, list[tuple[int, bytes]]] = {}
    for key, donors in by_key.items():
        for donor in sorted(donors):
            chunks = sorted(donors[donor])
            if [index for index, _ in chunks] == list(range(len(chunks))):
                found[key] = chunks
                break
    return found


def clear_embedding_stash(conn: sqlite3.Connection) -> None:
    """Remove every row of the stash: the embedding step that it serves is over."""
    if _table_exists(conn, "embedding_stash"):
        conn.execute("DELETE FROM embedding_stash")
