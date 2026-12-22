"""A symbol takes the vector that another build of the database has for the same text.

The variants and the images of a project compile mostly the same SDK, and a
change of one ``-D`` makes a new build of the same code.  The embedding step
asked the model for each symbol of each build.  No server: the embedder is a
fake.  Most tests write the rows directly; ``TestForcedRun`` runs the indexer.
"""
from __future__ import annotations

import itertools
from contextlib import nullcontext
from typing import Any
from unittest import mock

import pytest

from fw_context_mcp.config.settings import LLMConfig
from fw_context_mcp.indexer import _embedding, _postprocess, runner
from fw_context_mcp.indexer.db import (
    open_db,
    renew_embeddings,
    replace_file_data,
    transaction,
    upsert_build_config,
    upsert_file,
)
from fw_context_mcp.indexer.runner import IndexTerminated
from tests._toolchains import write_compile_commands

Connection = Any  # the pysqlite3 connection that open_db gives

FIRST, SECOND = "hash-deadbeef", "hash-second"


class _Embedder:
    """Gives each call vectors that no other call gives, and can stop the step after a count of texts."""

    _calls = itertools.count(1)

    name = "test-embed-model"
    max_tokens = 512
    document_settings = ""

    def __init__(self, dim: int = 8, stop_after: int | None = None) -> None:
        self.texts: list[str] = []
        self._dim = dim
        self._stop_after = stop_after

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self._stop_after is not None and len(self.texts) >= self._stop_after:
            raise IndexTerminated("the test stops the run")
        self.texts += texts
        call = float(next(self._calls))
        return [[call, *[1.0] * (self._dim - 1)] for _ in texts]


@pytest.fixture
def conn(populated_db: Connection) -> Connection:
    """A database with two builds and no symbols."""
    with transaction(populated_db):
        upsert_build_config(populated_db, SECOND, "proj-001", "/tmp/other/compile_commands.json", variant="second")
    return populated_db


def _add(conn: Connection, build: str, names: list[str], *, body: str = "{ }", is_project: int = 1) -> None:
    with transaction(conn):
        file_id = upsert_file(conn, build, "src/foo.cpp", "cpp", False, 0.0)
        conn.executemany(
            "INSERT INTO symbols (config_hash, file_id, file_path, usr, name, qualified_name, kind, line, col, end_line,"
            " is_definition, signature, docstring, is_project, source)"
            " VALUES (?, ?, 'src/foo.cpp', ?, ?, ?, 'function', 1, 1, 3, 1, 'void f()', '', ?, ?)",
            [(build, file_id, f"u_{name}", name, name, is_project, f"void {name}() {body}") for name in names],
        )


def _embed(conn: Connection, build: str, tmpdir, embedder: _Embedder | None = None) -> list[str]:
    """Run the step on *build*, and return the texts that the model got."""
    embedder = embedder or _Embedder()
    with mock.patch.object(_embedding, "get_embedder", return_value=embedder):
        _embedding._build_embeddings(conn, build, None, tmpdir)
    return embedder.texts


def _vectors(conn: Connection, build: str) -> dict[str, bytes]:
    return {
        row[0]: row[1] for row in conn.execute(
            "SELECT s.name, e.embedding FROM embeddings e JOIN symbols s ON s.id = e.symbol_id WHERE s.config_hash = ?",
            (build,),
        )
    }


def _in_vec0(conn: Connection, build: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM vec_symbols WHERE config_hash = ?", (build,)).fetchone()[0]


def _dimension(conn: Connection, build: str) -> int | None:
    return conn.execute("SELECT embedding_dim FROM build_configs WHERE config_hash = ?", (build,)).fetchone()[0]


def test_a_new_build_takes_the_vectors_of_an_equal_one(conn, tmpdir):
    _add(conn, FIRST, ["a", "b"])
    _add(conn, SECOND, ["a", "b", "c"])
    # A set: the first batch of a new database goes to the model twice, because
    # the table of the search has a default dimension.
    assert len(set(_embed(conn, FIRST, tmpdir))) == 2
    [text] = _embed(conn, SECOND, tmpdir)
    assert "function c" in text
    first, second = _vectors(conn, FIRST), _vectors(conn, SECOND)
    assert {name: second[name] for name in first} == first
    assert (_in_vec0(conn, SECOND), _dimension(conn, SECOND)) == (3, 8)
    assert _embed(conn, SECOND, tmpdir) == []


def test_a_build_with_only_known_texts_asks_for_nothing_and_is_complete(conn, tmpdir):
    _add(conn, FIRST, ["a", "b"])
    _add(conn, SECOND, ["a", "b"])
    _embed(conn, FIRST, tmpdir)
    assert _embed(conn, SECOND, tmpdir) == []
    assert (len(_vectors(conn, SECOND)), _in_vec0(conn, SECOND), _dimension(conn, SECOND)) == (2, 2, 8)


@pytest.mark.parametrize("change", [{"body": "{ return; }"}, {"is_project": 0}])
def test_another_text_is_embedded(conn, tmpdir, change):
    """``is_project`` selects the docstring of the description, and the content hash does not hold it."""
    _add(conn, FIRST, ["a"])
    _add(conn, SECOND, ["a"], **change)
    _embed(conn, FIRST, tmpdir)
    assert len(_embed(conn, SECOND, tmpdir)) == 1


def test_another_model_is_no_donor(conn, tmpdir):
    _add(conn, FIRST, ["a"])
    _add(conn, SECOND, ["a"])
    _embed(conn, FIRST, tmpdir)
    other = _Embedder()
    other.name = "another-model"
    assert len(_embed(conn, SECOND, tmpdir, other)) == 1


def test_a_vector_of_another_dimension_is_no_donor(conn, tmpdir):
    """The first build has vectors of 8 numbers, and the table of the search now holds 4."""
    _add(conn, FIRST, ["a"])
    _add(conn, SECOND, ["a"])
    _embed(conn, FIRST, tmpdir)
    from fw_context_mcp.indexer.db import init_vec_table

    init_vec_table(conn, 4, recreate=True)
    assert len(_embed(conn, SECOND, tmpdir, _Embedder(dim=4))) == 1
    assert _dimension(conn, SECOND) == 4


def test_two_builds_share_the_vectors_of_a_new_dimension(conn, tmpdir):
    """The first build makes the table of the search again; the second one still has the old dimension."""
    for build in (FIRST, SECOND):
        _add(conn, build, ["a"])
        _embed(conn, build, tmpdir)
    small = _Embedder(dim=4)
    small.name = "small-model"
    assert _embed(conn, FIRST, tmpdir, small)
    small.texts.clear()
    assert _embed(conn, SECOND, tmpdir, small) == []
    assert (_in_vec0(conn, SECOND), _dimension(conn, SECOND)) == (1, 4)


class TestForce:
    """``--force`` promises new vectors, for example after new weights under the same name of a model."""

    BEFORE, COMMAND = "2026-01-01 00:00:00", "2026-06-01 00:00:00"

    @staticmethod
    def _force(conn: Connection, build: str, tmpdir, embedder: _Embedder, since: str) -> list[str]:
        """Do what a forced run does with the vectors: the record at its start, and the step."""
        with transaction(conn):
            renew_embeddings(conn, since)
        ctx = {"config_hash": build, "llm_config": None, "db_dir": tmpdir, "force": True}
        with mock.patch.object(_embedding, "get_embedder", return_value=embedder):
            _postprocess._step_build_embeddings(conn, ctx)
        return embedder.texts

    @pytest.fixture
    def old(self, conn, tmpdir):
        """Two builds of 300 equal symbols, whose vectors are older than the command."""
        names = [f"f{number}" for number in range(300)]
        for build in (FIRST, SECOND):
            _add(conn, build, names)
            _embed(conn, build, tmpdir)
        conn.execute("UPDATE embeddings SET updated_at = ?", (self.BEFORE,))
        conn.commit()
        return conn

    def test_the_builds_of_one_command_share_the_new_vectors(self, old, tmpdir):
        before = _vectors(old, FIRST)
        assert len(self._force(old, FIRST, tmpdir, _Embedder(), self.COMMAND)) == 300
        assert self._force(old, SECOND, tmpdir, _Embedder(), self.COMMAND) == []
        assert _vectors(old, SECOND) == _vectors(old, FIRST) != before

    def test_a_command_with_a_correct_clock_repairs_a_time_in_the_future(self, old, tmpdir):
        self._force(old, FIRST, tmpdir, _Embedder(), "2999-01-01 00:00:00")
        self._force(old, FIRST, tmpdir, _Embedder(), self.COMMAND)
        assert self._force(old, SECOND, tmpdir, _Embedder(), self.COMMAND) == []

    def test_a_plain_run_after_a_stopped_command_takes_no_old_vector(self, old, tmpdir):
        """The second build, which the command did not reach, has old vectors with the same model and hash."""
        with pytest.raises(IndexTerminated):
            self._force(old, FIRST, tmpdir, _Embedder(stop_after=210), self.COMMAND)
        stored = len(_vectors(old, FIRST))
        assert 0 < stored < 300
        assert len(_embed(old, FIRST, tmpdir)) == 300 - stored

    def test_a_new_build_after_a_command_for_one_build_takes_the_new_vectors(self, old, tmpdir):
        self._force(old, SECOND, tmpdir, _Embedder(), self.COMMAND)
        with transaction(old):
            upsert_build_config(old, "hash-third", "proj-001", "/tmp/third/compile_commands.json", variant="third")
        _add(old, "hash-third", [f"f{number}" for number in range(300)])
        assert _embed(old, "hash-third", tmpdir) == []
        assert _vectors(old, "hash-third") == _vectors(old, SECOND) != _vectors(old, FIRST)

    def test_a_re_parse_does_not_make_an_old_vector_new(self, old, tmpdir):
        """The stash gives the vector of a re-parsed symbol back with a new ``updated_at``."""
        self._force(old, SECOND, tmpdir, _Embedder(), self.COMMAND)
        names = [f"f{number}" for number in range(300)]
        before = _vectors(old, FIRST)
        file_id = old.execute("SELECT id FROM files WHERE config_hash = ?", (FIRST,)).fetchone()[0]
        with transaction(old):
            replace_file_data(old, FIRST, [file_id])
        _add(old, FIRST, names)
        _embed(old, FIRST, tmpdir)
        old.execute("DELETE FROM embeddings WHERE symbol_id IN (SELECT id FROM symbols WHERE config_hash = ?)", (SECOND,))
        old.commit()
        _embed(old, SECOND, tmpdir)
        assert not set(_vectors(old, SECOND).values()) & set(before.values())


def test_a_first_run_that_stops_keeps_its_vectors(conn, tmpdir):
    """The dimension of the build came with the last vector, and without it the next run embedded each symbol again."""
    _add(conn, FIRST, [f"f{number}" for number in range(500)])
    with pytest.raises(IndexTerminated):
        _embed(conn, FIRST, tmpdir, _Embedder(stop_after=450))
    stored = len(_vectors(conn, FIRST))
    assert stored >= 400
    assert _in_vec0(conn, FIRST) == stored
    assert len(_embed(conn, FIRST, tmpdir)) == 500 - stored
    assert _in_vec0(conn, FIRST) == 500


def test_a_symbol_is_done_only_after_its_row_of_the_search(conn, tmpdir, monkeypatch):
    """The hash in ``embeddings`` tells that a symbol is done, thus no hash is there when the write for the search stops."""
    from fw_context_mcp.indexer import db

    _add(conn, FIRST, ["a"])

    def stop(*_args: object) -> int:
        raise IndexTerminated("the test stops the run")

    with monkeypatch.context() as patch:
        patch.setattr(db, "upsert_embeddings_vec", stop)
        with pytest.raises(IndexTerminated):
            _embed(conn, FIRST, tmpdir)
    assert _vectors(conn, FIRST) == {}
    assert len(_embed(conn, FIRST, tmpdir)) == 1
    assert (len(_vectors(conn, FIRST)), _in_vec0(conn, FIRST)) == (1, 1)


@pytest.mark.libclang
class TestForcedRun:
    """The forced run itself: two builds of one source, with vectors from before the command."""

    BEFORE, COMMAND, LATER = "2026-01-01 00:00:00", "2026-06-01 00:00:00", "2026-06-01 00:10:00"
    FUNCTIONS = 5

    @pytest.fixture
    def project(self, tmp_path, sdk_toolchain):
        (tmp_path / "a.c").write_text(
            "".join(f"int f{number}(int x) {{ return x + {number}; }}\n" for number in range(self.FUNCTIONS)),
            encoding="utf-8",
        )
        toolchain = sdk_toolchain("arm-zephyr")
        for variant in ("one", "two"):
            (tmp_path / variant).mkdir()
            write_compile_commands(tmp_path / variant / "compile_commands.json", [{
                "directory": str(tmp_path), "file": "a.c", "arguments": [*toolchain.arguments("a.c"), f"-DBUILD_{variant}"],
            }])
            self._run(tmp_path, variant)
        self._set_times(tmp_path, self.BEFORE)
        return tmp_path

    @staticmethod
    def _run(root, variant: str, *, stop_in: str | None = None, embeddings: bool = True, **kwargs) -> int:
        """Run the indexer on one build, and return how many texts the model got."""
        def stop(*_args: object) -> None:
            raise IndexTerminated("the test stops the run")

        embedder = _Embedder()
        steps = [(name, stop, None) if name == stop_in else (name, step, when) for name, step, when in _postprocess._STEPS]
        with (
            mock.patch.object(_embedding, "get_embedder", return_value=embedder),
            mock.patch.object(_postprocess, "_STEPS", steps),
            pytest.raises(IndexTerminated) if stop_in else nullcontext(),
        ):
            runner.run(
                compile_commands=root / variant / "compile_commands.json", db_path=root / "index" / "index.db",
                project_root=root, project_id="p", index_embeddings=embeddings, llm_config=LLMConfig(enabled=True),
                variant=variant, **kwargs,
            )
        return len(embedder.texts)

    @staticmethod
    def _set_times(root, time: str) -> None:
        conn = open_db(root / "index" / "index.db")
        try:
            conn.execute("UPDATE embeddings SET updated_at = ?", (time,))
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize("since", [None, COMMAND])
    @pytest.mark.parametrize("step", ["llm_analysis", "embeddings"])
    def test_a_stop_before_the_vectors_lets_no_old_vector_spread(self, project, step, since):
        """The re-parse deleted the old vectors of the build, and the other build still has them."""
        self._run(project, "one", force=True, force_since=since, stop_in=step)
        assert self._run(project, "one") == self.FUNCTIONS

    def test_a_later_build_of_the_command_takes_the_new_vectors(self, project):
        """The time is the one of the command, and not the one of the later run."""
        assert self._run(project, "one", force=True, force_since=self.COMMAND) == self.FUNCTIONS
        conn = open_db(project / "index" / "index.db")
        conn.execute(
            "UPDATE embeddings SET updated_at = ? WHERE updated_at > ?", (self.LATER, self.COMMAND),
        )
        conn.commit()
        conn.close()
        assert self._run(project, "two", force=True, force_since=self.COMMAND) == 0

    def test_a_command_without_embeddings_keeps_the_vectors_in_use(self, project):
        self._run(project, "one", force=True, force_since=self.COMMAND, embeddings=False)
        assert self._run(project, "one") == 0
