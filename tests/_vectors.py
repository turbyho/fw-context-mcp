"""Write rows into the table of the search by meaning without the embedding step."""
from __future__ import annotations

import json
from typing import Any


def add_to_search(conn: Any, rows: list[tuple[int, int, str, list[float]]]) -> None:
    """Insert ``(symbol_id, chunk_index, config_hash, vector)`` rows into ``vec_symbols`` and commit.

    For a test of a reader of the table: the index run fills the table from
    ``embeddings``, and such a test needs no vectors there.
    """
    conn.executemany(
        "INSERT INTO vec_symbols(rowid, embedding, config_hash, symbol_id, chunk_index) VALUES (?, ?, ?, ?, ?)",
        [
            (symbol_id * 1_000_000 + chunk_index, json.dumps(vector), config_hash, symbol_id, chunk_index)
            for symbol_id, chunk_index, config_hash, vector in rows
        ],
    )
    conn.commit()
