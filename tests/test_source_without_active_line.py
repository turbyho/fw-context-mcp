"""A file of which a unit compiles no line: a source file for its own unit, and a header for its owner.

Three kinds of source file are such a file: a file of 0 bytes, a file with only
white space, and a file whose code is all in an ``#if`` that the build does
not take.  The unit then has no cursor in its own source file.  Three rules
follow, and each test compares the index with a rebuild from an empty
database:

* The index holds the text of the file as it is now: one blank line for each
  line without active code.
* A run with no change parses nothing.
* The rows of the file belong to another unit that includes it and compiles
  its code.  The own unit neither claims them nor deletes them.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from fw_context_mcp.indexer import runner, symbols
from fw_context_mcp.indexer.db import open_db
from tests._toolchains import Toolchain, write_compile_commands

GUARDED = "#ifdef USED\nint guarded(void) { return 1; }\n#endif\n"
GUARDED_WITH_COMMENT = "/* text */\n" + GUARDED
TWO_VIEWS = "#ifdef USED\n/* used */\n#else\n/* not used */\n#endif\n"
USER = '#define USED 1\n#include "e.c"\nint user(void) { return 2; }\n'
READER = '#include "e.c"\nint user(void) { return 2; }\n'
# The name of a macro that is defined gives a cursor, thus the unit that takes
# the first branch of TWO_VIEWS owns the file.  `true` gives none: a C++ unit
# and a C unit read other text here, and neither owns the file.
TWO_LANGUAGES = "#if true\n/* C++ */\n#else\n/* C */\n#endif\n"
CPP = ("-x", "c++")
PLAIN = "int plain(void) { return 3; }\n"

# (file name, flags) of each listing
Listings = list[tuple[str, tuple[str, ...]]]


class Project:
    """A project of single files, indexed in this process."""

    def __init__(self, base: Path, toolchain: Toolchain, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = (base / "project").resolve()
        self.root.mkdir()
        self.base = base
        self.toolchain = toolchain
        self.monkeypatch = monkeypatch
        self.db_dir = base / "index"

    def write(self, files: dict[str, str | bytes], listings: Listings) -> None:
        for name, text in files.items():
            data = text.encode() if isinstance(text, str) else text
            (self.root / name).write_bytes(data)
        write_compile_commands(self.root / "compile_commands.json", [
            {
                "directory": str(self.root),
                "file": name,
                "arguments": self.toolchain.arguments(name, *flags, output=f"{name}.{number}.o"),
            }
            for number, (name, flags) in enumerate(listings)
        ])

    def _run(self, db_dir: Path) -> None:
        db_dir.mkdir(exist_ok=True)
        runner.run(
            self.root / "compile_commands.json", db_dir / "index.db", project_root=self.root, index_refs=True,
            build_system="manual", record_git=False, project_id="p" * 32,
        )

    def index(self) -> int:
        """Run the index and return the number of parses, those of the content pass included."""
        from clang import cindex

        parses = 0
        parse: Callable = cindex.Index.parse

        def counted(*args, **kwargs):
            nonlocal parses
            parses += 1
            return parse(*args, **kwargs)

        with self.monkeypatch.context() as patch:
            patch.setattr(cindex.Index, "parse", counted)
            self._run(self.db_dir)
        return parses

    def rows(self, db_dir: Path | None = None) -> dict[str, list[tuple]]:
        conn = open_db((db_dir or self.db_dir) / "index.db")
        try:
            return {
                "files": [tuple(r) for r in conn.execute(
                    "SELECT path, content, source_hash, flags_hash, language, parse_errors, parse_fatal, "
                    "parse_first_error FROM files ORDER BY path",
                )],
                "symbols": [tuple(r) for r in conn.execute(
                    "SELECT f.path, s.usr, s.line, s.is_definition, s.source FROM symbols s "
                    "JOIN files f ON f.id = s.file_id ORDER BY 1, 2",
                )],
                "owners": [tuple(r) for r in conn.execute(
                    "SELECT path, owner_path, owner_flags_hash FROM header_owners ORDER BY 1",
                )],
            }
        finally:
            conn.close()

    def config_hash(self) -> str:
        conn = open_db(self.db_dir / "index.db")
        try:
            (row,) = conn.execute("SELECT config_hash FROM build_configs").fetchall()
            return row[0]
        finally:
            conn.close()

    def text(self, name: str) -> str:
        return {path: content for path, content, *_ in self.rows()["files"]}[name]

    def names(self) -> set[str]:
        return {usr.rsplit("@", 1)[-1] for _, usr, *_ in self.rows()["symbols"]}

    def assert_equals_rebuild(self) -> None:
        rebuilt = self.base / "rebuilt"
        self._run(rebuilt)
        assert self.rows() == self.rows(rebuilt)


@pytest.fixture
def project(tmp_path: Path, toolchain: Toolchain, monkeypatch: pytest.MonkeyPatch) -> Project:
    return Project(tmp_path, toolchain, monkeypatch)


SHAPES = {
    "zero bytes": (b"", ""),
    "one newline": (b"\n", "\n"),
    "white space": (b"  \n\t\n\n", "\n\n\n"),
    "white space, no newline": (b"   ", "\n"),
    "inactive": (GUARDED.encode(), "\n\n\n"),
    "inactive, no last newline": (GUARDED.rstrip().encode(), "\n\n\n"),
    "comment": (b"/* a */\n", "/* a */\n"),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_a_new_index_holds_the_text_and_the_next_run_parses_nothing(project: Project, shape: str):
    data, text = SHAPES[shape]
    project.write({"e.c": data, "p.c": PLAIN}, [("e.c", ()), ("p.c", ())])
    project.index()
    assert project.text("e.c") == text
    assert project.index() == 0


@pytest.mark.parametrize("shape", SHAPES)
def test_an_edit_that_leaves_no_active_line_replaces_the_text(project: Project, shape: str):
    """The row kept the code from before the edit, and its hash went."""
    data, text = SHAPES[shape]
    listings: Listings = [("e.c", ()), ("p.c", ())]
    project.write({"e.c": "int removed(void) { return 1; }\n", "p.c": PLAIN}, listings)
    project.index()
    project.write({"e.c": data}, listings)
    assert project.index() == 1
    assert project.text("e.c") == text
    assert "removed" not in project.names()
    project.assert_equals_rebuild()
    assert project.index() == 0


E_AND_USER: Listings = [("e.c", ()), ("user.c", ())]
E_FLAGS_AND_USER: Listings = [("e.c", ("-DOTHER",)), ("user.c", ())]

# name: (files before, listings before, files changed, listings after)
CHANGES: dict[str, tuple[dict[str, str | bytes], Listings, dict[str, str | bytes], Listings]] = {
    "a unit starts to include the file": (
        {"e.c": GUARDED_WITH_COMMENT, "user.c": PLAIN}, E_AND_USER, {"user.c": USER}, E_AND_USER),
    "the flags of the own unit change": (
        {"e.c": GUARDED, "user.c": USER}, E_AND_USER, {}, E_FLAGS_AND_USER),
    "the owner compiles no code of it now": (
        {"e.c": GUARDED_WITH_COMMENT, "user.c": USER}, E_AND_USER, {"user.c": READER}, E_AND_USER),
    "the owner includes it no longer": (
        {"e.c": GUARDED, "user.c": USER}, E_AND_USER, {"user.c": PLAIN}, E_AND_USER),
    "the owner leaves the build": (
        {"e.c": GUARDED, "user.c": USER}, E_AND_USER, {}, [("e.c", ())]),
    "a reader changes": (
        {"e.c": TWO_VIEWS, "user.c": USER}, E_AND_USER, {"user.c": USER + "\n"}, E_AND_USER),
    "the own unit joins the build": (
        {"e.c": TWO_VIEWS, "user.c": USER}, [("user.c", ())], {}, E_AND_USER),
    "the own unit leaves the build": (
        {"e.c": TWO_VIEWS, "user.c": USER}, E_AND_USER, {}, [("user.c", ())]),
    "the own unit leaves the build with its parse error": (
        # GCC compiles the file, and libclang reports the error.
        {"e.c": "#if defined(__clang__) && !defined(USED)\n#error not used\n#endif\n", "user.c": USER},
        E_AND_USER, {}, [("user.c", ())]),
    "the own unit of a file of 0 bytes leaves the build": (
        {"e.c": "", "user.c": USER}, E_AND_USER, {}, [("user.c", ())]),
    "the own unit leaves the build and the reader has another language": (
        {"e.c": TWO_LANGUAGES, "user.c": READER}, [("e.c", CPP), ("user.c", ())], {}, [("user.c", ())]),
    "the owner drops a file with listings of two languages": (
        {"e.c": TWO_LANGUAGES + GUARDED, "user.c": USER}, [("e.c", ()), ("e.c", CPP), ("user.c", ())],
        {"user.c": PLAIN}, [("e.c", ()), ("e.c", CPP), ("user.c", ())]),
    "the owner drops a file of another language": (
        {"e.c": GUARDED, "user.c": USER}, [("e.c", CPP), ("user.c", ())], {"user.c": PLAIN},
        [("e.c", CPP), ("user.c", ())]),
    "a file of 0 bytes gets lines that its owner does not compile": (
        {"e.c": "", "user.c": USER}, E_AND_USER, {"e.c": "#ifndef USED\n/* text */\n#endif\n"}, E_AND_USER),
    "the last of two listings leaves the build": (
        {"e.c": TWO_VIEWS}, [("e.c", ()), ("e.c", ("-DUSED",))], {}, [("e.c", ())]),
    "the first of two listings leaves the build": (
        {"e.c": TWO_VIEWS}, [("e.c", ()), ("e.c", ("-DUSED",))], {}, [("e.c", ("-DUSED",))]),
}


@pytest.mark.parametrize("user", ["user.c", "a.c"], ids=["user after", "user before"])
@pytest.mark.parametrize("change", CHANGES)
def test_an_incremental_run_equals_a_rebuild(project: Project, change: str, user: str):
    """The user sorts after ``e.c`` or before it: the order of the units decides the owner."""
    before, listings, changed, listings_after = CHANGES[change]

    def named(files: dict[str, str | bytes]) -> dict[str, str | bytes]:
        return {user if name == "user.c" else name: text for name, text in files.items()}

    # The config hash covers the flags of all listings.  These listings keep
    # it: with a new hash, the second run is a full run and proves nothing.
    all_flags = sorted({flags for _, flags in listings + listings_after})

    def listed(entries: Listings) -> Listings:
        return [(user if name == "user.c" else name, flags) for name, flags in entries] + [
            ("flags.c", flags) for flags in all_flags
        ]

    project.write({**named(before), "flags.c": "int flags;\n"}, listed(listings))
    project.index()
    config_hash = project.config_hash()
    project.write(named(changed), listed(listings_after))
    project.index()
    assert project.config_hash() == config_hash
    project.assert_equals_rebuild()
    assert project.index() == 0


def test_the_code_of_a_newly_included_source_is_in_the_index(project: Project):
    """The own unit claimed the file without a cursor in it, and the new includer skipped the file."""
    project.write({"e.c": GUARDED_WITH_COMMENT, "user.c": PLAIN}, E_AND_USER)
    project.index()
    assert "guarded" not in project.names()
    project.write({"user.c": USER}, E_AND_USER)
    project.index()
    assert "guarded" in project.names()


def test_a_change_of_a_reader_parses_only_the_reader(project: Project):
    """The text of ``e.c`` is the one of its own unit, thus the change of a reader does not touch it."""
    project.write({"e.c": "/* text */\n", "user.c": READER}, E_AND_USER)
    project.index()
    project.write({"user.c": READER + "\n"}, E_AND_USER)
    assert project.index() == 1
    project.assert_equals_rebuild()


def test_a_header_belongs_to_the_unit_that_compiles_it(project: Project):
    """``a.c`` comes first and reads only the name of the macro in the ``#ifndef``.

    That name is a cursor, and it made ``a.c`` the owner.  ``b.c`` then left
    out the header, and the index had no symbol of it.
    """
    project.write(
        {"h.h": UNLESS_NOPE, "a.c": _includer("a", 1), "b.c": _includer("b")}, [("a.c", ()), ("b.c", ())],
    )
    project.index()
    assert "live" in project.names()
    assert ("h.h", "b.c") in {(path, owner) for path, owner, _ in project.rows()["owners"]}
    # The change of the unit that compiles nothing parses only that unit.
    project.write({"a.c": _includer("a", 1) + "\n"}, [("a.c", ()), ("b.c", ())])
    assert project.index() == 1
    project.assert_equals_rebuild()


def test_a_failed_parse_of_a_reader_keeps_the_row_of_the_header(project: Project):
    """The reader that cannot be parsed now can be the one that gives the text."""
    header = "#ifndef NOPE\n/* text */\n#endif\n"
    listings: Listings = [("a.c", ()), ("b.c", ())]
    project.write({"h.h": header, "a.c": _includer("a", 1), "b.c": _includer("b")}, listings)
    project.index()
    assert project.text("h.h") == header
    project.write({"a.c": _includer("a", 2)}, listings)
    fill = runner._build_filtered_file_content

    def failing(conn, unit, *args, **kwargs):
        return (0, []) if unit.file.name == "b.c" else fill(conn, unit, *args, **kwargs)

    with project.monkeypatch.context() as patch:
        patch.setattr(runner, "_build_filtered_file_content", failing)
        project.index()
        assert project.text("h.h") == header
    project.index()
    project.assert_equals_rebuild()


class Stopped(Exception):
    """The run stops here."""


# name: (function of the runner that stops the run, files before, files changed, listings after)
STOPS: dict[str, tuple[str, dict[str, str | bytes], dict[str, str | bytes], Listings]] = {
    "before the claims are settled": (
        "_settle_claims", {"e.c": TWO_VIEWS + GUARDED, "user.c": USER}, {"user.c": PLAIN}, E_AND_USER),
    "before the marks of the unit": (
        "mark_texts_without_owner", {"e.c": GUARDED, "user.c": USER}, {"user.c": PLAIN}, E_AND_USER),
    "before the texts are settled": (
        "_settle_texts", {"e.c": TWO_VIEWS + GUARDED, "user.c": USER}, {"user.c": PLAIN}, E_AND_USER),
    "after a source of 0 bytes left": (
        "_settle_texts", {"e.c": "", "user.c": USER}, {}, [("user.c", ())]),
}


UNLESS_NOPE = "#ifndef NOPE\nint live(void);\n#endif\n"
THREE_VIEWS = "#if NOPE == 1\n/* 1 */\n#elif NOPE == 2\n/* 2 */\n#elif NOPE == 3\n/* 3 */\n#endif\n"


def _includer(name: str, nope: int | None = None) -> str:
    define = "" if nope is None else f"#define NOPE {nope}\n"
    return f'{define}#include "h.h"\nint {name}(void) {{ return 1; }}\n'


# name: (files before, files changed, the text of h.h after, None for no row)
HEADERS: dict[str, tuple[dict[str, str], dict[str, str], str | None]] = {
    "no unit compiles a line": (
        {"h.h": UNLESS_NOPE, "a.c": _includer("a")}, {"a.c": _includer("a", 1)}, None),
    "no unit compiles a line of the new text": (
        {"h.h": UNLESS_NOPE, "a.c": _includer("a")},
        {"a.c": _includer("a", 1), "h.h": UNLESS_NOPE.replace("live", "live2")}, None),
    "the reader that gives the text changes": (
        {"h.h": UNLESS_NOPE, "a.c": _includer("a", 1), "b.c": _includer("b")}, {"b.c": _includer("b", 2)}, None),
    "an unchanged unit gives the text": (
        {"h.h": THREE_VIEWS, "a.c": _includer("a", 1), "b.c": _includer("b", 2), "c.c": _includer("c", 3)},
        {"a.c": _includer("a", 4), "c.c": _includer("c", 3) + "\n"}, "\n\n\n/* 2 */\n\n\n\n"),
}


@pytest.mark.parametrize("case", HEADERS)
def test_a_header_that_no_line_of_its_owner_compiles(project: Project, case: str):
    """The unit that owned the header reads only the name of a macro in it now.

    The row kept the text of the earlier parse: code that no unit compiles.
    """
    before, changed, text = HEADERS[case]
    listings: Listings = [(name, ()) for name in before if name.endswith(".c")]
    project.write(before, listings)
    project.index()
    project.write(changed, listings)
    project.index()
    assert {path: content for path, content, *_ in project.rows()["files"]}.get("h.h") == text
    project.assert_equals_rebuild()
    assert project.index() == 0


@pytest.mark.parametrize("checkpoint", [False, True], ids=["no checkpoint", "checkpoint"])
@pytest.mark.parametrize("stop", STOPS)
def test_the_run_after_a_stopped_run_equals_a_rebuild(project: Project, stop: str, checkpoint: bool):
    function, before, changed, listings_after = STOPS[stop]
    project.write(before, E_AND_USER)
    project.index()
    project.write(changed, listings_after)

    def stopped(*_args, **_kwargs):
        raise Stopped

    with project.monkeypatch.context() as patch:
        patch.setattr(runner, function, stopped)
        if checkpoint:
            patch.setattr(runner, "MANIFEST_CHECKPOINT_S", 0.0)
        with pytest.raises(Stopped):
            project.index()
    project.index()
    project.assert_equals_rebuild()
    assert project.index() == 0


def test_a_failed_parse_of_the_owner_keeps_the_hash_of_its_text(project: Project):
    """The own unit parses the new text and changes nothing, thus the row must not say that it is current."""
    project.write({"e.c": GUARDED, "user.c": USER}, E_AND_USER)
    project.index()
    before = project.rows()["files"][0]
    project.write({"e.c": GUARDED + "/* new */\n"}, E_AND_USER)
    extract_all = symbols.extract_all

    def failing(unit, *args, **kwargs):
        if unit.file.name == "user.c":
            raise RuntimeError("no parse")
        return extract_all(unit, *args, **kwargs)

    with project.monkeypatch.context() as patch:
        patch.setattr(symbols, "extract_all", failing)
        project.index()
        assert project.rows()["files"][0] == before
        # Now the own unit is unchanged, and the owner fails again.
        project.index()
        assert project.rows()["files"][0] == before
    project.index()
    project.assert_equals_rebuild()
