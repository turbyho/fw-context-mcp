"""The owner of each header: the translation unit that stores its rows.

The index run parses the units in a fixed order (``claim_order``).  The
first unit that walks a header claims it: that unit writes the rows of the
header, and each later unit skips its subtree (``skip_files``).  A header
that a C unit and a C++ unit include, or that two units read with different
defines, has different rows for each unit.  Thus the owner decides the
content of the index.

The C++ units come first.  A header that the two languages read then has
the rows of C++: its C++ classes (often in an ``#ifdef __cplusplus`` block)
and the places of its types, which the ODR merge of the build reads
(``indexer/_odr.py``).  Before, the order of the paths decided, and a C
unit that came first gave such a header its C rows: no row of the class,
no merge, and the calls of the copies of the header lost their target.
The limit: a part of a header that only C reads (``#ifndef __cplusplus``)
has no rows when a C++ unit reads the header too.  Measured on four
projects of C and C++ (2026-11-03): 1, 24, 25 and 68 headers change their
owner, and their C and C++ declarations are the same.

An incremental run parses only the changed units.  Before these tables, its
skip set started empty, and the first changed unit claimed every header that
it walked, also the headers that an earlier, unchanged unit owns in a full
run.  It deleted and wrote again the rows of those headers in its own
context.  Measured on an ESP32 project: one edited unit rewrote 457 files and
8 973 embeddings, and the result was different from a full run.

Two tables keep the claims of the last run:

* ``header_owners`` — one row for each claimed file: its path and the unit
  that claimed it.  The key is the path, not ``files.id``: a unit can claim a
  header that has no ``files`` row (only forward declarations), and that
  claim must also stop a later unit.
* ``owner_units`` — one row for each unit whose claims are recorded, with
  the language of the unit (``CompilationUnit.language``): a unit that left
  the build keeps its position in the order, and its key does not tell its
  language (a ``.c`` file with ``-std=gnu++17`` is C++).  A unit that claims
  no file has no ``header_owners`` row.  Without this marker, a run cannot
  tell such a unit from a unit whose claims nobody recorded (an index from
  an older version).  A unit without the marker, or with no language, is
  parsed again.

A unit is the pair ``(path, flags_hash)``: compile_commands.json can list one
file more than once with different flags, and each listing claims files.

The tables are created when first used, not in ``_SCHEMA``:
``_derive_schema_version`` hashes the tables of ``_SCHEMA``, and a new table
there would set ``reindex_needed`` on every index.  An index without the
tables reads as "no claims recorded", and the next run parses each unit one
time.  An older version ignores the tables.

The writes of one unit occur in the transaction that stores its rows, thus
the claims and the rows always agree, also after a run that stopped.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from ...path_key import key_path

UnitKey = tuple[str, str]
"""``(normalized path, flags_hash)`` of one listing of compile_commands.json."""

_TABLES = (
    """CREATE TABLE IF NOT EXISTS header_owners (
        config_hash      TEXT NOT NULL,
        path             TEXT NOT NULL,
        owner_path       TEXT NOT NULL,
        owner_flags_hash TEXT NOT NULL,
        PRIMARY KEY (config_hash, path)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_header_owners_owner
        ON header_owners(config_hash, owner_path, owner_flags_hash)""",
    """CREATE TABLE IF NOT EXISTS owner_units (
        config_hash      TEXT NOT NULL,
        owner_path       TEXT NOT NULL,
        owner_flags_hash TEXT NOT NULL,
        language         TEXT,
        shadows          INTEGER,
        PRIMARY KEY (config_hash, owner_path, owner_flags_hash)
    )""",
)


def claim_order(unit: UnitKey, language: str) -> tuple[int, str, str]:
    """Return the key of *unit* in the order of the claims: the C++ units first, then the key of the listing.

    *language* is ``CompilationUnit.language`` (``"cpp"`` or ``"c"``).  Each
    reader of the order uses this key: the loop of the run, the position of
    a unit that left, the skip set of ``reindex_file`` and the first includer
    of a header.  One order everywhere, else a re-parse claims what a full
    run does not.
    """
    return (0 if language == "cpp" else 1, *unit)


@dataclass(frozen=True)
class Ownership:
    """The claims of one build, as the last run recorded them.

    *recorded* holds each unit whose claims are known, and *languages* the
    language of each of them.  *owned* gives the files that each recorded
    unit claimed.  A recorded unit that claimed nothing is in *recorded*
    and not in *owned*.

    *complete* holds each recorded unit whose store also recorded the
    symbols that lost their row (``_shadows.py``).  It is empty when an older
    version stored one unit of the build: that store can have replaced a row
    of each other unit without a record.  The run parses each unit that is
    not in it.
    """

    recorded: frozenset[UnitKey] = frozenset()
    owned: dict[UnitKey, frozenset[str]] = field(default_factory=dict)
    languages: dict[UnitKey, str] = field(default_factory=dict)
    complete: frozenset[UnitKey] = frozenset()

    def files_of(self, unit: UnitKey) -> frozenset[str]:
        """Return the files that *unit* claimed, empty when it claimed none."""
        return self.owned.get(unit, frozenset())

    @cached_property
    def _owner_by_path(self) -> dict[str, UnitKey]:
        # One map for all lookups: a caller asks for each header of a unit,
        # and a large build has hundreds of headers and of owners.
        return {path: unit for unit, paths in self.owned.items() for path in paths}

    def owner_of(self, path: str) -> UnitKey | None:
        """Return the listing that claimed *path*, or None when no listing did."""
        return self._owner_by_path.get(path)


def skip_form(paths: Iterable[str], project_root: Path) -> set[str]:
    """Return *paths* in the form of ``skip_files``: canonical, absolute, with the separator of the system.

    These tables hold index keys (``path_key.index_key``).  ``extract_all``
    compares ``str(canonical_path(...))`` of each cursor with
    ``skip_files``, and ``path_key.key_path`` gives that path for a key with
    no file system call.
    """
    return {str(key_path(path, project_root)) for path in paths}


def unclaimed(paths: Iterable[str], skip_files: set[str] | frozenset[str], project_root: Path) -> set[str]:
    """Return the normalized *paths* that are not in *skip_files*.

    A path in *skip_files* has an owner in this run: an earlier listing
    claimed it.
    """
    return {path for path in paths if str(key_path(path, project_root)) not in skip_files}


def number_listings(keys: Iterable[UnitKey]) -> list[UnitKey]:
    """Give each repeated ``(path, flags_hash)`` its own key, in the order of *keys*.

    compile_commands.json can list one file more than once with the same
    flags (only ``-o`` differs, and the flags hash drops it): Zephyr builds
    ``misc/empty_file.c`` so, and so does a CMake object library that two
    targets use.  The second listing claims nothing new, because the first
    one claimed its files.  With one key for the two, the claims of the
    second replaced the claims of the first, and the shared headers had no
    owner.  The second listing gets ``flags_hash#0002``, the third ``#0003``.
    """
    seen: dict[UnitKey, int] = {}
    numbered: list[UnitKey] = []
    for key in keys:
        seen[key] = seen.get(key, 0) + 1
        numbered.append(listing_key(key, seen[key]))
    return numbered


def listing_key(key: UnitKey, occurrence: int) -> UnitKey:
    """Return the key of the *occurrence*-th listing of *key* (1 for the first).

    The number has leading zeros: the keys sort as strings (the bisect of
    the run and ``files_claimed_before``), and ``#10`` sorted before ``#2``.
    """
    return key if occurrence == 1 else (key[0], f"{key[1]}#{occurrence:04d}")


def files_claimed_before(
    ownership: Ownership, unit: UnitKey, language: str, exclude: Iterable[UnitKey] = (),
) -> set[str]:
    """Return the files that the listings before *unit* (of *language*) in the claim order own.

    The claim order is ``claim_order``.  *exclude* holds listings that the
    caller parses again: their claims of the last run do not count, because
    the new parse gives them.
    """
    skip = set(exclude)
    position = claim_order(unit, language)
    claimed: set[str] = set()
    for owner, paths in ownership.owned.items():
        if claim_order(owner, ownership.languages[owner]) < position and owner not in skip:
            claimed.update(paths)
    return claimed


def _tables_exist(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('header_owners', 'owner_units')"
    ).fetchone()
    return row[0] == 2


def ensure_owner_tables(conn: sqlite3.Connection) -> None:
    """Create the two tables when they are not there, and the later columns in an older table.

    Plain ``execute`` calls, not ``executescript``: ``executescript`` commits
    the open transaction first, and a caller can be inside one.  The rows of
    an older table get no language, thus their units read as not recorded
    (``load_ownership``) and the next run parses them in the new order.
    """
    for statement in _TABLES:
        conn.execute(statement)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(owner_units)")}
    if "language" not in columns:
        conn.execute("ALTER TABLE owner_units ADD COLUMN language TEXT")
    if "shadows" not in columns:
        conn.execute("ALTER TABLE owner_units ADD COLUMN shadows INTEGER")


def load_ownership(conn: sqlite3.Connection, config_hash: str) -> Ownership:
    """Return the claims that the last runs recorded for *config_hash*.

    An index without the tables gives an empty result: no unit is recorded,
    thus the run parses each unit and records its claims.  So does a unit
    with no language (a table of an older version): without the language,
    its position in the claim order is not known, thus its claims are not
    either.
    """
    if not _tables_exist(conn):
        return Ownership()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(owner_units)")}
    if "language" not in columns:
        return Ownership()
    languages = {
        (row[0], row[1]): row[2]
        for row in conn.execute(
            "SELECT owner_path, owner_flags_hash, language FROM owner_units "
            "WHERE config_hash = ? AND language IS NOT NULL",
            (config_hash,),
        )
    }
    shadows = {
        (row[0], row[1]): row[2] for row in conn.execute(
            "SELECT owner_path, owner_flags_hash, shadows FROM owner_units WHERE config_hash = ?", (config_hash,),
        )
    } if "shadows" in columns else {}
    complete = frozenset() if None in shadows.values() else frozenset(unit for unit, done in shadows.items() if done)
    owned: dict[UnitKey, set[str]] = {}
    for row in conn.execute(
        "SELECT path, owner_path, owner_flags_hash FROM header_owners WHERE config_hash = ?",
        (config_hash,),
    ):
        if (row[1], row[2]) in languages:
            owned.setdefault((row[1], row[2]), set()).add(row[0])
    return Ownership(
        recorded=frozenset(languages),
        owned={unit: frozenset(paths) for unit, paths in owned.items()},
        languages=languages,
        complete=complete & languages.keys(),
    )


def record_claims(
    conn: sqlite3.Connection, config_hash: str, unit: UnitKey, paths: Iterable[str], language: str,
) -> None:
    """Record that *unit*, a unit of *language*, claimed *paths* in this run, and nothing else.

    The rows of the earlier claims of *unit* go first: a file that the unit
    does not claim now has no owner until a later unit claims it.  A file
    that another unit owned before moves to *unit* (``INSERT OR REPLACE``):
    the run gave it to *unit*, thus the earlier owner lost it.
    """
    ensure_owner_tables(conn)
    owner_path, owner_flags_hash = unit
    conn.execute(
        "DELETE FROM header_owners WHERE config_hash = ? AND owner_path = ? AND owner_flags_hash = ?",
        (config_hash, owner_path, owner_flags_hash),
    )
    conn.executemany(
        "INSERT OR REPLACE INTO header_owners (config_hash, path, owner_path, owner_flags_hash) "
        "VALUES (?, ?, ?, ?)",
        [(config_hash, path, owner_path, owner_flags_hash) for path in paths],
    )
    conn.execute(
        # shadows = 1: the store of the unit, in the same transaction, records
        # each symbol that gets no row (_shadows.py).
        "INSERT OR REPLACE INTO owner_units (config_hash, owner_path, owner_flags_hash, language, shadows) "
        "VALUES (?, ?, ?, ?, 1)",
        (config_hash, owner_path, owner_flags_hash, language),
    )


def forget_unit(conn: sqlite3.Connection, config_hash: str, unit: UnitKey) -> None:
    """Remove the claims and the marker of a unit that left the build."""
    if not _tables_exist(conn):
        return
    params = (config_hash, *unit)
    conn.execute(
        "DELETE FROM header_owners WHERE config_hash = ? AND owner_path = ? AND owner_flags_hash = ?",
        params,
    )
    conn.execute(
        "DELETE FROM owner_units WHERE config_hash = ? AND owner_path = ? AND owner_flags_hash = ?",
        params,
    )


def release_files(conn: sqlite3.Connection, config_hash: str, paths: Iterable[str]) -> None:
    """Remove the owner of *paths*: no unit of the build claims them now."""
    if not _tables_exist(conn):
        return
    conn.executemany(
        "DELETE FROM header_owners WHERE config_hash = ? AND path = ?",
        [(config_hash, path) for path in paths],
    )


def files_without_owner(conn: sqlite3.Connection, config_hash: str) -> set[str]:
    """Return the path of each file that has symbol or macro rows and no owner.

    A full run gives each such file an owner, or leaves it without rows.
    Thus a file in this set is a left-over: a run that stopped after a
    listing lost the file and before the next includer claimed it, or rows
    from a version without these tables.  The index run gives each one to
    its first includer (``runner._hand_over``).

    The rows of the assembly pass (``asm:``) and of the linker scripts
    (``ld:``) have no owner by design; the caller keeps only the files that
    a listing includes.
    """
    with_rows = {row[0] for row in conn.execute(_FILES_WITH_ROWS, (config_hash,))}
    if not with_rows or not _tables_exist(conn):
        return with_rows
    owned = {
        row[0]
        for row in conn.execute("SELECT path FROM header_owners WHERE config_hash = ?", (config_hash,))
    }
    return with_rows - owned


_FILES_WITH_ROWS = """
    SELECT f.path FROM files f
    WHERE f.config_hash = ?
      AND (EXISTS (SELECT 1 FROM symbols s WHERE s.file_id = f.id
                   AND s.usr NOT LIKE 'asm:%' AND s.usr NOT LIKE 'ld:%')
           OR EXISTS (SELECT 1 FROM macros m WHERE m.file_id = f.id))
"""


_WITHOUT_OWNER = """
    NOT EXISTS (SELECT 1 FROM header_owners o
                WHERE o.config_hash = files.config_hash AND o.path = files.path)"""


def mark_texts_without_owner(conn: sqlite3.Connection, config_hash: str, paths: Iterable[str]) -> None:
    """Mark the stored text of each file of *paths* that has no owner: its hash goes.

    A unit that includes a file and has no cursor in it does not own the
    file.  When no unit owns it, its text (``files.content``) is the text of
    the first unit that compiles a line of it.  A change of any unit that
    includes the file can change that answer: the text stayed the one of an
    earlier owner, and ``read_file`` and ``search_content`` gave code that no
    unit compiles.

    WHY the hash: a row with a text and without a hash says that the text is
    not proved, and the mark is in the transaction of the caller.  Thus a run
    that stops leaves it, and the next run finds it
    (:func:`texts_without_owner`).

    *paths* must hold the files that the unit owned, and not only the files
    that its manifest entry names: ``reindex_file`` and a checkpoint of a
    stopped run write an entry without a header that the unit still owns.
    """
    ensure_owner_tables(conn)
    conn.executemany(
        f"UPDATE files SET source_hash = '' WHERE config_hash = ? AND path = ? AND content != '' AND {_WITHOUT_OWNER}",
        [(config_hash, path) for path in paths],
    )


def texts_without_owner(conn: sqlite3.Connection, config_hash: str) -> set[str]:
    """Return the path of each file with the mark of :func:`mark_texts_without_owner` that still has no owner.

    Also a file without a text: a run that stopped in
    ``runner._settle_texts_without_owner`` leaves one.
    """
    if not _tables_exist(conn):
        return set()
    return {
        row[0] for row in conn.execute(
            f"SELECT path FROM files WHERE config_hash = ? AND source_hash = '' AND {_WITHOUT_OWNER}", (config_hash,),
        )
    }


def drop_rows_without_text(conn: sqlite3.Connection, config_hash: str, paths: Iterable[str]) -> None:
    """Remove the row of each file of *paths* that has no text, no symbol and no macro, as a full run has none.

    WHY not ``delete_orphan_files``: it keeps the row of a file of 0 bytes,
    because a source file of 0 bytes is a unit.  A header of 0 bytes is not.
    """
    conn.executemany(
        """DELETE FROM files WHERE config_hash = ? AND path = ? AND content = ''
           AND NOT EXISTS (SELECT 1 FROM symbols s WHERE s.file_id = files.id)
           AND NOT EXISTS (SELECT 1 FROM macros m WHERE m.file_id = files.id)""",
        [(config_hash, path) for path in paths],
    )


def delete_ownership_for_build(conn: sqlite3.Connection, config_hash: str) -> None:
    """Delete the claims of *config_hash*, for ``delete_build_data``."""
    if not _tables_exist(conn):
        return
    conn.execute("DELETE FROM header_owners WHERE config_hash = ?", (config_hash,))
    conn.execute("DELETE FROM owner_units WHERE config_hash = ?", (config_hash,))
