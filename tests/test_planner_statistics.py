"""The statistics of the query planner come from all rows of an index, not from a sample.

``PRAGMA optimize`` reads a sample from the start of each index.  The index
of ``refs`` on the caller starts with the references that have no caller
(``from_usr`` is NULL): thousands of equal keys.  The statistics then said
that one caller has more than a thousand rows, and the planner did not use
the index.  Each step of a call graph query read each reference of the
build, and one query took 147 s on a real project.

The answers were correct, thus only the statistics and the plan show the
defect.  The tests look at these two, and not at a time.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pytest

from fw_context_mcp.indexer.db import insert_refs_batch, open_db, refresh_statistics, walk_recursive
from tests._paging import CH, PROJECT_ID, make_project, symbol_row
from tests.test_reindex_each_build import two_builds  # noqa: F401  (fixture)

# The sample of PRAGMA optimize holds about 2000 rows.
NO_CALLER = 6000
CALLERS = 1000
CALLS_OF_EACH = 4


def _refs(config_hash: str, path: str) -> list[tuple]:
    """References with no caller, then a chain in which each function calls the next one, at some places."""
    rows: list[tuple] = [
        (config_hash, f"c:@v{i}", path, i + 1, None, "ref", None, 0, 1) for i in range(NO_CALLER)
    ]
    for i in range(CALLERS):
        rows += [
            (config_hash, f"c:@F@f{i + 1}", path, 10_000 + i, f"c:@F@f{i}", "call", None, col, 1)
            for col in range(CALLS_OF_EACH)
        ]
    return rows


def _rows_of_a_caller(db_path: Path) -> int:
    """The number of references that the planner expects for one caller."""
    conn = open_db(db_path, skip_integrity_check=True)
    try:
        row = conn.execute("SELECT stat FROM sqlite_stat1 WHERE idx = 'idx_refs_from_usr'").fetchone()
    finally:
        conn.close()
    assert row is not None, "the index has no statistics"
    return int(row[0].split()[2])


def _sample_only(db_path: Path) -> None:
    """Give the database the statistics of an earlier version."""
    conn = open_db(db_path, skip_integrity_check=True)
    try:
        conn.execute("PRAGMA analysis_limit = 1000")
        conn.execute("ANALYZE")
    finally:
        conn.close()
    assert _rows_of_a_caller(db_path) > 1000, "the setup must have the defect"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """An index with the sampled statistics."""

    def _fill(conn, file_ids: list[int]) -> None:
        from fw_context_mcp.indexer.db import insert_symbols_batch

        insert_symbols_batch(conn, [
            symbol_row(file_ids[0], "src/f0.c", f"f{i}", f"f{i}", f"c:@F@f{i}", i + 1) for i in range(CALLERS + 1)
        ])
        insert_refs_batch(conn, _refs(CH, "src/f0.c"))

    make_project(tmp_path, _fill)
    path = tmp_path / PROJECT_ID / "index.db"
    _sample_only(path)
    return path


def _optimize_of_the_cli(db_path: Path, tmp_path: Path) -> None:
    from fw_context_mcp.cli._index import _post_index_optimize

    _post_index_optimize(db_path, tmp_path, PROJECT_ID, "generic", argparse.Namespace(background=True))


def _optimize_of_the_daemon(db_path: Path, tmp_path: Path) -> None:
    from fw_context_mcp.mcp.daemon import _optimize_db

    _optimize_db(db_path.parent)


@pytest.mark.parametrize("optimize", [_optimize_of_the_cli, _optimize_of_the_daemon])
def test_an_index_run_repairs_the_statistics(db_path, tmp_path, optimize):
    """The end of an index run and the maintenance of the daemon replace the wrong value."""
    optimize(db_path, tmp_path)

    # The rows with no caller are one more key: the mean is a little higher.
    assert _rows_of_a_caller(db_path) <= CALLS_OF_EACH + NO_CALLER // CALLERS + 1


@pytest.mark.parametrize("optimize", [_optimize_of_the_cli, _optimize_of_the_daemon])
def test_an_error_gives_a_warning(db_path, tmp_path, optimize, monkeypatch, caplog):
    """The queries become slow, and only the log can tell the reason."""
    import sqlite3  # after fw_context_mcp: the import redirects it to pysqlite3

    from fw_context_mcp.indexer import db as db_mod

    def _fails(conn: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db_mod, "refresh_statistics", _fails)

    with caplog.at_level(logging.WARNING):
        optimize(db_path, tmp_path)

    assert any("ANALYZE failed" in record.getMessage() for record in caplog.records)


def test_reindex_file_repairs_the_statistics(two_builds):  # noqa: F811
    from fw_context_mcp.mcp.handlers.maintenance import reindex_file

    root, path = two_builds
    conn = open_db(path, skip_integrity_check=True)
    try:
        config_hash = conn.execute("SELECT config_hash FROM build_configs WHERE variant = 'a'").fetchone()[0]
        insert_refs_batch(conn, _refs(config_hash, "src/shared.c"))
        conn.commit()
    finally:
        conn.close()
    _sample_only(path)

    answer = reindex_file("src/only_a.c", project_root=str(root))

    assert "error" not in answer
    assert _rows_of_a_caller(path) < 100


@pytest.mark.parametrize("direction", ["callers", "callees"])
def test_a_step_of_the_walk_finds_the_rows_of_one_function(db_path, direction):
    """No step of the recursion reads all the references of the build."""
    conn = open_db(db_path, skip_integrity_check=True)
    try:
        refresh_statistics(conn)
        plans: list[str] = []

        class _Explain:
            """Gives each query to the connection, and keeps the plan of the walk."""

            def __getattr__(self, name: str) -> object:
                return getattr(conn, name)

            def execute(self, sql: str, params: object = ()) -> object:
                if "walk(usr" in sql:
                    plans.extend(row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))
                return conn.execute(sql, params)

        _rows, total = walk_recursive(_Explain(), CH, "f500", direction=direction, max_depth=3)
    finally:
        conn.close()

    assert total == 3
    column = {"callers": "to_usr", "callees": "from_usr"}[direction]
    steps = [plan for plan in plans if "idx_refs" in plan]
    assert steps
    assert all(f"config_hash=? AND {column}=?" in plan for plan in steps), steps
