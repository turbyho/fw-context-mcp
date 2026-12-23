"""The two steps of the index run for one unit, for tests that index a unit without a run."""
from __future__ import annotations

from pathlib import Path
from typing import Any


def store_unit(
    conn, unit, config_hash: str, root: Path, *, result: Any = None, index_refs: bool = False, **kwargs: Any,
) -> tuple[int, int, list[dict]]:
    """Parse *unit* and store it, or store *result*, an ``ExtractionResult`` that the test made."""
    from fw_context_mcp.indexer._odr import load_type_decisions
    from fw_context_mcp.indexer._prepare import prepare_result, prepare_unit
    from fw_context_mcp.indexer.ops import store_symbols_for_unit

    if result is None:
        prepared = prepare_unit(
            unit, root, with_refs=index_refs, skip_files=None,
            decisions=load_type_decisions(conn, config_hash), build_dir_patterns=None,
        )
    else:
        prepared = prepare_result(unit, result, root)
    return store_symbols_for_unit(conn, unit, config_hash, root, index_refs=index_refs, prepared=prepared, **kwargs)


def store_texts_of(conn, unit, config_hash: str, root: Path) -> int:
    """Parse *unit* for the texts of its files, and store the texts that the index needs."""
    from fw_context_mcp.indexer._prepare import texts_of_unit
    from fw_context_mcp.indexer.ops import store_texts

    texts = texts_of_unit(unit, root, skip_files=None, build_dir_patterns=None)
    assert texts is not None, f"libclang cannot parse {unit.file}"
    return store_texts(conn, config_hash, root, unit.file.resolve(), texts)
