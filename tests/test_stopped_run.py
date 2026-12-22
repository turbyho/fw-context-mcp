"""The run after a stopped run repairs what the stopped run left.

An index run stores each unit in its own transaction, and the manifest gets
the entries of the parsed units at a checkpoint and at the end.  A run that
stops before that leaves rows of the new text and entries of the old text.  When the text
goes back before the next run (a checkout of another branch and back), the
manifest agrees with the disk, and only the marks of the stopped run
(``runner._mark_units_to_parse``) tell that the rows do not.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from fw_context_mcp.indexer import runner
from tests._toolchains import write_compile_commands
from tests.test_random_changes import _index, _index_and_stop

pytestmark = pytest.mark.libclang

_API_H = "#pragma once\nint work(void);\n"
_A_C = '#include "api.h"\nint start(void) { return work(); }\n'
_B_C = '#include "api.h"\nint work(void) { return 42; }\n'


@pytest.fixture
def project(tmp_path: Path, sdk_toolchain) -> tuple[Path, Path]:
    """A project whose unit ``b.c`` defines ``work``, with its index: the root and the directory of the index."""
    root = tmp_path / "project"
    root.mkdir()
    root = root.resolve()
    for name, text in (("api.h", _API_H), ("a.c", _A_C), ("b.c", _B_C)):
        (root / name).write_text(text, encoding="utf-8")
    toolchain = sdk_toolchain("arm-zephyr")
    write_compile_commands(root / "compile_commands.json", [
        {"directory": str(root), "file": name, "arguments": toolchain.arguments(name)} for name in ("a.c", "b.c")
    ])
    db_dir = tmp_path / "index"
    _index(root, db_dir)
    return root, db_dir


def _definitions(db_dir: Path) -> dict[str, tuple[str, int]]:
    """The file of each function, and 1 when its row is a definition."""
    conn = sqlite3.connect(db_dir / "index.db")
    try:
        return {
            name: (path, is_definition) for name, path, is_definition in
            conn.execute("SELECT name, file_path, is_definition FROM symbols WHERE kind = 'function'")
        }
    finally:
        conn.close()


def _text(db_dir: Path, path: str) -> str:
    conn = sqlite3.connect(db_dir / "index.db")
    try:
        return conn.execute("SELECT content FROM files WHERE path = ?", (path,)).fetchone()[0]
    finally:
        conn.close()


def _marked_units(db_dir: Path) -> list[str]:
    manifest = json.loads(next(db_dir.glob("manifest.*.json")).read_text(encoding="utf-8"))
    return sorted(entry["file"] for entry in manifest["entries"] if entry.get("needs_reparse"))


def test_a_header_that_goes_back_after_a_stopped_run(project, monkeypatch) -> None:
    """The stopped run stored ``a.c`` with the new header, and did not reach ``b.c``, which defines ``work``."""
    root, db_dir = project
    expected = _definitions(db_dir)
    (root / "api.h").write_text(_API_H + "int only_on_the_branch(void);\n", encoding="utf-8")
    assert "stopped" in _index_and_stop(root, db_dir, 1, monkeypatch)
    assert "only_on_the_branch" in _definitions(db_dir), "the stopped run stored a.c"

    (root / "api.h").write_text(_API_H, encoding="utf-8")
    _index(root, db_dir)
    assert _definitions(db_dir) == expected == {"work": ("b.c", 1), "start": ("a.c", 1)}


def test_a_function_that_moves_back_after_a_stopped_run(project, monkeypatch) -> None:
    """``work`` moved to ``a.c``, which the run stored; ``b.c``, which it did not reach, defines it again."""
    root, db_dir = project
    expected = _definitions(db_dir)
    (root / "a.c").write_text(_A_C + "int work(void) { return 42; }\n", encoding="utf-8")
    (root / "b.c").write_text('#include "api.h"\n', encoding="utf-8")
    assert "stopped" in _index_and_stop(root, db_dir, 1, monkeypatch)
    assert _definitions(db_dir)["work"] == ("a.c", 1)

    (root / "a.c").write_text(_A_C, encoding="utf-8")
    (root / "b.c").write_text(_B_C, encoding="utf-8")
    _index(root, db_dir)
    assert _definitions(db_dir) == expected


def test_a_unit_that_the_branch_does_not_build(project, monkeypatch) -> None:
    """``b.c`` left the build, and the run stopped after ``a.c`` and before it took the rows of ``b.c`` away.

    The declaration in the changed header replaced the definition of
    ``work``.  The entry of ``b.c`` agrees with the disk when it comes back.
    """
    root, db_dir = project
    expected = _definitions(db_dir)
    database = root / "compile_commands.json"
    listings = database.read_text(encoding="utf-8")
    database.write_text(
        json.dumps([entry for entry in json.loads(listings) if entry["file"] != "b.c"]), encoding="utf-8",
    )
    (root / "api.h").write_text(_API_H + "int only_on_the_branch(void);\n", encoding="utf-8")
    original = runner._settle_left

    def settle(index: int, *args) -> None:
        if index == 1:
            raise runner.IndexTerminated("the test stops the run")
        original(index, *args)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_settle_left", settle)
        with pytest.raises(runner.IndexTerminated):
            _index(root, db_dir)
    assert _definitions(db_dir)["work"] == ("api.h", 0)

    database.write_text(listings, encoding="utf-8")
    (root / "api.h").write_text(_API_H, encoding="utf-8")
    _index(root, db_dir)
    assert _definitions(db_dir) == expected


def test_a_checkpoint_keeps_the_units_that_the_stopped_run_stored(project, monkeypatch) -> None:
    """After a checkpoint only the units that the run did not reach have the mark, and the next run parses only them."""
    root, db_dir = project
    monkeypatch.setattr(runner, "MANIFEST_CHECKPOINT_S", 0.0)
    (root / "api.h").write_text(_API_H + "int more(void);\n", encoding="utf-8")
    assert "stopped" in _index_and_stop(root, db_dir, 1, monkeypatch)
    assert _marked_units(db_dir) == ["b.c"]

    parsed: list[str] = []
    original = runner._parse_unit
    monkeypatch.setattr(runner, "_parse_unit", lambda unit, *args: parsed.append(unit.file.name) or original(unit, *args))
    _index(root, db_dir)
    assert parsed == ["b.c"]


def test_a_run_that_ends_leaves_no_mark(project) -> None:
    """A mark that stays makes each later run parse the unit again."""
    root, db_dir = project
    (root / "api.h").write_text(_API_H + "int more(void);\n", encoding="utf-8")
    _index(root, db_dir)
    assert _marked_units(db_dir) == []


def test_a_listing_that_leaves_marks_no_other_listing(project) -> None:
    """``a.c`` had two listings.  The one that stays did not change, thus no parse removes a mark from it."""
    root, db_dir = project
    database = root / "compile_commands.json"
    one = json.loads(database.read_text(encoding="utf-8"))
    database.write_text(json.dumps([one[0], *one]), encoding="utf-8")
    _index(root, db_dir)
    database.write_text(json.dumps(one), encoding="utf-8")
    _index(root, db_dir)
    assert _marked_units(db_dir) == []


def test_the_text_of_a_header_whose_owner_left_before_a_checkpoint(project, monkeypatch) -> None:
    """The checkpoint of the stopped run holds no entry of ``z.c``, which left the build and owned ``only.h``."""
    root, db_dir = project
    (root / "only.h").write_text("#pragma once\n#ifdef SELECT\nstruct only_z { int a; };\n#endif\n", encoding="utf-8")
    (root / "a.c").write_text('#include "only.h"\n' + _A_C, encoding="utf-8")
    (root / "z.c").write_text('#define SELECT\n#include "only.h"\nint z(void) { return 0; }\n', encoding="utf-8")
    database = root / "compile_commands.json"
    listings = json.loads(database.read_text(encoding="utf-8"))
    of_z = {**listings[0], "file": "z.c", "arguments": [*listings[0]["arguments"][:-1], "z.c"]}
    database.write_text(json.dumps([*listings, of_z]), encoding="utf-8")
    _index(root, db_dir)
    assert "only_z" in _text(db_dir, "only.h")

    monkeypatch.setattr(runner, "MANIFEST_CHECKPOINT_S", 0.0)
    database.write_text(json.dumps(listings), encoding="utf-8")
    (root / "b.c").write_text(_B_C + "int more_b(void) { return 1; }\n", encoding="utf-8")
    original = runner._settle_left

    def settle(index: int, *args) -> None:
        if index == 2:
            raise runner.IndexTerminated("the test stops the run")
        original(index, *args)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_settle_left", settle)
        with pytest.raises(runner.IndexTerminated):
            _index(root, db_dir)
    _index(root, db_dir)
    assert _text(db_dir, "only.h") == "#pragma once\n\n\n\n"


def test_a_run_stops_when_it_cannot_write_the_marks(project, monkeypatch) -> None:
    """Without the marks a later stop could leave an index that no run repairs, thus no row comes before them."""
    from fw_context_mcp.indexer import manifest

    root, db_dir = project
    expected = _definitions(db_dir)
    (root / "api.h").write_text(_API_H + "int more(void);\n", encoding="utf-8")

    def refuse(*_args: object) -> None:
        raise PermissionError("the disk refuses the write")

    monkeypatch.setattr(manifest, "save", refuse)
    with pytest.raises(PermissionError):
        _index(root, db_dir)
    assert _definitions(db_dir) == expected
