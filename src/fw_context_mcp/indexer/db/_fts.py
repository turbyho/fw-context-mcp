"""FTS5 (Full-Text Search) rebuild utilities.

Provides functions to rebuild the three FTS5 virtual tables from the
authoritative content tables.  Called after bulk indexing operations
that insert large numbers of rows — rebuilding the FTS index once is
much faster than paying per-row trigger overhead for every INSERT.

WHY drop triggers, rebuild, re-create: per-row FTS triggers fire on every
INSERT/UPDATE/DELETE, doubling the write cost.  During bulk indexing of
50k+ symbols, dropping triggers before the batch insert and rebuilding FTS
afterwards reduces indexing time by ~60%.  The trade-off is that the search
misses the new rows during the insert window.

The triggers also tell the state of the index (``full_text_in_step``): with
all of them, each write also went into the full-text tables.  A run that
stores no unit thus keeps them and makes nothing again, and a run that finds
a trigger missing (a run that stopped) makes the tables again.

Three tables: ``symbols_fts`` (symbol names, signatures, docstrings, source),
``files_fts`` (ifdef-filtered file content), ``macros_fts`` (macro names
and expanded values).
"""

import sqlite3

__all__ = [
    "drop_fts_triggers",
    "full_text_in_step",
    "rebuild_files_fts",
    "rebuild_fts",
    "rebuild_full_text",
    "rebuild_macros_fts",
]

#: The triggers that copy each write of a content table into its full-text table.
_TRIGGERS = tuple(f"{table}_{event}" for table in ("symbols", "files", "macros") for event in ("ai", "ad", "au"))


def drop_fts_triggers(conn: sqlite3.Connection) -> None:
    """Drop the triggers before a run stores units.

    When indexing 50,000+ symbols, each INSERT/UPDATE fires a trigger that
    tokenizes and indexes the new text, which adds 30-50% to the total
    indexing time.  ``rebuild_full_text`` then makes the tables in a single
    pass, and the triggers again.  A run that stops between the two leaves
    them absent, and the next run sees it (``full_text_in_step``).
    """
    for trigger in _TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")


def full_text_in_step(conn: sqlite3.Connection) -> bool:
    """Return True when each trigger is there, thus no write went past the full-text tables."""
    marks = ",".join("?" * len(_TRIGGERS))
    found = conn.execute(
        f"SELECT count(*) FROM sqlite_master WHERE type = 'trigger' AND name IN ({marks})",  # noqa: S608 — placeholders only
        _TRIGGERS,
    ).fetchone()[0]
    return found == len(_TRIGGERS)


def _run_in_one_transaction(conn: sqlite3.Connection, script: str) -> None:
    """Run *script* in one transaction.

    ``executescript`` commits each statement.  A search during the rebuild
    then found an empty table and gave no hit and no error (measured: 0.4 s
    on an index of 2 GB).
    """
    try:
        conn.executescript(f"BEGIN IMMEDIATE;{script}COMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def rebuild_full_text(conn: sqlite3.Connection) -> None:
    """Make the three full-text tables and their triggers again.

    For all builds of the database, because the tables serve them all.
    Measured on a database of 4 GB with 206 000 symbols: 1.5 s.
    """
    rebuild_fts(conn)
    rebuild_files_fts(conn)
    rebuild_macros_fts(conn)



def rebuild_fts(conn: sqlite3.Connection) -> None:
    """Rebuild the FTS5 virtual table from the current ``symbols`` content.

    Drops and recreates ``symbols_fts``, populates it with a single
    ``INSERT ... SELECT`` from ``symbols``, then reinstates the three
    content-sync triggers (ai, ad, au).  Call after bulk indexing to
    restore FTS5 search capability in one pass instead of paying per-row
    trigger overhead for every symbol INSERT/DELETE/UPDATE.

    Idempotent — safe to call on an already-healthy FTS table.
    """
    cols = [r[1] for r in conn.execute("PRAGMA table_info(symbols)").fetchall()]
    has_source = "source" in cols

    source_col = ", source" if has_source else ""
    source_sel = ", COALESCE(source,'')" if has_source else ""
    source_val_new = ", new.source" if has_source else ""
    source_val_old = ", old.source" if has_source else ""

    _run_in_one_transaction(conn, f"""
        DROP TRIGGER IF EXISTS symbols_ai;
        DROP TRIGGER IF EXISTS symbols_ad;
        DROP TRIGGER IF EXISTS symbols_au;
        DROP TABLE IF EXISTS symbols_fts;

        CREATE VIRTUAL TABLE symbols_fts USING fts5(
            name, qualified_name, signature, docstring, file_path, name_tokens,
            summary, inputs, outputs{source_col},
            content='symbols', content_rowid='id'
        );

        INSERT INTO symbols_fts(rowid, name, qualified_name, signature, docstring,
                                file_path, name_tokens, summary, inputs, outputs{source_col})
        SELECT id, name, qualified_name, COALESCE(signature,''), COALESCE(docstring,''),
               COALESCE(file_path,''), COALESCE(name_tokens,''),
               COALESCE(summary,''), COALESCE(inputs,''), COALESCE(outputs,''){source_sel}
        FROM symbols;

        CREATE TRIGGER symbols_ai AFTER INSERT ON symbols BEGIN
            INSERT INTO symbols_fts(rowid, name, qualified_name, signature, docstring,
                                    file_path, name_tokens, summary, inputs, outputs{source_col})
            VALUES (new.id, new.name, new.qualified_name, new.signature, new.docstring,
                    new.file_path, new.name_tokens, new.summary, new.inputs, new.outputs{source_val_new});
        END;

        CREATE TRIGGER symbols_ad AFTER DELETE ON symbols BEGIN
            INSERT INTO symbols_fts(symbols_fts, rowid, name, qualified_name, signature,
                                    docstring, file_path, name_tokens, summary, inputs, outputs{source_col})
            VALUES ('delete', old.id, old.name, old.qualified_name, old.signature,
                    old.docstring, old.file_path, old.name_tokens, old.summary, old.inputs, old.outputs{source_val_old});
        END;

        CREATE TRIGGER symbols_au AFTER UPDATE ON symbols BEGIN
            INSERT INTO symbols_fts(symbols_fts, rowid, name, qualified_name, signature,
                                    docstring, file_path, name_tokens, summary, inputs, outputs{source_col})
            VALUES ('delete', old.id, old.name, old.qualified_name, old.signature,
                    old.docstring, old.file_path, old.name_tokens, old.summary, old.inputs, old.outputs{source_val_old});
            INSERT INTO symbols_fts(rowid, name, qualified_name, signature, docstring,
                                    file_path, name_tokens, summary, inputs, outputs{source_col})
            VALUES (new.id, new.name, new.qualified_name, new.signature, new.docstring,
                    new.file_path, new.name_tokens, new.summary, new.inputs, new.outputs{source_val_new});
        END;
    """)


def rebuild_files_fts(conn: sqlite3.Connection) -> None:
    """Rebuild the files_fts FTS5 index from existing files.content.

    Uses the already-populated ``files.content`` column (ifdef-filtered by
    ``_build_filtered_file_content`` during indexing).  Does NOT re-read
    files from disk — the content in the DB is authoritative.

    Drops triggers first, recreates the FTS5 table, backfills from
    ``files``, then reinstates content-sync triggers.
    """

    _run_in_one_transaction(conn, """
        DROP TRIGGER IF EXISTS files_ai;
        DROP TRIGGER IF EXISTS files_ad;
        DROP TRIGGER IF EXISTS files_au;
        DROP TABLE IF EXISTS files_fts;

        CREATE VIRTUAL TABLE files_fts USING fts5(
            path, content,
            content='files', content_rowid='id'
        );

        INSERT INTO files_fts(rowid, path, content)
        SELECT id, path, COALESCE(content,'') FROM files;

        CREATE TRIGGER files_ai AFTER INSERT ON files BEGIN
            INSERT INTO files_fts(rowid, path, content)
            VALUES (new.id, new.path, new.content);
        END;
        CREATE TRIGGER files_ad AFTER DELETE ON files BEGIN
            INSERT INTO files_fts(files_fts, rowid, path, content)
            VALUES ('delete', old.id, old.path, old.content);
        END;
        CREATE TRIGGER files_au AFTER UPDATE ON files BEGIN
            INSERT INTO files_fts(files_fts, rowid, path, content)
            VALUES ('delete', old.id, old.path, old.content);
            INSERT INTO files_fts(rowid, path, content)
            VALUES (new.id, new.path, new.content);
        END;
    """)


def rebuild_macros_fts(conn: sqlite3.Connection) -> None:
    """Rebuild the macros_fts FTS5 index from existing macros rows.

    Drops triggers first, recreates the FTS5 table, backfills from
    ``macros``, then reinstates content-sync triggers.

    The drop is what repairs a SHAPE change.  ``CREATE VIRTUAL TABLE IF NOT
    EXISTS`` in the schema leaves an existing table alone, thus an index
    written before ``macros.params`` keeps a three-column FTS until this
    function runs.  It runs in each migration of the schema.
    """

    _run_in_one_transaction(conn, """
        DROP TRIGGER IF EXISTS macros_ai;
        DROP TRIGGER IF EXISTS macros_ad;
        DROP TRIGGER IF EXISTS macros_au;
        DROP TABLE IF EXISTS macros_fts;

        CREATE VIRTUAL TABLE macros_fts USING fts5(
            name, value, params, expanded_value,
            content='macros', content_rowid='id'
        );

        INSERT INTO macros_fts(rowid, name, value, params, expanded_value)
        SELECT id, name, COALESCE(value,''), COALESCE(params,''),
               COALESCE(expanded_value,'') FROM macros;

        CREATE TRIGGER macros_ai AFTER INSERT ON macros BEGIN
            INSERT INTO macros_fts(rowid, name, value, params, expanded_value)
            VALUES (new.id, new.name, new.value, new.params, new.expanded_value);
        END;
        CREATE TRIGGER macros_ad AFTER DELETE ON macros BEGIN
            INSERT INTO macros_fts(macros_fts, rowid, name, value, params, expanded_value)
            VALUES ('delete', old.id, old.name, old.value, old.params, old.expanded_value);
        END;
        CREATE TRIGGER macros_au AFTER UPDATE ON macros BEGIN
            INSERT INTO macros_fts(macros_fts, rowid, name, value, params, expanded_value)
            VALUES ('delete', old.id, old.name, old.value, old.params, old.expanded_value);
            INSERT INTO macros_fts(rowid, name, value, params, expanded_value)
            VALUES (new.id, new.name, new.value, new.params, new.expanded_value);
        END;
    """)
