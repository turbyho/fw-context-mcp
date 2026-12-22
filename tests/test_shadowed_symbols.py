"""A definition or a declaration that lost its row to another one comes back when the other one goes.

The index holds one row for each USR.  When two units define one function (a
weak definition of a library and the strong one of the application, or a
function in the middle of a move), one definition gets the row.  When that
definition goes, the unit of the other one did not change, and an
incremental run did not parse it: the function was then only a declaration,
or it had no row.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from fw_context_mcp.indexer import runner
from tests._index_dump import differences, dump_index
from tests._toolchains import write_compile_commands
from tests.test_random_changes import _index, _index_and_stop

pytestmark = pytest.mark.libclang

_HAL_H = "#pragma once\nvoid callback(void);\n"
_HAL_C = '#include "hal.h"\n__attribute__((weak)) void callback(void) { }\n'
_APP_C = '#include "hal.h"\nint app(void) { callback(); return 0; }\n'
_CALLBACK = "void callback(void) { app(); }\n"


class _Project:
    """A project of C units in *root*, with an incremental index."""

    def __init__(self, tmp_path: Path, toolchain, files: dict[str, str]) -> None:
        self.root = tmp_path / "project"
        self.root.mkdir()
        self.root = self.root.resolve()
        self.db_dir = tmp_path / "incremental"
        self._full = tmp_path / "full"
        for name, text in files.items():
            self.write(name, text)
        write_compile_commands(self.root / "compile_commands.json", [
            {"directory": str(self.root), "file": name, "arguments": toolchain.arguments(name)}
            for name in sorted(files) if name.endswith(".c")
        ])
        self.config_hash = self.index()

    def write(self, name: str, text: str) -> None:
        (self.root / name).write_text(text, encoding="utf-8")

    def index(self) -> str:
        return _index(self.root, self.db_dir)

    def place_of(self, name: str) -> tuple[str, int]:
        """The file of the row of the function *name*, and 1 for a definition."""
        conn = sqlite3.connect(self.db_dir / "index.db")
        try:
            return conn.execute("SELECT file_path, is_definition FROM symbols WHERE name = ?", (name,)).fetchone()
        finally:
            conn.close()

    def assert_equals_a_full_run(self) -> None:
        assert _index(self.root, self._full) == self.config_hash
        assert not differences(dump_index(self.db_dir, self.config_hash), dump_index(self._full, self.config_hash))


def _record_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return a list that gets the name of each unit that a run parses."""
    parsed: list[str] = []
    original = runner._parse_unit
    monkeypatch.setattr(runner, "_parse_unit", lambda unit, *args: parsed.append(unit.file.name) or original(unit, *args))
    return parsed


@pytest.fixture
def make_project(tmp_path: Path, sdk_toolchain):
    return lambda files: _Project(tmp_path, sdk_toolchain("arm-zephyr"), files)


@pytest.mark.parametrize("library", ["a_hal.c", "z_hal.c"])
def test_the_weak_definition_comes_back(make_project, library: str) -> None:
    """The weak definition loses as the first one (its row is replaced) and as the second one (it gets no row)."""
    project = make_project({"hal.h": _HAL_H, library: _HAL_C, "m_app.c": _APP_C + _CALLBACK})
    assert project.place_of("callback") == ("m_app.c", 1)
    project.write("m_app.c", _APP_C)
    project.index()
    assert project.place_of("callback") == (library, 1)
    project.assert_equals_a_full_run()


def test_the_weak_definition_comes_back_when_the_unit_leaves(make_project) -> None:
    project = make_project({"hal.h": _HAL_H, "hal.c": _HAL_C, "z_own.c": '#include "hal.h"\nvoid callback(void) { }\n'})
    database = project.root / "compile_commands.json"
    listings = [entry for entry in json.loads(database.read_text(encoding="utf-8")) if entry["file"] != "z_own.c"]
    database.write_text(json.dumps(listings), encoding="utf-8")
    project.index()
    assert project.place_of("callback") == ("hal.c", 1)
    project.assert_equals_a_full_run()


def test_the_first_of_two_equal_definitions_has_the_row(make_project) -> None:
    """A full run keeps the first one in the claim order, also when it came later."""
    text = '#include "hal.h"\nvoid callback(void) { }\n'
    project = make_project({"hal.h": _HAL_H, "a.c": '#include "hal.h"\n', "b.c": text})
    project.write("a.c", text)
    project.index()
    assert project.place_of("callback") == ("a.c", 1)
    project.assert_equals_a_full_run()


def test_a_function_that_moved_before_reindex_file_of_its_new_file(make_project) -> None:
    """``reindex_file`` of the new file keeps the row of the old file, and the next run parses only the old one."""
    from fw_context_mcp.indexer.compile_commands import parse
    from fw_context_mcp.indexer.config_hash import DEFAULT_TRANSIENT_DEFINES
    from fw_context_mcp.indexer.db import load_ownership, open_db
    from fw_context_mcp.mcp.handlers.maintenance import _reindex_parse_and_store

    project = make_project({"hal.h": _HAL_H, "a.c": _APP_C + _CALLBACK, "b.c": '#include "hal.h"\n'})
    project.write("a.c", _APP_C)
    project.write("b.c", '#include "hal.h"\nint app(void);\n' + _CALLBACK)
    conn = open_db(project.db_dir / "index.db")
    try:
        build = conn.execute("SELECT * FROM build_configs").fetchone()
        units = [unit for unit in parse(project.root / "compile_commands.json") if unit.file.name == "b.c"]
        _, result = _reindex_parse_and_store(
            conn, units, build, True, project.root, project.db_dir / "index.db", project.root / "b.c", [], [],
            DEFAULT_TRANSIENT_DEFINES, ownership=load_ownership(conn, project.config_hash),
        )
    finally:
        conn.close()
    assert "error" not in result
    project.index()
    assert project.place_of("callback") == ("b.c", 1)
    project.assert_equals_a_full_run()


def test_a_run_that_stops_before_the_definition_comes_back(make_project, monkeypatch) -> None:
    """The next run parses nothing in its loop, and the database alone tells it what is missing."""
    project = make_project({"hal.h": _HAL_H, "hal.c": _HAL_C, "z_app.c": _APP_C + _CALLBACK})
    project.write("z_app.c", _APP_C)
    monkeypatch.setattr(runner, "MANIFEST_CHECKPOINT_S", 0.0)

    def stop(*_args: object, **_kwargs: object) -> None:
        raise runner.IndexTerminated("the test stops the run")

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_settle_odr_merge", stop)
        with pytest.raises(runner.IndexTerminated):
            project.index()
    project.index()
    assert project.place_of("callback") == ("hal.c", 1)
    project.assert_equals_a_full_run()


def test_a_run_that_stops_between_the_two_definitions(make_project, monkeypatch) -> None:
    """``a.c`` got the row of ``b.c``, and the run stopped before ``b.c`` was stored: its definition must stay known."""
    text = '#include "hal.h"\nvoid callback(void) { }\n'
    project = make_project({"hal.h": _HAL_H, "a.c": '#include "hal.h"\n', "b.c": text})
    project.write("a.c", text)
    monkeypatch.setattr(runner, "MANIFEST_CHECKPOINT_S", 0.0)
    original = runner._process_unit
    stored: list[str] = []

    def store(unit, *args, **kwargs):
        if len(stored) == 2:
            raise runner.IndexTerminated("the test stops the run")
        stored.append(unit.file.name)
        return original(unit, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_process_unit", store)
        with pytest.raises(runner.IndexTerminated):
            project.index()
    assert stored == ["a.c", "a.c"], "the loop stored a.c, and the end of the run stored it again before b.c"
    project.index()
    project.assert_equals_a_full_run()
    project.write("a.c", '#include "hal.h"\n')
    project.index()
    assert project.place_of("callback") == ("b.c", 1)


def test_a_copy_of_an_analysed_function_does_not_take_its_row(make_project) -> None:
    """An LLM analysis of the function once made the store of the copy move the row to the copy."""
    text = '#include "hal.h"\nvoid callback(void) { }\n'
    project = make_project({"hal.h": _HAL_H, "a.c": text, "b.c": '#include "hal.h"\n'})
    conn = sqlite3.connect(project.db_dir / "index.db")
    try:
        conn.execute(
            "INSERT INTO llm_analysis (symbol_id, summary, inputs, outputs, model, analyzed_at) "
            "SELECT id, 's', 'i', 'o', 'm', '2026-01-01' FROM symbols WHERE name = 'callback'",
        )
        conn.commit()
    finally:
        conn.close()
    project.write("b.c", text)
    project.index()
    assert project.place_of("callback") == ("a.c", 1)
    project.write("b.c", '#include "hal.h"\n')
    project.index()
    assert project.place_of("callback") == ("a.c", 1)


def test_a_declaration_comes_back(make_project) -> None:
    """``a.c`` and ``b.c`` declare a function of a library, and ``a.c`` has the row."""
    library = "int library(int);\n"
    project = make_project({
        "a.c": library + "int a(void) { return library(1); }\n", "b.c": library + "int b(void) { return library(2); }\n",
    })
    project.write("a.c", "int a(void) { return 1; }\n")
    project.index()
    assert project.place_of("library") == ("b.c", 0)
    project.assert_equals_a_full_run()


def test_one_change_parses_one_other_unit(make_project, monkeypatch) -> None:
    """Many units declare one function.  Only the first of them must give the row, and not each of them."""
    library = "int library(int);\n"
    project = make_project({
        f"u{number}.c": library + f"int f{number}(void) {{ return library({number}); }}\n" for number in range(8)
    })
    parsed = _record_parses(monkeypatch)
    project.write("u0.c", "int f0(void) { return 0; }\n")
    project.index()
    assert parsed == ["u0.c", "u1.c"]
    project.assert_equals_a_full_run()


def test_a_unit_that_fails_at_the_end_of_the_run_keeps_its_rows(make_project, monkeypatch) -> None:
    """``a.c`` must be stored again and its parse fails; ``m.c`` must not replace the other rows of ``a.c``."""
    declarations = "#pragma once\nvoid callback(void);\nvoid start(void);\n"
    text = '#include "hal.h"\n'
    project = make_project({
        "hal.h": declarations, "a.c": text + "void start(void) { }\n__attribute__((weak)) void callback(void) { }\n",
        "m.c": "void start(void);\nvoid callback(void);\n__attribute__((weak)) void callback(void) { start(); }\n",
        "z.c": text + "void callback(void) { }\n",
    })
    original = runner._parse_unit
    monkeypatch.setattr(runner, "_parse_unit", lambda unit, *args: (
        ("skipped", None, None, None) if unit.file.name == "a.c" else original(unit, *args)
    ))
    project.write("z.c", text)
    project.index()
    assert project.place_of("start") == ("a.c", 1)
    monkeypatch.setattr(runner, "_parse_unit", original)
    project.index()
    assert project.place_of("callback") == ("a.c", 1)
    project.assert_equals_a_full_run()


def test_a_unit_that_an_older_version_stored_makes_the_record_incomplete(make_project, monkeypatch) -> None:
    """An older MCP server can still run after an upgrade: its store replaces a row and records nothing."""
    project = make_project({"hal.h": _HAL_H, "hal.c": _HAL_C, "z_app.c": _APP_C + _CALLBACK})
    conn = sqlite3.connect(project.db_dir / "index.db")
    try:
        conn.execute("DELETE FROM shadowed_symbols")
        conn.execute("UPDATE owner_units SET shadows = NULL WHERE owner_path = 'z_app.c'")
        conn.commit()
    finally:
        conn.close()
    parsed = _record_parses(monkeypatch)
    project.write("z_app.c", _APP_C)
    project.index()
    assert parsed == ["hal.c", "z_app.c"]
    project.assert_equals_a_full_run()


def test_a_stopped_upgrade_goes_on(make_project, monkeypatch) -> None:
    """The units that the stopped run parsed have their record, and the next run parses the others."""
    project = make_project({"hal.h": _HAL_H, "hal.c": _HAL_C, "z_app.c": _APP_C + _CALLBACK})
    conn = sqlite3.connect(project.db_dir / "index.db")
    try:
        conn.execute("UPDATE owner_units SET shadows = NULL")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(runner, "MANIFEST_CHECKPOINT_S", 0.0)
    assert "stopped" in _index_and_stop(project.root, project.db_dir, 1, monkeypatch)
    parsed = _record_parses(monkeypatch)
    project.index()
    assert parsed == ["z_app.c"]
    project.assert_equals_a_full_run()


def test_an_index_without_the_record_parses_each_unit_one_time(make_project, monkeypatch) -> None:
    """An index of an older version does not know which definitions lost."""
    project = make_project({"hal.h": _HAL_H, "hal.c": _HAL_C, "z_app.c": _APP_C + _CALLBACK})
    conn = sqlite3.connect(project.db_dir / "index.db")
    try:
        conn.execute("DROP TABLE shadowed_symbols")
        conn.execute("ALTER TABLE owner_units DROP COLUMN shadows")
        conn.commit()
    finally:
        conn.close()
    parsed = _record_parses(monkeypatch)
    project.index()
    assert parsed == ["hal.c", "z_app.c"]
    parsed.clear()
    project.index()
    assert parsed == []
    project.assert_equals_a_full_run()
