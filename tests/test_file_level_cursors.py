"""The file-level cursors of a unit are read one time, and each walk gives what a walk from the root gives."""
from __future__ import annotations

import gc
import weakref
from pathlib import Path

import pytest

from fw_context_mcp.indexer.compile_commands import parse
from tests._toolchains import Toolchain, write_compile_commands

SOURCES = {
    "own.h": "#define OWN 1\nstruct own { struct { int a; } inner; };\nstatic inline int own_f(void) { return OWN; }\n",
    "other.h": "#define OTHER 2\nvoid weak_f(void) __attribute__((weak));\nstatic inline int other_f(void) { return OTHER; }\n",
    # Included in the body of a function: its cursors are not at the file level.
    "body.inc": "int in_body = own_f();\nresult += in_body;\n",
    "main.c": (
        '#include "own.h"\n#include "other.h"\n'
        "void weak_f(void) { }\n"
        'int main_f(void) {\n  int result = other_f();\n#include "body.inc"\n  return result;\n}\n'
    ),
}


@pytest.fixture
def unit(tmp_path: Path, toolchain: Toolchain):
    for name, text in SOURCES.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    write_compile_commands(tmp_path / "compile_commands.json", [
        {"directory": str(tmp_path), "file": "main.c", "arguments": toolchain.arguments("main.c")},
    ])
    (only,) = parse(tmp_path / "compile_commands.json")
    return only


def _parsed(unit):
    from clang import cindex as cx

    from fw_context_mcp.indexer.symbols import _get_index

    return _get_index().parse(
        str(unit.file), args=unit.clang_args, options=cx.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD,
    )


def _shape(cursors) -> list[tuple]:
    return [
        (c.kind, c.spelling, c.location.file.name if c.location.file else None, c.location.offset) for c in cursors
    ]


def _skip(unit, *names: str) -> frozenset[str]:
    from fw_context_mcp.path_key import canonical_path

    return frozenset(str(canonical_path(unit.directory / name)) for name in names)


def test_the_walk_without_a_skip_set_is_the_walk_from_the_root(unit):
    from fw_context_mcp.indexer._file_level import FileLevelCursors

    tu = _parsed(unit)
    cursors = FileLevelCursors(tu, unit.directory)
    assert cursors.own is cursors.all
    assert _shape(cursors.walk()) == _shape(tu.cursor.walk_preorder())


@pytest.mark.parametrize("names", [("own.h",), ("other.h",), ("body.inc",), ("own.h", "body.inc")])
def test_the_walk_leaves_out_the_files_of_the_skip_set(unit, names: tuple[str, ...]):
    """Also a file that is included in a body, thus below the file level."""
    from fw_context_mcp.indexer._file_level import FileLevelCursors

    tu = _parsed(unit)
    everything = _shape(tu.cursor.walk_preorder())
    found = _shape(FileLevelCursors(tu, unit.directory, _skip(unit, *names)).walk())
    left_out = [entry for entry in everything if entry[2] is not None and Path(entry[2]).name in names]
    assert left_out, "the unit has no cursor in the file, thus the test proves nothing"
    # No subtree of these sources goes into another file, thus the rest is
    # everything else, in the same order.
    assert found == [entry for entry in everything if entry not in left_out]


def test_the_index_of_a_unit_reads_the_file_level_one_time(unit, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The extraction and the text of the files take the same list."""
    from clang import cindex as cx

    from fw_context_mcp.indexer import runner
    from fw_context_mcp.indexer.db import open_db

    reads = 0
    get_children = cx.Cursor.get_children

    def counted(self):
        nonlocal reads
        reads += self.kind == cx.CursorKind.TRANSLATION_UNIT
        return get_children(self)

    monkeypatch.setattr(cx.Cursor, "get_children", counted)
    db_path = tmp_path / "index" / "index.db"
    db_path.parent.mkdir()
    runner.run(
        tmp_path / "compile_commands.json", db_path, project_root=tmp_path, index_refs=True,
        build_system="manual", record_git=False, project_id="p" * 32,
    )
    assert reads == 1
    conn = open_db(db_path)
    try:
        assert {"main_f", "other_f"} <= {row[0] for row in conn.execute("SELECT name FROM symbols")}
        assert conn.execute("SELECT COUNT(*) FROM files WHERE content != ''").fetchone()[0] == len(SOURCES)
    finally:
        conn.close()


def test_the_parse_is_free_without_the_garbage_collector(unit):
    """A parse of a large unit holds hundreds of megabytes, thus no reference cycle may keep it."""
    from fw_context_mcp.indexer.symbols import extract_all

    enabled = gc.isenabled()
    gc.disable()
    try:
        result = extract_all(unit, with_refs=True, return_tu=True)
        cursors = weakref.ref(result.cursors)
        del result
        assert cursors() is None
    finally:
        if enabled:
            gc.enable()


def test_a_weak_declaration_of_a_skipped_header_makes_the_definition_weak(unit):
    """The weak declaration is a fact of the object file, thus it comes from all cursors."""
    from fw_context_mcp.indexer.symbols import extract_all

    result = extract_all(unit, with_refs=True, return_tu=True, skip_files=set(_skip(unit, "other.h")))
    symbols = {symbol.name: symbol for symbol in result.symbols}
    assert "other_f" not in symbols
    assert symbols["weak_f"].is_weak
    assert not symbols["main_f"].is_weak
