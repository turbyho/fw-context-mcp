"""A new version opens the database of an index run that stopped.

A run drops the triggers of the full-text tables before it stores units, and
makes the tables and the triggers again after the last unit.  The schema of
the new version makes the triggers first.  A backfill of the migration then
wrote through them into a table without these rows, SQLite raised "database
disk image is malformed", and no version of fw-context could open the
database any more.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from fw_context_mcp.indexer.db import (
    CURRENT_SCHEMA_VERSION,
    drop_fts_triggers,
    full_text_in_step,
    open_db,
    transaction,
    upsert_build_config,
    upsert_file,
    upsert_project,
)


@pytest.mark.parametrize("backfill", ["name_tokens = ''", "file_path = ''"])
def test_the_database_of_a_stopped_first_run_opens(tmp_path: Path, backfill: str):
    path = tmp_path / "index.db"
    conn = open_db(path)
    with transaction(conn):
        upsert_project(conn, "p", "p", "/p")
        upsert_build_config(conn, "h", "p", "/p/compile_commands.json")
        file_id = upsert_file(conn, "h", "a.c", "c", False, 0.0)
    drop_fts_triggers(conn)
    conn.execute(
        "INSERT INTO symbols (config_hash, file_id, file_path, name_tokens, usr, name, qualified_name, kind, line, col,"
        " end_line, is_definition) VALUES ('h', ?, 'a.c', 'uart init', 'u', 'uart_init', 'uart_init', 'function', 1, 1, 1, 1)",
        (file_id,),
    )
    conn.execute(f"UPDATE symbols SET {backfill}")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    conn = open_db(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert conn.execute("SELECT name FROM symbols_fts WHERE symbols_fts MATCH 'uart'").fetchall()
        assert conn.execute("SELECT file_path, name_tokens FROM symbols").fetchone()[:] == ("a.c", "uart init")
        assert full_text_in_step(conn)
    finally:
        conn.close()
