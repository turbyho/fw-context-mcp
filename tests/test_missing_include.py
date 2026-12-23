"""A header that a parse did not find, and that came back, makes its units stale.

The entry of the unit in the manifest cannot name a header that the parse
did not find: when the header came back (an SDK on a disk that was offline, a header that the build
makes), no hash changed, and the index kept the result of the short parse.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from fw_context_mcp.indexer import runner, symbols
from fw_context_mcp.indexer._missing_include import MissingInclude, is_there_now, search_directories
from fw_context_mcp.indexer.db import open_db
from fw_context_mcp.mcp.shared.stale import _check_header_staleness
from tests._toolchains import write_compile_commands, write_entries


class Project:
    """Units that read the headers of an SDK, and the index of the build."""

    def __init__(self, tmp_path: Path, toolchain) -> None:
        self.root = (tmp_path / "project").resolve()
        self.sdk = (tmp_path / "sdk").resolve()
        self.away = tmp_path / "away"
        self.toolchain = toolchain
        self.root.mkdir()
        self.sdk.mkdir()

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def build(self, *names: str, broken: dict[str, str] | None = None) -> None:
        write_compile_commands(self.root / "compile_commands.json", [
            {"directory": str(self.root), "file": name,
             "arguments": [*self.toolchain.arguments(name), "-I", str(self.sdk)]}
            for name in names
        ], broken=broken)

    def index(self, database: str = "index") -> None:
        runner.run(
            compile_commands=self.root / "compile_commands.json", db_path=self.root / database / "index.db",
            project_root=self.root, project_id="p" * 32, index_refs=True,
        )

    def names(self, database: str = "index") -> list[tuple[str, str]]:
        conn = sqlite3.connect(self.root / database / "index.db")
        try:
            return conn.execute("SELECT name, file_path FROM symbols ORDER BY 1, 2").fetchall()
        finally:
            conn.close()

    def manifest(self) -> tuple[Path, dict]:
        (path,) = (self.root / "index").glob("manifest.*.json")
        return path, json.loads(path.read_text(encoding="utf-8"))

    def stale_files(self) -> list[str]:
        """The answer of ``get_project_status`` about the units to parse again."""
        conn = open_db(self.root / "index" / "index.db")
        try:
            (build,) = conn.execute("SELECT config_hash FROM build_configs").fetchone()
            return _check_header_staleness(conn, build, self.root, use_cache=False)[1]
        finally:
            conn.close()


@pytest.fixture
def project(tmp_path: Path, sdk_toolchain) -> Project:
    return Project(tmp_path, sdk_toolchain("arm-zephyr"))


@pytest.fixture
def parsed(monkeypatch) -> list[str]:
    """The names of the units that the index runs parse."""
    names: list[str] = []
    real = symbols.extract_all

    def extract(unit, *args, **kwargs):
        names.append(unit.file.name)
        return real(unit, *args, **kwargs)

    monkeypatch.setattr(symbols, "extract_all", extract)
    return names


@pytest.mark.libclang
class TestTheReturnOfAHeader:
    @pytest.fixture
    def with_sdk(self, project: Project) -> Project:
        """Three units: two read the SDK, one directly and one through a header of the project."""
        project.write(project.sdk / "bus/spi.h", "#pragma once\nstatic inline int spi_read(void) { return 1; }\n")
        project.write(project.sdk / "log.h", "#pragma once\nstatic inline int log_put(void) { return 2; }\n")
        project.write(project.root / "driver.h", "#pragma once\n#define BUS <bus/spi.h>\n#include BUS\n")
        project.write(project.root / "a.c", '#include "driver.h"\nint a(void) { return spi_read(); }\n')
        project.write(project.root / "b.c", '#include "log.h"\nint b(void) { return log_put(); }\n')
        project.write(project.root / "c.c", "int c(void) { return 3; }\n")
        project.build("a.c", "b.c", "c.c")
        project.index()
        return project

    def test_the_index_is_the_one_of_a_first_run(self, with_sdk: Project, parsed: list[str]):
        full = with_sdk.names()
        with_sdk.sdk.rename(with_sdk.away)
        with_sdk.index()
        assert with_sdk.names() != full, "the check needs a short parse"
        with_sdk.away.rename(with_sdk.sdk)
        assert sorted(with_sdk.stale_files()) == ["a.c", "b.c"]

        parsed.clear()
        with_sdk.index()
        assert sorted(parsed) == ["a.c", "b.c"], "c.c lost no header"
        assert with_sdk.stale_files() == []
        with_sdk.index("fresh")
        assert with_sdk.names() == with_sdk.names("fresh") == full

    def test_a_header_that_stays_away_costs_no_parse(self, with_sdk: Project, parsed: list[str]):
        with_sdk.sdk.rename(with_sdk.away)
        with_sdk.index()
        parsed.clear()
        with_sdk.index()

        assert parsed == []
        assert with_sdk.stale_files() == []

    def test_an_index_of_an_older_version_gets_the_record(self, with_sdk: Project, parsed: list[str]):
        """Its entries do not say that the parse was fatal: one more parse gives the record."""
        with_sdk.sdk.rename(with_sdk.away)
        with_sdk.index()
        path, manifest = with_sdk.manifest()
        for entry in manifest["entries"]:
            entry.pop("parse_fatal", None)
            entry.pop("missing_includes", None)
        path.write_text(json.dumps(manifest), encoding="utf-8")

        parsed.clear()
        with_sdk.index()
        assert sorted(parsed) == ["a.c", "b.c"]
        parsed.clear()
        with_sdk.index()
        assert parsed == [], "one time only"
        assert [e["file"] for e in with_sdk.manifest()[1]["entries"] if "missing_includes" in e] == ["a.c", "b.c"]


@pytest.mark.libclang
def test_each_missing_header_counts(project: Project, parsed: list[str]):
    """clang reports the first missing header only, and it reads each header after it that is there."""
    project.write(
        project.root / "a.c",
        '#include "never.h"\n#include "one.h"\n#include "two.h"\nint a(void) { return 1; }\n',
    )
    project.write(project.sdk / "one.h", "int one_f(void);\n")
    project.build("a.c", broken={"a.c": "never.h"})
    project.index()
    assert [m["name"] for m in project.manifest()[1]["entries"][0]["missing_includes"]] == ["never.h", "two.h"]
    project.write(project.sdk / "two.h", "int two_f(void);\n")
    assert project.stale_files() == ["a.c"]
    parsed.clear()
    project.index()

    assert parsed == ["a.c"]
    assert project.stale_files() == [], "never.h is still away"
    project.index("fresh")
    assert "two_f" in dict(project.names())
    assert project.names() == project.names("fresh")


@pytest.mark.libclang
def test_a_file_that_the_parse_did_not_take_is_no_return(project: Project, parsed: list[str]):
    """``#include_next`` passes the header that holds it: that file must not start a parse in every run."""
    project.write(project.sdk / "log.h", "#include_next <log.h>\n")
    project.write(project.root / "a.c", "#include <log.h>\nint a(void) { return 1; }\n")
    project.build("a.c", broken={"a.c": "log.h"})
    project.index()
    record = project.manifest()[1]["entries"][0]["missing_includes"]
    assert record == [{"name": "log.h", "from": str(project.sdk), "seen": [str(project.sdk / "log.h")]}]

    parsed.clear()
    project.index()
    assert parsed == []


@pytest.mark.libclang
def test_a_header_that_the_build_makes_during_the_parse(project: Project, parsed: list[str], monkeypatch):
    """It comes after clang looked for it and before the record: the next run must parse the unit."""
    from fw_context_mcp.indexer import _missing_include

    project.write(project.root / "a.c", '#include "made.h"\nint a(void) { return 1; }\n')
    project.build("a.c", broken={"a.c": "made.h"})
    real = _missing_include.search_directories

    def make_then_search(arguments):
        project.write(project.sdk / "made.h", "int made_f(void);\n")
        return real(arguments)

    with monkeypatch.context() as patch:
        patch.setattr(_missing_include, "search_directories", make_then_search)
        project.index()
    assert "made_f" not in dict(project.names()), "the check needs a parse before the header"
    assert project.stale_files() == ["a.c"]
    parsed.clear()
    project.index()

    assert parsed == ["a.c"]
    assert "made_f" in dict(project.names())


@pytest.mark.libclang
def test_a_name_that_is_not_utf8_keeps_the_unit(project: Project, parsed: list[str], caplog):
    (project.root / "a.c").write_bytes(b'#include "p\xf8.h"\nint a(void) { return 1; }\n')
    write_entries(project.root / "compile_commands.json", [
        {"directory": str(project.root), "file": "a.c", "arguments": project.toolchain.arguments("a.c")},
    ])
    project.index()
    assert "a" in dict(project.names())
    assert "not UTF-8" in caplog.text

    parsed.clear()
    project.index()
    assert parsed == []


@pytest.mark.libclang
def test_an_other_fatal_error_has_no_header(project: Project):
    project.write(
        project.root / "a.c", '#pragma clang diagnostic fatal "-W#warnings"\n#warning stop\nint a(void) { return 1; }\n',
    )
    project.build("a.c")
    project.index()
    (entry,) = project.manifest()[1]["entries"]

    assert entry["parse_fatal"] is True
    assert "missing_includes" not in entry


@pytest.mark.parametrize(("arguments", "directories"), [
    (["-I/a", "-I", "/b", "-iquote", "/c", "-isystem/d", "-idirafter", "/e"], ["/a", "/b", "/c", "/d", "/e"]),
    (["-DX=1", "-Os", "-include", "/x.h", "-I/a", "-I/a"], ["/a"]),
    (["--sysroot=/s", "-isysroot", "/t", "-I/a"], ["/a"]),
    # The Arduino core of the ESP32 names its directories in this form: the
    # prefix and the value are one text.
    (["-iprefix", "/sdk/", "-iwithprefixbefore", "a/include", "-iwithprefixb"], ["/sdk/a/include", "/sdk/b"]),
    (["-Xclang", "-isystem", "-Xclang", "/a", "-Wp,-I/b", "-Xpreprocessor", "-I/c"], ["/a", "/b", "/c"]),
])
def test_the_search_directories_of_a_build(arguments: list[str], directories: list[str]):
    assert search_directories(["-nostdinc", *arguments]) == directories


def test_the_search_directories_of_the_host():
    directories = search_directories(["--sysroot=/s", "-I/a"])

    assert directories[0] == "/a"
    assert {"/usr/include", "/s/usr/include"} <= {Path(d).as_posix() for d in directories}


def test_a_directory_is_no_header(tmp_path: Path):
    (tmp_path / "gone").mkdir()

    assert not is_there_now({"name": "gone", "from": str(tmp_path), "seen": []}, [])


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, reason="needs file permissions")
def test_a_header_without_the_permission_to_read_is_not_there(tmp_path: Path):
    header = tmp_path / "gone.h"
    header.write_text("int x;\n", encoding="utf-8")
    header.chmod(0)
    missing: MissingInclude = {"name": "gone.h", "from": str(tmp_path), "seen": []}

    assert not is_there_now(missing, [])
    header.chmod(0o644)
    assert is_there_now(missing, [])
