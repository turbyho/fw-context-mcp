"""``_prepare.prepare_unit`` gives plain data, and the store needs nothing else."""
from __future__ import annotations

import pickle
from pathlib import Path

import pytest

from fw_context_mcp.indexer.compile_commands import parse
from fw_context_mcp.indexer.db import open_db, transaction, upsert_build_config, upsert_project
from fw_context_mcp.path_key import canonical_path
from tests._toolchains import Toolchain, write_compile_commands

SOURCES = {
    "own.h": (
        "/* own */\n#ifdef NOPE\nint dead(void);\n#endif\n"
        "typedef int (*handler_t)(int);\nstatic inline int own_f(int a) { return a; }\n"
    ),
    "other.h": "#define OTHER 2\nstatic inline int other_f(void) { return OTHER; }\n",
    "text.h": "/* only text */\n",
    "main.cpp": (
        '#include "own.h"\n#include "other.h"\n#include "text.h"\n'
        "struct base { virtual int run() { return 0; } };\n"
        "struct derived : base { int run() override { return own_f(1); } };\n"
        "template <typename T> T twice(T v) { return v + v; }\n"
        "static handler_t handlers[] = { own_f };\n"
        "int main_f() {\n#ifdef NOPE\n  dead();\n#endif\n"
        "  derived d;\n  auto f = [] { return other_f(); };\n"
        "  return handlers[0](1) + twice(2) + d.run() + f();\n}\n"
    ),
}


@pytest.fixture
def unit(tmp_path: Path, toolchain: Toolchain):
    for name, text in SOURCES.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    write_compile_commands(tmp_path / "compile_commands.json", [
        {"directory": str(tmp_path), "file": "main.cpp", "arguments": toolchain.arguments("main.cpp", "-std=c++17")},
    ])
    (only,) = parse(tmp_path / "compile_commands.json")
    return only


def _prepare(unit, *skipped: str):
    from fw_context_mcp.indexer._prepare import prepare_unit

    return prepare_unit(
        unit, unit.directory, with_refs=True,
        skip_files={str(canonical_path(unit.directory / name)) for name in skipped},
        decisions=None, build_dir_patterns=None,
    )


def _stored(db_path: Path, unit, prepared) -> dict[str, list[tuple]]:
    from fw_context_mcp.indexer.ops import store_symbols_for_unit

    conn = open_db(db_path)
    try:
        with transaction(conn):
            upsert_project(conn, "pid", "p", str(unit.directory))
            upsert_build_config(conn, "ch", "pid", str(unit.directory / "compile_commands.json"))
        with transaction(conn):
            store_symbols_for_unit(
                conn, unit, "ch", unit.directory, index_refs=True, prepared=prepared, listing=("main.cpp", "f"),
            )
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in (
                "files", "symbols", "refs", "macros", "inheritance", "overrides", "slot_sites", "slot_sources",
                "internal_decls", "header_owners",
            )
        }
    finally:
        conn.close()


def test_a_copy_from_another_process_gives_the_same_rows(unit, tmp_path: Path):
    """The pickle is the form in which a process gives its result to another one."""
    prepared = _prepare(unit)
    copy = pickle.loads(pickle.dumps(prepared))
    assert copy == prepared
    rows = _stored(tmp_path / "a.db", unit, prepared)
    assert _stored(tmp_path / "b.db", unit, copy) == rows
    empty = [table for table, content in rows.items() if not content]
    assert not empty, f"the unit gives no row for {empty}, thus the test does not cover them"


def test_the_store_does_not_use_libclang(unit, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from clang import cindex as cx

    prepared = _prepare(unit)

    def refuse(*_args, **_kwargs):
        raise AssertionError("the store reads a parse")

    monkeypatch.setattr(cx.Index, "parse", refuse)
    monkeypatch.setattr(cx.Cursor, "get_children", refuse)
    monkeypatch.setattr(cx.TranslationUnit, "get_tokens", refuse)
    texts = {row[2]: row for row in _stored(tmp_path / "a.db", unit, prepared)["files"]}
    assert set(texts) == set(SOURCES)


def test_the_texts_leave_out_the_files_of_the_skip_set(unit):
    """The manifest still gets the record of each header."""
    prepared = _prepare(unit, "other.h")
    assert set(prepared.texts.files) == {"main.cpp", "own.h", "text.h"}
    assert {record["path"] for record in prepared.texts.headers} == {"own.h", "other.h", "text.h"}
    assert not prepared.source_is_skipped
    assert _prepare(unit, "main.cpp").source_is_skipped


def test_the_text_and_the_bodies_hold_only_the_code_that_compiles(unit):
    prepared = _prepare(unit)
    own = prepared.texts.files["own.h"]
    assert own.content is not None and own.content.splitlines()[:4] == ["/* own */", "", "", ""]
    assert own.has_code
    text = prepared.texts.files["text.h"]
    assert (text.content, text.has_code) == ("/* only text */\n", False)
    bodies = dict(zip((symbol.name for symbol in prepared.result.symbols), prepared.bodies, strict=True))
    assert "handlers[0](1)" in bodies["main_f"]
    assert "dead()" not in bodies["main_f"]


def test_only_the_named_texts_are_read(unit, monkeypatch: pytest.MonkeyPatch):
    from fw_context_mcp.indexer import _prepare as module

    read: list[str] = []
    token_lines = module._token_lines_of_file

    def record(tu, handle, size):
        read.append(Path(str(handle.name)).name)
        return token_lines(tu, handle, size)

    monkeypatch.setattr(module, "_token_lines_of_file", record)
    texts = module.texts_of_unit(
        unit, unit.directory, skip_files=None, build_dir_patterns=None, only={"text.h"},
    )
    assert texts is not None
    assert (set(texts.files), read) == ({"text.h"}, ["text.h"])
