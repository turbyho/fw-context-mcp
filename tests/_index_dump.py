"""The whole content of an index, in a form that two indexes of one source text have in common.

A test of an incremental run compares its index with the index of a full run
over the same text.  The dump reads each table of the database, and not a
list of tables: a new table is then in the comparison with no change here.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

from fw_context_mcp.indexer.manifest import tu_arguments

#: The columns that tell when or in which order a row came, and not what it says.
_COLUMNS_OF_THE_RUN = frozenset({
    "id", "mtime", "created_at", "first_indexed_at", "updated_at", "analyzed_at",
    "description", "git_head", "compile_commands_path",
})

#: ``odr_unit_places`` holds what the parse of a unit read, to decide which
#: units a later run parses again.  A unit that a run did not parse keeps
#: the files of its last parse, thus an incremental index can name a file
#: more, and a run then parses one unit too many.  A file less is a defect:
#: a later change would not parse the unit.
_UNIT_PLACES = "odr_unit_places"

#: The suffixes of the files of the build in the manifest: they tell which
#: files can change the index.  An incremental run keeps the suffix of a
#: header that left the build, and one suffix more is harmless.
_SUFFIXES = "suffixes"

#: The parts of the dump of which :func:`differences` reports only a missing entry.
_CAN_HOLD_MORE = frozenset({_UNIT_PLACES, _SUFFIXES})

Dump = dict[str, Counter[str]]


def dump_index(db_dir: Path, config_hash: str) -> Dump:
    """Return the rows of each table of the index in *db_dir*, its manifest, and the state of its full-text tables.

    An id is not in the dump.  A column that holds the id of a file, of a
    symbol or of a reference gives the row that the id names.
    """
    conn = sqlite3.connect(db_dir / "index.db")
    conn.row_factory = sqlite3.Row
    try:
        dump = _tables(conn)
        dump["full-text"] = Counter(_full_text_problems(conn))
    finally:
        conn.close()
    manifest = json.loads((db_dir / f"manifest.{config_hash}.json").read_text(encoding="utf-8"))
    dump["manifest"] = Counter(_manifest(manifest))
    dump[_SUFFIXES] = Counter([*manifest["tu_extensions"], *manifest["header_extensions"]])
    dump["marker"] = Counter(path.name for path in db_dir.glob(f"index_run.{config_hash}.*"))
    return dump


def differences(found: Dump, expected: Dump) -> str:
    """Return the rows that only one of the two dumps holds, as text; an empty text when the two are equal."""
    lines: list[str] = []
    for table in sorted(found.keys() | expected.keys()):
        extra = found.get(table, Counter()) - expected.get(table, Counter())
        missing = expected.get(table, Counter()) - found.get(table, Counter())
        if table not in _CAN_HOLD_MORE:
            lines += [f"{table}: extra   {row[:400]}" for row in sorted(extra)[:5]]
        lines += [f"{table}: missing {row[:400]}" for row in sorted(missing)[:5]]
    return "\n".join(lines)


def _tables(conn: sqlite3.Connection) -> Dump:
    names = {
        "file_id": {row["id"]: row["path"] for row in conn.execute("SELECT id, path FROM files")},
        "symbol_id": {row["id"]: row["usr"] for row in conn.execute("SELECT id, usr FROM symbols")},
        "ref_id": {
            row["id"]: tuple(row)[1:] for row in conn.execute(
                "SELECT id, to_usr, from_file, from_line, from_col, ref_kind, slot_index, from_usr FROM refs",
            )
        },
    }

    def text(row: sqlite3.Row) -> str:
        cells: list[tuple[str, object]] = []
        for column in row.keys():
            if column in _COLUMNS_OF_THE_RUN:
                continue
            value = row[column]
            if column in names:
                value = names[column].get(value, f"no row {value}")
            elif column == "pagerank":
                # The sum of floats depends on the order of the edges.
                value = round(value or 0.0, 4)
            cells.append((column, value))
        return repr(cells)

    tables = [
        row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if "_fts" not in row["name"] and not row["name"].startswith(("vec_", "sqlite_"))
    ]
    dump = {
        table: Counter(text(row) for row in conn.execute(f"SELECT * FROM {table}"))  # noqa: S608 — a name of the schema
        for table in tables if table != _UNIT_PLACES
    }
    if _UNIT_PLACES in tables:
        dump[_UNIT_PLACES] = Counter(_unit_places(conn))
    return dump


def _unit_places(conn: sqlite3.Connection) -> list[str]:
    """Return an entry for each unit, for each file and for each template of ``odr_unit_places``."""
    entries = []
    for row in conn.execute(f"SELECT * FROM {_UNIT_PLACES}"):  # noqa: S608 — a fixed name
        unit = (row["config_hash"], row["unit_path"], row["unit_flags_hash"])
        entries.append(repr(unit))
        entries += [repr((*unit, column, key)) for column in ("file_keys", "template_keys") for key in json.loads(row[column])]
    return entries


def _full_text_problems(conn: sqlite3.Connection) -> list[str]:
    """Return an entry for each full-text table that does not agree with the table that it indexes."""
    problems = []
    for table in ("symbols_fts", "files_fts", "macros_fts"):
        try:
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES ('integrity-check', 1)")  # noqa: S608 — a fixed name
        except sqlite3.DatabaseError as exc:
            problems.append(f"{table}: {exc}")
    return problems


def _manifest(manifest: dict) -> list[str]:
    """Return an entry for each listing and for each header of *manifest*."""
    listings = [
        repr((
            entry["file"], entry["directory"], tu_arguments(manifest, entry), entry["source_hash"], entry["flags_hash"],
            sorted(entry.get("headers") or ()), bool(entry.get("needs_reparse")),
        ))
        for entry in manifest["entries"]
    ]
    headers = [repr((name, sorted(record.items()))) for name, record in manifest["headers"].items()]
    return [*listings, *headers]
