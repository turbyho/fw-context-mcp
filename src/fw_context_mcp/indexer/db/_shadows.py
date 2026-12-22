"""The symbols that lost their row to another row of the same USR.

``symbols`` holds one row for each USR (``_symbols.insert_symbols_batch``).
Two units can give one USR: the weak handler of a library and the strong one
of the application, the old and the new place of a function that moves, or
two files that declare one function of a library.  One of them gets the row,
and nothing named the other one.  When the row went, the unit of the other
one did not change, thus an incremental run did not parse it, and the symbol
was missing, or only a declaration, until a full run.

``shadowed_symbols`` holds one row for each symbol that lost: its USR, its
file and its strength.  The rows of a file go with the other rows of the
file (``_files._delete_rows_owned_by``), and the parse writes them again.
:func:`files_to_store_again` compares them with the rows that won.  The
answer comes from the state of the database alone, thus the next index run
also repairs what a run that stopped or ``reindex_file`` left.

The order of the candidates is the one of a full run: the strongest one
wins (:attr:`Candidate.strength`), and of equal ones the one of the first
unit in the claim order.

The record is right only when each store of the build wrote it: a store that
replaces a row and records nothing hides the symbol of ANOTHER unit.
``owner_units.shadows`` tells it for each unit: 1 when its last store
recorded, NULL when a version without the record stored it, and 0 for a unit
that the run must parse (:func:`start_record`).

The table is created when first used, not in ``_SCHEMA``, for the reason
that ``_owners.py`` gives: a new table there would change the schema version
of every index.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import NamedTuple

from ._chunking import chunked

_TABLE = """CREATE TABLE IF NOT EXISTS shadowed_symbols (
    config_hash   TEXT NOT NULL,
    usr           TEXT NOT NULL,
    path          TEXT NOT NULL,
    is_definition INTEGER NOT NULL,
    is_weak       INTEGER NOT NULL,
    is_tentative  INTEGER NOT NULL,
    PRIMARY KEY (config_hash, usr, path)
)"""
_INDEX = "CREATE INDEX IF NOT EXISTS idx_shadowed_symbols_path ON shadowed_symbols(config_hash, path)"

Position = tuple[int, str, str]
"""The place of a unit in the claim order (``_owners.claim_order``)."""


class Candidate(NamedTuple):
    """One definition or declaration of the symbol *usr* in the file *path*."""

    usr: str
    path: str
    is_definition: int
    is_weak: int
    is_tentative: int

    @property
    def strength(self) -> tuple[bool, bool, bool]:
        """The order of the upsert in ``insert_symbols_batch``: a definition, a strong one, one with an initializer."""
        if not self.is_definition:
            return False, False, False
        return True, not self.is_weak, not self.is_tentative


def _table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shadowed_symbols'",
    ).fetchone() is not None


def ensure_shadow_table(conn: sqlite3.Connection) -> None:
    """Create the table when it is not there; plain ``execute`` calls, as in ``_owners.ensure_owner_tables``."""
    conn.execute(_TABLE)
    conn.execute(_INDEX)


def start_record(conn: sqlite3.Connection, config_hash: str) -> None:
    """Start the record of *config_hash* from nothing when a version without the record stored a unit of it.

    Each unit gets 0 (it must be parsed), and its store gives it 1.  Thus a
    run that stops keeps its work: the next run finds no NULL, and it parses
    only the units with 0.  The columns must be there
    (``_owners.ensure_owner_tables``).
    """
    older = conn.execute(
        "SELECT 1 FROM owner_units WHERE config_hash = ? AND shadows IS NULL LIMIT 1", (config_hash,),
    ).fetchone()
    if older is None:
        return
    conn.execute("UPDATE owner_units SET shadows = 0 WHERE config_hash = ?", (config_hash,))
    delete_shadows_for_build(conn, config_hash)


def stored_rows(conn: sqlite3.Connection, config_hash: str, usrs: Iterable[str]) -> dict[str, Candidate]:
    """Return what has the row of each of *usrs*; a USR without a row is left out."""
    found: dict[str, Candidate] = {}
    for batch in chunked(list(usrs)):
        marks = ",".join("?" * len(batch))
        for row in conn.execute(
            f"""SELECT usr, file_path, is_definition, is_weak, is_tentative FROM symbols
                WHERE config_hash = ? AND usr IN ({marks})""",  # noqa: S608 — placeholders only
            (config_hash, *batch),
        ):
            found[row[0]] = Candidate(row[0], row[1], row[2] or 0, row[3] or 0, row[4] or 0)
    return found


def record_shadows(
    conn: sqlite3.Connection, config_hash: str, before: dict[str, Candidate], stored: Sequence[Candidate],
) -> None:
    """Record each candidate that has no row after a store.

    *stored* holds the candidates that the store gave to the upsert, and
    *before* the ones that had a row of these USRs before it
    (:func:`stored_rows`).  A candidate can lose only for a USR in *before*,
    or for one that the store gave more than once (a declaration in a header
    and the definition in the unit), thus only these rows are read again.

    A row of a stale file (``_symbols.mark_stale_files``) gives way to each
    new row, and it is recorded as well.  The parse of its unit removes the
    record and gives the symbol again.  A run that stops before that parse
    leaves the record, and the symbol is not forgotten.
    """
    ensure_shadow_table(conn)
    count = Counter(candidate.usr for candidate in stored)
    contested = before.keys() | {usr for usr, times in count.items() if times > 1}
    if not contested:
        return
    winners = stored_rows(conn, config_hash, contested)
    losers = {
        candidate for candidate in (*before.values(), *(rival for rival in stored if rival.usr in contested))
        if candidate.path != winners[candidate.usr].path
    }
    conn.executemany(
        "INSERT OR REPLACE INTO shadowed_symbols (config_hash, usr, path, is_definition, is_weak, is_tentative) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(config_hash, *candidate) for candidate in sorted(losers)],
    )


def delete_shadows_for_files(conn: sqlite3.Connection, config_hash: str, paths: Iterable[str]) -> None:
    """Remove the records of the symbols in *paths*: the rows of these files go, or a parse writes them again."""
    if not _table_exists(conn):
        return
    conn.executemany(
        "DELETE FROM shadowed_symbols WHERE config_hash = ? AND path = ?", [(config_hash, path) for path in paths],
    )


def files_to_store_again(
    conn: sqlite3.Connection, config_hash: str, position_of: Callable[[str], Position | None],
) -> set[str]:
    """Return the files whose units must be stored again, so that the right candidate has each row.

    *position_of* gives the place of the owner of a file in the claim order,
    or None for a file without an owner.  For each USR with a wrong row or
    with no row, the answer holds the file of the candidate that must have
    it, and the file of the one that has it now.  The store of the two in the
    claim order gives the row and the records of a full run.  The other
    candidates stay as they are: hundreds of units can open one C++ namespace
    or declare one function.
    """
    if not _table_exists(conn):
        return set()
    best: dict[str, tuple[Candidate, Position]] = {}
    for row in conn.execute(
        "SELECT usr, path, is_definition, is_weak, is_tentative FROM shadowed_symbols WHERE config_hash = ?",
        (config_hash,),
    ):
        candidate = Candidate(*row)
        position = position_of(candidate.path)
        if position is None:
            continue
        rival = best.get(candidate.usr)
        if rival is None or _comes_first(candidate, position, *rival):
            best[candidate.usr] = candidate, position
    rows = stored_rows(conn, config_hash, best)
    files: set[str] = set()
    for usr, (candidate, position) in best.items():
        holder = rows.get(usr)
        if holder is None:
            files.add(candidate.path)
        elif _comes_first(candidate, position, holder, position_of(holder.path)):
            files |= {candidate.path, holder.path}
    return files


def _comes_first(candidate: Candidate, position: Position, other: Candidate, other_position: Position | None) -> bool:
    """Say if a full run gives the row to *candidate* and not to *other*."""
    if candidate.strength != other.strength:
        return candidate.strength > other.strength
    return other_position is not None and position < other_position


def delete_shadows_for_build(conn: sqlite3.Connection, config_hash: str) -> None:
    """Delete the records of *config_hash*: the build goes, or its record starts again."""
    if _table_exists(conn):
        conn.execute("DELETE FROM shadowed_symbols WHERE config_hash = ?", (config_hash,))
