"""A file that left the build leaves the index, also when a large library left.

The step that deletes such files had a limit: when more than 20 % of the
files were outside the build, it deleted none, in every run.  The limit was
a guess that the list of the files of the build was not complete.  The text
of a library that left stayed in the full-text index, and ``search_content``
gave code that the build does not compile.

The run now knows if the list is complete, and the limit applies only when
it is not.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from fw_context_mcp.indexer import asm, runner, symbols
from tests._toolchains import write_compile_commands

pytestmark = pytest.mark.libclang

UNITS = [f"u{i}.c" for i in range(10)]
#: The units that stay when the library of six units leaves the build.
KEPT = UNITS[:4]
ABORTED = "Coverage purge aborted"


class Project:
    """Ten units, each with a header of its own, and the index of one build."""

    def __init__(self, root: Path, toolchain, *, headers: bool = True) -> None:
        self.root = root
        self.toolchain = toolchain
        root.mkdir()
        for i, name in enumerate(UNITS):
            include = f'#include "l{i}.h"\n' if headers else ""
            (root / name).write_text(f"{include}int fn{i}(void) {{ return {i}; }}\nint call{i}(void) {{ return fn{i}(); }}\n", encoding="utf-8")
            if headers:
                (root / f"l{i}.h").write_text(f"#pragma once\n#define LIMIT{i} {i}\nint fn{i}(void);\n", encoding="utf-8")

    def build(self, names: Sequence[str]) -> None:
        write_compile_commands(self.root / "compile_commands.json", [
            {"directory": str(self.root), "file": name, "arguments": self.toolchain.arguments(name)}
            for name in names
        ])

    def index(self, database: str = "index") -> None:
        runner.run(
            compile_commands=self.root / "compile_commands.json",
            db_path=self.root / database / "index.db", project_root=self.root, project_id="p" * 32,
            index_refs=True,
        )

    def query(self, sql: str, *args: object, database: str = "index") -> list[tuple]:
        conn = sqlite3.connect(self.root / database / "index.db")
        try:
            return [tuple(row) for row in conn.execute(sql, args)]
        finally:
            conn.close()

    def files(self, database: str = "index") -> set[str]:
        return {path for (path,) in self.query("SELECT path FROM files", database=database)}

    def found(self, word: str) -> list[tuple]:
        """The files whose text the full-text search finds."""
        return self.query("SELECT path FROM files_fts WHERE files_fts MATCH ?", word)

    def entries(self) -> list[dict]:
        (path,) = (self.root / "index").glob("manifest.*.json")
        return json.loads(path.read_text(encoding="utf-8"))["entries"]


@pytest.fixture
def toolchain(sdk_toolchain):
    return sdk_toolchain("arm-zephyr")


@pytest.fixture
def project(tmp_path: Path, toolchain) -> Project:
    made = Project((tmp_path / "project").resolve(), toolchain)
    made.build(UNITS)
    made.index()
    assert len(made.files()) == 20, "each unit and each header has a row"
    return made


def test_a_library_of_most_files_leaves_the_search(project: Project):
    """12 of 20 files leave: the index is the one of a first run on the smaller build."""
    project.build(KEPT)
    project.index()

    assert project.found("fn7") == []
    assert project.found("fn1") != []
    project.index("fresh")
    assert project.files() == project.files("fresh")
    for table in ("symbols", "macros", "refs"):
        count = f"SELECT COUNT(*) FROM {table}"  # noqa: S608 — a fixed name
        rows = project.query(count, database="fresh")
        assert rows > [(0,)], f"{table}: the check needs rows"
        assert project.query(count) == rows, table


def test_a_library_that_comes_back_is_in_the_search_again(project: Project):
    project.build(KEPT)
    project.index()
    project.build(UNITS)
    project.index()

    assert len(project.files()) == 20
    assert project.found("fn7") != []


def test_a_build_without_headers_lets_its_units_go(tmp_path: Path, toolchain):
    """Units that include nothing give a complete list too."""
    project = Project((tmp_path / "plain").resolve(), toolchain, headers=False)
    project.build(UNITS)
    project.index()
    project.build(KEPT)
    project.index()

    assert project.files() == set(KEPT)


def test_a_header_list_of_a_fatal_parse_deletes_no_library(project: Project, caplog):
    """The headers go away for a time: each parse stops at the missing header, and the texts stay."""
    away = project.root / "away"
    away.mkdir()
    for i in range(1, 10):
        (project.root / f"l{i}.h").rename(away / f"l{i}.h")
    with caplog.at_level(logging.WARNING):
        project.index()

    assert [e["headers"] for e in project.entries()].count([]) == 9, "the lists are too short"
    assert ABORTED in caplog.text
    assert len(project.files()) == 20


def test_a_fatal_parse_of_one_listing_counts_for_a_file_listed_twice(tmp_path: Path, toolchain):
    """The row of a file has the result of its last listing: a good second listing hid the fatal parse of the first."""
    project = Project((tmp_path / "twice").resolve(), toolchain, headers=False)
    names = [f"library{i}.h" for i in range(6)]
    for name in names:
        (project.root / name).write_text("#pragma once\n", encoding="utf-8")
    includes = "".join(f'#include "{name}"\n' for name in names)
    (project.root / "u0.c").write_text(
        f"#ifdef WITH_LIBRARY\n{includes}#endif\nint fn0(void) {{ return 0; }}\n", encoding="utf-8",
    )

    def listing(*flags: str) -> dict[str, object]:
        return {"directory": str(project.root), "file": "u0.c", "arguments": [*toolchain.arguments("u0.c"), *flags]}

    # The order of the parses follows the flags hash.  Several plain
    # listings make sure that one of them comes after the one that fails.
    write_compile_commands(project.root / "compile_commands.json", [
        listing("-DWITH_LIBRARY"), *(listing(f"-DPLAIN={i}") for i in range(6)),
    ])
    project.index()
    assert len(project.files()) == 7
    away = project.root / "away"
    away.mkdir()
    for name in names:
        (project.root / name).rename(away / name)
    project.index()

    assert project.query("SELECT parse_fatal FROM files WHERE path = 'u0.c'") == [(0,)], "the check needs this case"
    assert [e.get("parse_fatal", False) for e in project.entries()].count(True) == 1
    assert len(project.files()) == 7

    # A run that parses nothing keeps the state of the entry.
    project.index()
    assert len(project.files()) == 7


def test_reindex_file_stores_the_fatal_state(project: Project):
    """``reindex_file`` writes the entry of the unit too, for the next index run."""
    from fw_context_mcp.indexer.compile_commands import parse
    from fw_context_mcp.indexer.config_hash import DEFAULT_TRANSIENT_DEFINES
    from fw_context_mcp.indexer.db import load_ownership, open_db
    from fw_context_mcp.mcp.handlers.maintenance import _reindex_parse_and_store

    source = project.root / "u0.c"
    good = source.read_text(encoding="utf-8")
    units = [unit for unit in parse(project.root / "compile_commands.json") if unit.file.name == "u0.c"]
    for text, fatal in ((f'#include "gone.h"\n{good}', True), (good, False)):
        source.write_text(text, encoding="utf-8")
        conn = open_db(project.root / "index" / "index.db")
        try:
            build = conn.execute("SELECT * FROM build_configs").fetchone()
            _, result = _reindex_parse_and_store(
                conn, units, build, False, project.root, project.root / "index" / "index.db", source, [], [],
                DEFAULT_TRANSIENT_DEFINES, ownership=load_ownership(conn, build["config_hash"]),
            )
        finally:
            conn.close()
        assert "error" not in result
        (entry,) = (e for e in project.entries() if e["file"] == "u0.c")
        assert entry.get("parse_fatal", False) is fatal


def test_a_unit_without_a_header_list_deletes_no_library(project: Project, monkeypatch, caplog):
    """A unit that does not parse has a mark: its entry can differ from its rows."""
    project.build(KEPT)
    (project.root / "u0.c").write_text('#include "l0.h"\nint fn0(void) { return 5; }\n', encoding="utf-8")
    real = symbols.extract_all

    def extract(unit, *args, **kwargs):
        if unit.file.name == "u0.c":
            raise RuntimeError("no parse")
        return real(unit, *args, **kwargs)

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(symbols, "extract_all", extract)
        project.index()
        assert ABORTED in caplog.text
        assert len(project.files()) == 20

    # The next run parses the unit, and then the list is complete.
    project.index()
    assert len(project.files()) == 8


def test_an_assembly_unit_that_fails_deletes_no_library(project: Project, monkeypatch, caplog):
    """A failed assembly unit names none of its files."""
    (project.root / "start.S").write_text(".global asm_entry\nasm_entry:\n  nop\n", encoding="utf-8")
    project.build([*KEPT, "start.S"])
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING):
        patch.setattr(asm, "preprocess", lambda unit: None)
        project.index()
        assert ABORTED in caplog.text
        assert len(project.files()) == 20

    project.index()
    assert len(project.files()) == 9
