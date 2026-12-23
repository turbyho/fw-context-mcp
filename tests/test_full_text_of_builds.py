"""Each index run leaves the full-text index in step with its rows, also in a run over several builds.

A run over several builds made the full-text index one time, after its last
build.  A run that stopped left each finished build with the stamp "full"
and an old full-text index: the search missed the new symbols and found the
deleted ones.  Without a stop, a finished build waited for the LLM analysis
of all others.

The triggers of the content tables keep the full-text index in step.  A run
that stores units drops them for speed, and the missing triggers tell that
the index must be made again.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from fw_context_mcp.indexer import _postprocess, _run_marker, runner
from fw_context_mcp.indexer.db import drop_fts_triggers, full_text_in_step, open_db, rebuild_full_text
from fw_context_mcp.indexer.runner import IndexTerminated
from tests._toolchains import write_compile_commands

pytestmark = pytest.mark.libclang

PROJECT = "p" * 32


@pytest.fixture
def project(tmp_path: Path, sdk_toolchain) -> Path:
    """Two builds, ``one`` and ``two``, each with a unit of its own and one that both compile."""
    toolchain = sdk_toolchain("arm-zephyr")
    root = (tmp_path / "project").resolve()
    root.mkdir()
    (root / "both.c").write_text("int in_both(void) { return 0; }\n", encoding="utf-8")
    for variant in ("one", "two"):
        (root / f"{variant}.c").write_text(f"int {variant}_old(void) {{ return 1; }}\n", encoding="utf-8")
        (root / variant).mkdir()
        write_compile_commands(root / variant / "compile_commands.json", [
            {"directory": str(root), "file": name, "arguments": [*toolchain.arguments(name), f"-DBUILD_{variant}"]}
            for name in (f"{variant}.c", "both.c")
        ])
    return root


def _run(root: Path, variant: str, **kwargs) -> str:
    return runner.run(
        compile_commands=root / variant / "compile_commands.json", db_path=root / "index" / "index.db",
        project_root=root, project_id=PROJECT, variant=variant, **kwargs,
    )


def _sweep(root: Path, monkeypatch, run=None) -> tuple[int, SimpleNamespace]:
    """Run the real sweep of ``fw-context index`` over the two builds."""
    from fw_context_mcp.cli import _index
    from fw_context_mcp.indexer.build import BuildConfig, BuildVariant

    builds = [(name, "", root / name / "compile_commands.json", "") for name in ("one", "two")]
    monkeypatch.setattr(_index, "_discover_existing_cc", lambda *a: builds)
    monkeypatch.setattr(_index, "_post_index_optimize", lambda *a: None)
    if run is not None:
        monkeypatch.setattr(runner, "run", run)
    args = SimpleNamespace(build=False)
    build = BuildConfig(variants=[BuildVariant(name="one"), BuildVariant(name="two")])
    code = _index._run_multi(
        args, SimpleNamespace(build=build), root, PROJECT, root / "index" / "index.db", "",
        {"vendor_paths": [], "project_paths": [], "project_root": root, "project_id": PROJECT},
    )
    return code, args


def _found(root: Path, word: str) -> list[str]:
    """The files of the symbols that the full-text search finds, and "gone" for a row without a symbol."""
    conn = open_db(root / "index" / "index.db")
    try:
        return [row[0] or "gone" for row in conn.execute(
            "SELECT s.file_path FROM symbols_fts f LEFT JOIN symbols s ON s.id = f.rowid WHERE symbols_fts MATCH ?",
            (f'name:"{word}"',),
        )]
    finally:
        conn.close()


def _in_step(root: Path) -> bool:
    conn = open_db(root / "index" / "index.db")
    try:
        return full_text_in_step(conn) and _postprocess.fts_inconsistencies(conn) == []
    finally:
        conn.close()


def _change(root: Path, variant: str) -> None:
    (root / f"{variant}.c").write_text(f"int {variant}_new(void) {{ return 1; }}\n", encoding="utf-8")


def _count_rebuilds(monkeypatch) -> list[str]:
    made: list[str] = []
    original = _postprocess.rebuild_full_text
    monkeypatch.setattr(_postprocess, "rebuild_full_text", lambda conn: (made.append("made"), original(conn))[1])
    return made


@pytest.mark.parametrize("stopped_in", ["before the first unit", "in the post-processing"])
def test_a_sweep_that_stops_leaves_the_finished_build_searchable(project, monkeypatch, stopped_in):
    assert _sweep(project, monkeypatch)[0] == 0
    _change(project, "one")
    _change(project, "two")
    original = runner.run

    def stop_in_the_second(**kwargs):
        if kwargs["variant"] == "one":
            return original(**kwargs)
        if stopped_in == "before the first unit":
            raise IndexTerminated("the test stops the run")
        monkeypatch.setattr(_postprocess, "_STEPS", [("purge_missing", _stop, None)])
        return original(**kwargs)

    def _stop(*_args: object) -> None:
        raise IndexTerminated("the test stops the run")

    code, _args = _sweep(project, monkeypatch, stop_in_the_second)

    assert code == 143
    assert _found(project, "one_new") == ["one.c"]
    assert _found(project, "one_old") == []


def test_the_first_build_is_searchable_before_the_second_one_runs(project, monkeypatch):
    """The LLM analysis of the second build can take hours."""
    assert _sweep(project, monkeypatch)[0] == 0
    _change(project, "one")
    original, seen = runner.run, []

    def look(**kwargs):
        if kwargs["variant"] == "two":
            seen.extend(_found(project, "one_new"))
        return original(**kwargs)

    assert _sweep(project, monkeypatch, look)[0] == 0
    assert seen == ["one.c"]


def test_a_run_without_a_change_keeps_the_full_text_index(project, monkeypatch):
    assert _sweep(project, monkeypatch)[0] == 0
    made = _count_rebuilds(monkeypatch)
    assert _sweep(project, monkeypatch)[0] == 0
    assert made == []
    assert _in_step(project)

    _change(project, "two")
    assert _sweep(project, monkeypatch)[0] == 0
    assert made == ["made"], "one build changed"
    assert _found(project, "two_new") == ["two.c"]
    assert _in_step(project)


def test_a_file_that_leaves_an_unchanged_build_leaves_the_search(project):
    """The listing that left removes rows, and no unit of the run is parsed."""
    import json

    _run(project, "one")
    database = project / "one" / "compile_commands.json"
    entries = json.loads(database.read_text(encoding="utf-8"))
    database.write_text(json.dumps([entry for entry in entries if entry["file"] != "one.c"]), encoding="utf-8")
    _run(project, "one", purge_max_missing_percent=100)
    assert _found(project, "one_old") == []
    assert _in_step(project)


def test_the_run_after_a_stopped_run_makes_the_index_again(project):
    """The stopped run dropped the triggers, and the next run finds nothing to parse."""
    _run(project, "one")
    conn = open_db(project / "index" / "index.db")
    drop_fts_triggers(conn)
    conn.execute("UPDATE symbols SET name = 'renamed' WHERE name = 'one_old'")
    conn.commit()
    conn.close()
    assert _found(project, "renamed") == []
    _run(project, "one")
    assert _found(project, "renamed") == ["one.c"]
    assert _in_step(project)


@pytest.mark.parametrize("trigger", ["symbols_ai", "files_au", "macros_ad"])
def test_one_absent_trigger_is_an_index_to_do(project, trigger):
    """A run can stop between two of the three tables."""
    _run(project, "one")
    conn = open_db(project / "index" / "index.db")
    conn.execute(f"DROP TRIGGER {trigger}")
    conn.commit()
    assert not full_text_in_step(conn)
    conn.close()
    _run(project, "one")
    assert _in_step(project)


_DAMAGE = {
    "an entry without a row": "INSERT INTO symbols_fts(rowid, name) VALUES (999999, 'ghost')",
    "no entries": "INSERT INTO files_fts(files_fts) VALUES ('delete-all')",
    "no structure record": "DELETE FROM files_fts_data WHERE id = 10",
}


@pytest.mark.parametrize("sweep", [False, True])
@pytest.mark.parametrize("damage", _DAMAGE.values(), ids=_DAMAGE)
def test_a_damaged_index_is_made_again_by_a_run_without_a_change(project, monkeypatch, caplog, damage, sweep):
    """The triggers are there.  The first UPDATE of a file wrote into the damaged table, and each run stopped."""
    assert _sweep(project, monkeypatch)[0] == 0
    conn = open_db(project / "index" / "index.db")
    conn.execute(damage)
    conn.commit()
    conn.close()
    assert not _in_step(project)
    if sweep:
        assert _sweep(project, monkeypatch)[0] == 0
    else:
        _run(project, "one")
    assert _in_step(project)
    assert "The full-text index is damaged, and this run makes it again" in caplog.text


def test_a_stop_in_the_repair_leaves_the_marker_of_the_build(project, monkeypatch):
    """Only the marker tells that a run is necessary: nothing of the build changed."""
    config_hash = _run(project, "one")
    conn = open_db(project / "index" / "index.db")
    conn.execute(_DAMAGE["no entries"])
    conn.commit()
    conn.close()

    def stop(_conn: object) -> None:
        raise IndexTerminated("the test stops the run")

    monkeypatch.setattr(_postprocess, "rebuild_full_text", stop)
    with pytest.raises(IndexTerminated):
        _run(project, "one")
    assert _run_marker.rows_unseen(project / "index", config_hash)


def test_a_search_during_the_rebuild_reads_the_old_index(project):
    """Each statement had its own commit, thus a search found an empty table and gave no hit."""
    _run(project, "one")
    path = project / "index" / "index.db"
    writer, reader = open_db(path), open_db(path)
    hits: list[int] = []

    def look() -> int:
        try:
            hits.append(reader.execute("SELECT count(*) FROM symbols_fts WHERE symbols_fts MATCH 'one_old'").fetchone()[0])
        except sqlite3.OperationalError as error:
            hits.append(-1 if "no such table" in str(error) else 1)
        return 0

    try:
        writer.set_progress_handler(look, 50)
        rebuild_full_text(writer)
    finally:
        writer.set_progress_handler(None, 0)
        writer.close()
        reader.close()
    assert len(hits) > 5
    assert set(hits) == {1}


def test_a_rebuild_that_fails_leaves_the_old_index(project, monkeypatch):
    from fw_context_mcp.indexer.db import _fts

    _run(project, "one")
    conn = open_db(project / "index" / "index.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            _fts._run_in_one_transaction(conn, "DROP TABLE files_fts; SELECT * FROM no_such_table;")
        assert not conn.in_transaction
    finally:
        conn.close()
    assert _in_step(project)


def test_a_build_that_fails_leaves_no_full_text_index_to_do(project, monkeypatch):
    """The failed build is the last one, thus no other build makes the index again."""
    assert _sweep(project, monkeypatch)[0] == 0
    _change(project, "one")
    _change(project, "two")
    original = runner.run

    def fail_in_the_second(**kwargs):
        if kwargs["variant"] == "two":
            monkeypatch.setattr(_postprocess, "_STEPS", [("fts5", _fail, None)])
        return original(**kwargs)

    def _fail(*_args: object) -> None:
        raise RuntimeError("the test fails the build")

    assert _sweep(project, monkeypatch, fail_in_the_second)[0] == 1
    assert _in_step(project)
    assert _found(project, "one_new") == ["one.c"]


def test_a_migration_after_a_stopped_run_makes_each_index_again(project):
    """The schema of the new version makes the triggers again, and the entries of the stopped run stay absent."""
    _run(project, "one")
    path = project / "index" / "index.db"
    conn = open_db(path)
    drop_fts_triggers(conn)
    conn.execute("UPDATE files SET content = 'text_of_the_stopped_run' WHERE path = 'one.c'")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    conn = open_db(path)
    try:
        assert conn.execute(
            "SELECT count(*) FROM files_fts WHERE files_fts MATCH 'text_of_the_stopped_run'"
        ).fetchone()[0] == 1
    finally:
        conn.close()
