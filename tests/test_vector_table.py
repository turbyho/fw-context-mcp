"""The table of the search by meaning (``vec_symbols``) holds the vectors of ``embeddings``.

``embeddings`` holds each vector with the hash of its text, and a run skips a
symbol whose hash is equal.  ``vec_symbols`` is an index over these vectors.
A row can be absent there: the write failed, sqlite-vec was not loaded in an
earlier run, or a build with a model of another dimension made the table
again.  The search then missed the symbol, and no run and no status told it.
"""
from __future__ import annotations

import sqlite3
from typing import Any
from unittest import mock

import pytest

from fw_context_mcp.indexer import _embedding, db
from fw_context_mcp.indexer.db import symbols_without_embedding
from fw_context_mcp.indexer.runner import IndexTerminated
from tests import test_embedding_reuse as reuse

Connection = Any  # the pysqlite3 connection that open_db gives

FIRST, SECOND = reuse.FIRST, reuse.SECOND
_Embedder, _add, _embed, _in_vec0, _vectors = reuse._Embedder, reuse._add, reuse._embed, reuse._in_vec0, reuse._vectors
conn = reuse.conn


def _model(name: str, dim: int) -> reuse._Embedder:
    embedder = _Embedder(dim=dim)
    embedder.name = name
    return embedder


def _delete_from_search(conn: Connection, build: str) -> None:
    conn.execute("DELETE FROM vec_symbols WHERE config_hash = ?", (build,))
    conn.commit()


def _search_rows(conn: Connection, build: str) -> dict[str, bytes]:
    """The vector of the search for each symbol."""
    return {
        row[0]: row[1] for row in conn.execute(
            "SELECT s.name, v.embedding FROM vec_symbols v JOIN symbols s ON s.id = v.symbol_id WHERE s.config_hash = ?",
            (build,),
        )
    }


def test_a_missing_row_is_reported_and_the_next_run_adds_it_without_the_model(conn, tmpdir):
    _add(conn, FIRST, ["a", "b"])
    _embed(conn, FIRST, tmpdir)
    assert symbols_without_embedding(conn, FIRST) == []
    _delete_from_search(conn, FIRST)
    assert len(symbols_without_embedding(conn, FIRST)) == 2
    assert _embed(conn, FIRST, tmpdir) == []
    assert _search_rows(conn, FIRST) == _vectors(conn, FIRST)
    assert symbols_without_embedding(conn, FIRST) == []


def test_a_missing_chunk_is_reported_and_added(conn, tmpdir):
    """A long body has a vector for each part of its text."""
    _add(conn, FIRST, ["a"], body="{ " + "call(1);\n" * 400 + "}")
    _embed(conn, FIRST, tmpdir)
    chunks = _in_vec0(conn, FIRST)
    assert chunks > 1
    conn.execute("DELETE FROM vec_symbols WHERE rowid % 1000000 = ?", (chunks - 1,))
    conn.commit()
    assert len(symbols_without_embedding(conn, FIRST)) == 1
    assert _embed(conn, FIRST, tmpdir) == []
    assert _in_vec0(conn, FIRST) == chunks


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("database or disk is full"), IndexTerminated("the test stops the run"),
])
def test_a_failed_write_is_an_error_and_the_symbol_is_not_done(conn, tmpdir, monkeypatch, error):
    """The hash in ``embeddings`` tells that a symbol is done, thus it must not be there without the row of the search."""
    _add(conn, FIRST, ["a"])

    def fail(*_args: object) -> None:
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(db, "copy_vectors_to_search", fail)
        with pytest.raises(type(error), match=str(error)):
            _embed(conn, FIRST, tmpdir)
    assert _vectors(conn, FIRST) == {}
    assert len(symbols_without_embedding(conn, FIRST)) == 1
    assert len(_embed(conn, FIRST, tmpdir)) == 1
    assert symbols_without_embedding(conn, FIRST) == []


def test_a_build_that_returns_to_its_model_gets_its_rows_back(conn, tmpdir):
    """Another build changed to a model of another dimension, which made the table again."""
    for build in (FIRST, SECOND):
        _add(conn, build, ["a", "b"])
        _embed(conn, build, tmpdir, _model("large", 8))
    vectors = _vectors(conn, SECOND)
    _embed(conn, FIRST, tmpdir, _model("small", 4))
    assert len(symbols_without_embedding(conn, SECOND)) == 2, "the search does not find the symbols of the second build"
    assert _embed(conn, SECOND, tmpdir, _model("large", 8)) == []
    assert _search_rows(conn, SECOND) == vectors
    assert len(symbols_without_embedding(conn, FIRST)) == 2


def test_a_new_table_gets_the_rows_of_the_other_builds_of_the_model(conn, tmpdir):
    """The return of one build to the model serves each build that has vectors of this model."""
    for build in (FIRST, SECOND):
        _add(conn, build, ["a", "b"])
        _embed(conn, build, tmpdir, _model("large", 8))
    _embed(conn, FIRST, tmpdir, _model("small", 4))
    _embed(conn, FIRST, tmpdir, _model("large", 8))
    assert _search_rows(conn, SECOND) == _vectors(conn, SECOND)
    assert symbols_without_embedding(conn, SECOND) == []


def test_the_vectors_of_another_model_do_not_come_back(conn, tmpdir):
    """The query has the model of the config, and a vector of another model with the same dimension has another meaning."""
    for build in (FIRST, SECOND):
        _add(conn, build, ["a"])
        _embed(conn, build, tmpdir, _model("large", 8))
    _embed(conn, FIRST, tmpdir, _model("small", 4))
    _embed(conn, FIRST, tmpdir, _model("other", 8))
    assert _in_vec0(conn, FIRST) == 1
    assert _in_vec0(conn, SECOND) == 0
    assert len(symbols_without_embedding(conn, SECOND)) == 1


def test_a_re_parse_of_one_file_does_not_repair_the_build(conn, tmpdir):
    """``reindex_file`` gives the ids of its symbols: an older gap of the build is the work of an index run."""
    _add(conn, FIRST, ["a", "b"])
    _embed(conn, FIRST, tmpdir)
    _delete_from_search(conn, FIRST)
    ids = [row[0] for row in conn.execute("SELECT id FROM symbols WHERE name = 'a'")]
    _embed(conn, FIRST, tmpdir, symbol_ids=ids)
    assert "b" not in _search_rows(conn, FIRST)


def test_more_symbols_than_one_batch_come_back(conn, tmpdir):
    _add(conn, FIRST, [f"f{number}" for number in range(1100)])
    _embed(conn, FIRST, tmpdir)
    _delete_from_search(conn, FIRST)
    _embed(conn, FIRST, tmpdir)
    assert _in_vec0(conn, FIRST) == 1100


def test_a_changed_symbol_replaces_its_rows(conn, tmpdir):
    """The new text has fewer parts than the old one."""
    _add(conn, FIRST, ["a"], body="{ " + "call(1);\n" * 400 + "}")
    _embed(conn, FIRST, tmpdir)
    assert _in_vec0(conn, FIRST) > 1
    conn.execute("UPDATE symbols SET source = 'void a() { }'")
    conn.commit()
    _embed(conn, FIRST, tmpdir)
    assert _in_vec0(conn, FIRST) == 1
    assert _search_rows(conn, FIRST) == _vectors(conn, FIRST)


def test_a_new_symbol_takes_the_rowid_of_a_deleted_one(conn, tmpdir):
    """SQLite gives the id of a deleted symbol to a new one, and a row that a connection without sqlite-vec left is still there."""
    _add(conn, FIRST, ["a"])
    _embed(conn, FIRST, tmpdir)
    conn.execute("DELETE FROM symbols")
    conn.commit()
    _add(conn, SECOND, ["b"])
    _embed(conn, SECOND, tmpdir)
    assert _search_rows(conn, SECOND) == _vectors(conn, SECOND)
    assert _in_vec0(conn, FIRST) == 0


class TestOneNameWithAnotherDimension:
    """A tag of a model is pulled again and gives vectors of another dimension: the name and the hashes stay equal."""

    def test_two_builds_agree_after_one_run_of_each(self, conn, tmpdir):
        """The dimension came from an old vector, and each run made the table again for its own build."""
        for build in (FIRST, SECOND):
            _add(conn, build, ["a", "b"])
            _embed(conn, build, tmpdir, _model("model", 8))
        assert len(_embed(conn, FIRST, tmpdir, _model("model", 4))) == 2
        assert _embed(conn, SECOND, tmpdir, _model("model", 4)) == [], "the first build has the new vectors"
        for build in (FIRST, SECOND):
            assert _embed(conn, build, tmpdir, _model("model", 4)) == []
            assert _in_vec0(conn, build) == 2
            assert symbols_without_embedding(conn, build) == []

    def test_the_build_with_the_lower_ids_takes_the_new_vectors_too(self, conn, tmpdir):
        """The old vectors of this build come first among the donors, and they have the old dimension."""
        for build in (FIRST, SECOND):
            _add(conn, build, ["a", "b"])
            _embed(conn, build, tmpdir, _model("model", 8))
        assert len(_embed(conn, SECOND, tmpdir, _model("model", 4))) == 2
        assert _embed(conn, FIRST, tmpdir, _model("model", 4)) == []
        assert symbols_without_embedding(conn, FIRST) == []

    def test_a_build_with_two_dimensions_is_repaired(self, conn, tmpdir):
        """``reindex_file`` embeds only the symbols of its file with the new model."""
        _add(conn, FIRST, ["a", "b"])
        _embed(conn, FIRST, tmpdir, _model("model", 8))
        ids = [row[0] for row in conn.execute("SELECT id FROM symbols WHERE name = 'a'")]
        assert len(_embed(conn, FIRST, tmpdir, _model("model", 4), symbol_ids=ids)) == 1
        assert len(symbols_without_embedding(conn, FIRST)) == 1
        assert len(_embed(conn, FIRST, tmpdir, _model("model", 4))) == 1
        assert symbols_without_embedding(conn, FIRST) == []


class TestLazyBackend:
    """A backend that knows the dimension of its model only after a first request (an API, sentence-transformers)."""

    @staticmethod
    def _lazy(dim: int = 8) -> reuse._Embedder:
        embedder = _Embedder(dim=dim)
        embedder.dim = None
        return embedder

    def test_one_short_request_gives_the_dimension(self, conn, tmpdir):
        _add(conn, FIRST, ["a"])
        texts = _embed(conn, FIRST, tmpdir, self._lazy())
        assert (len(texts), texts[0]) == (2, "x")

    def test_a_run_without_a_change_sends_no_request(self, conn, tmpdir):
        _add(conn, FIRST, ["a"])
        _embed(conn, FIRST, tmpdir, self._lazy())
        assert _embed(conn, FIRST, tmpdir, self._lazy()) == []

    def test_a_table_of_another_dimension_asks_the_model(self, conn, tmpdir):
        _add(conn, FIRST, ["a"])
        _embed(conn, FIRST, tmpdir, self._lazy())
        db.init_vec_table(conn, 4, recreate=True)
        assert _embed(conn, FIRST, tmpdir, self._lazy()) == ["x"]
        assert _in_vec0(conn, FIRST) == 1


    @staticmethod
    def _parse_again(conn: Connection, names: list[str]) -> None:
        """Insert the symbols of the file again, as a re-parse does: their vectors are only in the stash."""
        file_id = conn.execute("SELECT id FROM files WHERE config_hash = ?", (FIRST,)).fetchone()[0]
        with db.transaction(conn):
            db.replace_file_data(conn, FIRST, [file_id])
        _add(conn, FIRST, names)

    def test_a_re_parse_without_a_change_sends_no_request(self, conn, tmpdir):
        _add(conn, FIRST, ["a", "b"])
        _embed(conn, FIRST, tmpdir, self._lazy())
        self._parse_again(conn, ["a", "b"])
        assert _embed(conn, FIRST, tmpdir, self._lazy()) == []
        assert symbols_without_embedding(conn, FIRST) == []

    @pytest.mark.parametrize("answer", [RuntimeError("HTTP 402: no credit"), []])
    def test_a_server_without_an_answer_costs_no_stored_vector(self, conn, tmpdir, monkeypatch, answer):
        """The stash is empty after the run, thus its vectors come back before the first request."""
        _add(conn, FIRST, ["a", "b"])
        _embed(conn, FIRST, tmpdir, self._lazy())
        before = _vectors(conn, FIRST)
        self._parse_again(conn, ["a", "b", "new"])
        failing = self._lazy()
        failing.embed_documents = mock.Mock(side_effect=answer if answer else None, return_value=answer)
        monkeypatch.setattr(_embedding.time, "sleep", lambda _seconds: None)
        with pytest.raises(_embedding.EmbeddingsIncomplete):
            _embed(conn, FIRST, tmpdir, failing)
        assert _vectors(conn, FIRST) == before
        assert failing.embed_documents.call_count == 3


class TestWithoutTheExtension:
    """sqlite-vec is not on the machine: the search reads ``embeddings``."""

    @pytest.fixture
    def plain(self, tmp_path, monkeypatch):
        from fw_context_mcp.indexer.db import _connection

        with monkeypatch.context() as patch:
            patch.setattr(_connection, "_load_sqlite_vec", lambda _conn: None)
            connection = db.open_db(tmp_path / "index.db")
        with db.transaction(connection):
            db.upsert_project(connection, "proj-001", "test-project", "/tmp/test-project")
            db.upsert_build_config(connection, FIRST, "proj-001", "/tmp/compile_commands.json")
        yield connection
        connection.close()

    def test_the_vectors_are_complete_without_the_table(self, plain, tmpdir):
        _add(plain, FIRST, ["a"])
        assert len(_embed(plain, FIRST, tmpdir)) == 1
        assert len(_vectors(plain, FIRST)) == 1
        assert symbols_without_embedding(plain, FIRST) == []
        assert _embed(plain, FIRST, tmpdir) == []

    def test_a_change_of_the_dimension(self, plain, tmpdir):
        _add(plain, FIRST, ["a", "b"])
        _embed(plain, FIRST, tmpdir, _model("model", 8))
        assert len(_embed(plain, FIRST, tmpdir, _model("model", 4))) == 2
        assert {len(vector) for vector in _vectors(plain, FIRST).values()} == {4 * 4}
        assert _embed(plain, FIRST, tmpdir, _model("model", 4)) == []

    def test_the_table_is_in_the_file_and_the_extension_is_not(self, conn, tmpdir):
        """The index comes from a run with sqlite-vec."""
        _add(conn, FIRST, ["a"])
        _embed(conn, FIRST, tmpdir)
        path = conn.execute("PRAGMA database_list").fetchone()[2]
        connection = sqlite3.connect(path)
        connection.row_factory = conn.row_factory
        try:
            assert connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_symbols'").fetchone()
            assert db.get_vec_dim(connection) is None
            assert symbols_without_embedding(connection, FIRST) == []
            connection.execute("UPDATE symbols SET source = 'void a() { return; }'")
            connection.commit()
            assert len(_embed(connection, FIRST, tmpdir)) == 1
        finally:
            connection.close()

    def test_the_first_run_with_the_extension_fills_the_table(self, plain, tmp_path, tmpdir):
        _add(plain, FIRST, ["a"])
        _embed(plain, FIRST, tmpdir)
        connection = db.open_db(tmp_path / "index.db")
        try:
            assert len(symbols_without_embedding(connection, FIRST)) == 1
            assert _embed(connection, FIRST, tmpdir) == []
            assert _search_rows(connection, FIRST) == _vectors(connection, FIRST)
        finally:
            connection.close()
