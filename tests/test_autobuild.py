"""Tests for the build that fw-context starts on its own.

A source file that the build system never saw has no translation unit: it is
absent from compile_commands.json, and only a build writes it there.  A plain
reindex skips it and reports success, thus fw-context runs the build itself.

Two things guard that build:

* The backend must be able to build without touching the output of the build
  that the user runs — see ``builders.background_build_safe``.
* ``--background`` refuses ``--build`` for every other backend, and for a
  ``[build] command``.

A failure does not block the next build for a time.  The failed run writes
its text for each MCP answer (``autobuild.record_problem``), and the user
repairs the build when the answers say so.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from fw_context_mcp.indexer.autobuild import (
    PROBLEM_MARKER,
    BuildProblem,
    FailedBuild,
    clear_missing_build,
    clear_problem,
    read_problem,
    record_problem,
    record_run,
)
from fw_context_mcp.indexer.build import BuildVariant


class TestProblemMarker:
    """The text of the last index run that stopped, for each MCP answer."""

    def test_no_marker_reads_as_no_problem(self, tmp_path: Path):
        assert read_problem(tmp_path) is None

    def test_a_round_trip_keeps_the_text_and_the_kind(self, tmp_path: Path):
        record_problem(tmp_path, "the build directory /x does not exist.\n", build_missing=True)

        assert read_problem(tmp_path) == BuildProblem(
            text="the build directory /x does not exist.", build_missing=True
        )

    A, B_BOOT = FailedBuild("a", None, "a failed"), FailedBuild("b", "boot", "b/boot failed")

    def test_a_text_is_for_the_builds_that_failed(self, tmp_path: Path):
        record_run(tmp_path, [self.A, self.B_BOOT], None, indexed=True)
        problem = read_problem(tmp_path)

        assert problem == BuildProblem(builds=(self.A, self.B_BOOT))
        builds = [("a", ""), ("a", "app"), ("b", "boot"), ("b", "app"), ("c", "")]
        assert [problem.text_for(*build) for build in builds] == ["a failed", "a failed", "b/boot failed", "", ""]
        assert problem.whole_text == "a failed b/boot failed"

    def test_a_problem_of_the_project_is_for_each_build(self, tmp_path: Path):
        record_run(tmp_path, [self.A], None, indexed=True)
        record_problem(tmp_path, "the run stopped")
        problem = read_problem(tmp_path)

        assert problem is not None
        assert (problem.text_for("a", ""), problem.text_for("c", "")) == ("the run stopped", "the run stopped")

    @pytest.mark.parametrize(("covered", "failed", "left"), [
        ("c", [], (A, B_BOOT)),
        ("a", [], (B_BOOT,)),
        ("c", [FailedBuild("c", "", "c failed")], (A, B_BOOT, FailedBuild("c", "", "c failed"))),
        ("a", [FailedBuild("a", "", "a failed again")], (B_BOOT, FailedBuild("a", "", "a failed again"))),
        (None, [], None),
        (None, [A], (A,)),
    ])
    def test_a_run_changes_only_the_texts_of_its_builds(self, tmp_path: Path, covered, failed, left):
        """``--variant good`` removed the text of the variant that does not build."""
        record_run(tmp_path, [self.A, self.B_BOOT], None, indexed=True)
        record_run(tmp_path, failed, None if covered is None else lambda build: build.variant == covered, indexed=True)
        problem = read_problem(tmp_path)

        assert (problem.builds if problem is not None else None) == left

    @pytest.mark.parametrize("indexed", [True, False])
    def test_the_problem_of_the_project_goes_with_the_first_build_that_is_indexed(self, tmp_path: Path, indexed: bool):
        """What stopped the earlier run did not stop this one.  A run that indexed nothing proves nothing."""
        record_problem(tmp_path, "the run stopped")
        record_run(tmp_path, [self.A], lambda build: build.variant == "a", indexed=indexed)
        problem = read_problem(tmp_path)

        assert problem is not None and problem.builds == (self.A,)
        assert problem.text_for("c", "") == ("" if indexed else "the run stopped")

    def test_a_build_that_is_there_again_leaves_the_failed_builds(self, tmp_path: Path):
        record_run(tmp_path, [self.A], None, indexed=True)
        record_problem(tmp_path, "the build is gone", build_missing=True)
        clear_missing_build(tmp_path)

        assert read_problem(tmp_path) == BuildProblem(builds=(self.A,))

    @pytest.mark.parametrize("builds", ["a", [["a", None]], [{"variant": "a"}], [{"variant": 1, "image": None, "text": "t"}]])
    def test_damaged_builds_do_not_hide_the_text(self, tmp_path: Path, builds: object):
        (tmp_path / PROBLEM_MARKER).write_text(json.dumps({"text": "text", "builds": builds}), encoding="utf-8")

        assert read_problem(tmp_path) == BuildProblem("text")

    def test_a_failed_run_is_not_a_missing_build(self, tmp_path: Path):
        """Only a missing build can go out of date when the build comes back."""
        record_problem(tmp_path, "The last index run failed (exit code 1).")

        problem = read_problem(tmp_path)
        assert problem is not None and problem.build_missing is False

    def test_a_missing_directory_is_made(self, tmp_path: Path):
        """The first run of a project can stop before the index directory exists."""
        record_problem(tmp_path / "index" / "pid", "text")

        problem = read_problem(tmp_path / "index" / "pid")
        assert problem is not None and problem.text == "text"

    def test_a_run_that_ends_well_clears_it(self, tmp_path: Path):
        record_problem(tmp_path, "text")
        clear_problem(tmp_path)

        assert not (tmp_path / PROBLEM_MARKER).exists()

    def test_clearing_a_missing_marker_is_quiet(self, tmp_path: Path):
        clear_problem(tmp_path)  # must not raise

    def test_a_damaged_marker_reads_as_no_problem(self, tmp_path: Path):
        """A warning must never fail the answer that carries it."""
        (tmp_path / PROBLEM_MARKER).write_bytes(b"\xff\xfe\x00broken")
        assert read_problem(tmp_path) is None

        (tmp_path / PROBLEM_MARKER).write_text('{"text": 3}', encoding="utf-8")
        assert read_problem(tmp_path) is None


class TestBackgroundBuildGate:
    """``--background`` builds only with a backend that may build on its own."""

    @staticmethod
    def _cfg(**build):
        from fw_context_mcp.indexer.build import BuildConfig

        class _Cfg:
            def __init__(self) -> None:
                self.build = BuildConfig(**build)
                from fw_context_mcp.config.settings import IndexConfig

                self.index = IndexConfig()

        return _Cfg()

    @staticmethod
    def _args():
        from types import SimpleNamespace

        return SimpleNamespace(build=True, compile_commands=None, no_clean=False)

    def test_a_build_that_compiles_in_the_tree_of_the_user_is_refused(self, tmp_path: Path, capsys):
        """makefile compiles for real once the dry run is off, and the Makefile owns the output."""
        from fw_context_mcp.cli._index import _resolve_compile_commands

        result = _resolve_compile_commands(
            self._args(), tmp_path, self._cfg(make_dry_run=False), "makefile", True
        )

        assert result == (None, False)
        assert "mutually exclusive" in capsys.readouterr().err

    def test_a_custom_command_is_refused(self, tmp_path: Path, capsys):
        """fw-context does not know where a build that the user wrote puts its output."""
        from fw_context_mcp.cli._index import _resolve_compile_commands

        result = _resolve_compile_commands(
            self._args(), tmp_path, self._cfg(command="make"), "makefile", True
        )

        assert result == (None, False)
        assert "mutually exclusive" in capsys.readouterr().err

    def test_a_backend_that_may_build_passes_the_gate(self, tmp_path: Path, monkeypatch):
        """The dry run of makefile compiles nothing, thus the two builds cannot meet."""
        import fw_context_mcp.indexer.build as build_mod

        marker = tmp_path / "generated.json"
        marker.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(
            build_mod, "generate_compile_commands", lambda root, cfg: marker
        )

        result = _resolve_compile_commands_with(
            self._args(), tmp_path, self._cfg(), "makefile", True
        )

        assert result == (marker, False), "the gate must not stop the automatic build"


def _resolve_compile_commands_with(args, root, cfg, system, bg):
    """Call the resolver, keeping the import local to the patched module."""
    from fw_context_mcp.cli._index import _resolve_compile_commands

    return _resolve_compile_commands(args, root, cfg, system, bg)


class TestAutobuildState:
    """The two answers that decide both the status and the wording."""

    @staticmethod
    def _cfg():
        from fw_context_mcp.indexer.build import BuildConfig

        return BuildConfig()

    def test_a_backend_that_builds_into_the_build_tree_will_build(self):
        from fw_context_mcp.indexer.autobuild import AutobuildState, state
        from fw_context_mcp.indexer.builders.mbed_os import MbedOSBuildSystem

        assert state(MbedOSBuildSystem, self._cfg()) is AutobuildState.WILL_BUILD

    def test_a_backend_that_compiles_in_the_tree_of_the_user_is_unsupported(self):
        """makefile compiles for real once the dry run is off."""
        from fw_context_mcp.indexer.autobuild import AutobuildState, state
        from fw_context_mcp.indexer.build import BuildConfig
        from fw_context_mcp.indexer.builders.makefile import MakefileBuildSystem

        cfg = BuildConfig(make_dry_run=False)

        assert state(MakefileBuildSystem, cfg) is AutobuildState.UNSUPPORTED

    def test_no_backend_is_unsupported(self):
        """Without a build system nothing can build on its own."""
        from fw_context_mcp.indexer.autobuild import AutobuildState, state

        assert state(None, self._cfg()) is AutobuildState.UNSUPPORTED


class TestExcludedMarker:
    """The record that stops a file the build system refuses being reported."""

    def test_a_round_trip_keeps_the_mapping(self, tmp_path: Path):
        from fw_context_mcp.indexer.autobuild import load_excluded, record_excluded

        record_excluded(tmp_path, {"src/a.c": "hash-a", "src/b.c": "hash-b"})

        assert load_excluded(tmp_path) == {"src/a.c": "hash-a", "src/b.c": "hash-b"}

    def test_an_empty_mapping_removes_the_marker(self, tmp_path: Path):
        """Everything it named is covered now; an empty file would only linger."""
        from fw_context_mcp.indexer.autobuild import (
            EXCLUDED_MARKER,
            load_excluded,
            record_excluded,
        )

        record_excluded(tmp_path, {"src/a.c": "hash-a"})
        record_excluded(tmp_path, {})

        assert not (tmp_path / EXCLUDED_MARKER).exists()
        assert load_excluded(tmp_path) == {}

    def test_a_damaged_marker_reads_as_empty(self, tmp_path: Path):
        from fw_context_mcp.indexer.autobuild import EXCLUDED_MARKER, load_excluded

        (tmp_path / EXCLUDED_MARKER).write_text("[1, 2, 3]", encoding="utf-8")

        assert load_excluded(tmp_path) == {}

    def test_a_missing_marker_reads_as_empty(self, tmp_path: Path):
        from fw_context_mcp.indexer.autobuild import load_excluded

        assert load_excluded(tmp_path) == {}


class TestPlanAutoBuild:
    """The planner refuses every case where a build is not safe or not needed."""

    @staticmethod
    def _cfg(system: str):
        from fw_context_mcp.indexer.build import BuildConfig

        class _Cfg:
            def __init__(self) -> None:
                self.build = BuildConfig(system=system)

        return _Cfg()

    def test_no_index_means_no_build(self, tmp_path: Path):
        from fw_context_mcp.cli._index import _plan_auto_build

        missing_db = tmp_path / "index" / "index.db"

        assert _plan_auto_build(
            tmp_path, missing_db, self._cfg("makefile"), None, background=True
        ) == ([], None, "")

    def test_a_backend_that_cannot_build_is_refused(self, tmp_path: Path):
        """stm32cubeide cannot build at all, thus an attempt only wastes a run."""
        from fw_context_mcp.cli._index import _plan_auto_build

        db = tmp_path / "index.db"
        db.write_text("", encoding="utf-8")

        assert _plan_auto_build(
            tmp_path, db, self._cfg("stm32cubeide"), None, background=True
        ) == ([], None, "")

    def test_an_unknown_build_system_is_refused(self, tmp_path: Path):
        from fw_context_mcp.cli._index import _plan_auto_build

        db = tmp_path / "index.db"
        db.write_text("", encoding="utf-8")

        assert _plan_auto_build(
            tmp_path, db, self._cfg("no-such-system"), None, background=True
        ) == ([], None, "")

    def test_the_backend_is_asked_with_the_config_of_the_build(
        self, tmp_path: Path, monkeypatch
    ):
        """protocol.py lets the answer depend on the config, as makefile answers by make_dry_run."""
        from fw_context_mcp.cli import _index

        seen: list[object] = []

        def _spy(builder, cfg):
            seen.append(cfg)
            return False  # stop early; the recorded value is the point

        # _plan_auto_build imports the helper inside the function body, thus
        # patching the module attribute reaches the call.
        monkeypatch.setattr(
            "fw_context_mcp.indexer.builders.background_build_safe", _spy
        )

        db = tmp_path / "index.db"
        db.write_text("", encoding="utf-8")
        cfg = self._cfg("makefile")
        _index._plan_auto_build(tmp_path, db, cfg, None, background=True)

        assert seen == [cfg.build]

    def test_a_custom_command_is_refused(self, tmp_path: Path):
        """A build that the user wrote never starts on its own."""
        from fw_context_mcp.cli._index import _plan_auto_build

        db = tmp_path / "index.db"
        db.write_text("", encoding="utf-8")
        cfg = self._cfg("makefile")
        cfg.build.command = "make"

        assert _plan_auto_build(tmp_path, db, cfg, None, background=True) == ([], None, "")


class TestTheProblemOfAMultiRun:
    """The exit of a multi-variant run decides the MCP warning.

    A run that another run took over (EXIT_SUPERSEDED), or that a SIGTERM
    stopped, did not fail: the run that follows decides.  A failed run
    writes its text, and a run that ends well removes it.
    """

    @staticmethod
    def _run(
        monkeypatch, tmp_path: Path, multi_exit: int, *, sigterm_self: bool = False,
        error: Exception | None = None,
        failed_builds: list[tuple[str, str | None]] | None = None,
        force_llm: bool = False,
        indexed: bool = True,
    ) -> list[str]:
        """Run ``cmd_index`` with a multi run that ends in *multi_exit*.

        With *sigterm_self* the multi run gets a SIGTERM that no index run
        sent, the way a CI timeout stops it, and *multi_exit* is the exit
        code that ``cmd_index`` must give.  With *error* the multi run
        raises it, and ``cmd_index`` must raise it again.  *failed_builds*
        are the builds that the multi run names as failed.

        Returns the texts that ``autobuild.record_problem`` got, and
        "cleared" for each ``autobuild.clear_problem``.
        """
        from dataclasses import dataclass, field
        from types import SimpleNamespace

        import fw_context_mcp.config as config_mod
        import fw_context_mcp.indexer.build as build_mod
        import fw_context_mcp.utils as utils_mod
        from fw_context_mcp.cli import _index as index_mod
        from fw_context_mcp.config.settings import IndexConfig, LLMConfig
        from fw_context_mcp.indexer.build import BuildConfig

        # The real config classes: cmd_index reads more of them with each
        # change, and a stub with a few fields broke each time.
        @dataclass
        class _Cfg:
            index: IndexConfig
            build: BuildConfig = field(
                default_factory=lambda: BuildConfig(system="zephyr", variants=[BuildVariant(name="one")])
            )
            cache_server: None = None
            llm: LLMConfig = field(default_factory=LLMConfig)

        cfg = _Cfg(index=IndexConfig(db_dir=tmp_path / "index"))
        recorded: list[str] = []

        monkeypatch.setattr(utils_mod, "resolve_project_root", lambda arg: tmp_path)
        monkeypatch.setattr(config_mod, "load", lambda project_root=None: cfg)
        monkeypatch.setattr(config_mod, "derive_project_id", lambda root: "pid")
        monkeypatch.setattr(build_mod, "detect_build_system", lambda root: "zephyr")
        monkeypatch.setattr(
            index_mod, "_plan_auto_build",
            lambda *a, **kw: (["src/new.c"], cfg.build, "a new source file"),
        )
        monkeypatch.setattr(index_mod, "_build_run_kwargs", lambda *a, **kw: {})
        def _multi(*a, **kw) -> int:
            if sigterm_self:
                import signal

                # raise_signal and not os.kill(os.getpid(), SIGTERM): on
                # Windows that is TerminateProcess, and it ended pytest.
                signal.raise_signal(signal.SIGTERM)
                time.sleep(5)  # the handler raises before this ends
                raise AssertionError("the SIGTERM handler did not stop the run")
            if error is not None:
                raise error
            if failed_builds is not None:
                a[0].failed_builds = failed_builds
                a[0].indexed_a_build = indexed
            return multi_exit

        def _record_run(db_dir, failed, covers, *, indexed) -> None:
            recorded.extend([f"{(build.variant, build.image)}: {build.text}" for build in failed] or ["cleared"])

        monkeypatch.setattr(index_mod, "_run_multi", _multi)
        monkeypatch.setattr(
            index_mod.autobuild, "record_problem",
            lambda db_dir, text, **kw: recorded.append(text),
        )
        monkeypatch.setattr(index_mod.autobuild, "record_run", _record_run)

        args = SimpleNamespace(
            verbose=False, project=None, background=True, build=False,
            no_clean=False, force=False, takeover=False,
            vendor_paths=None, project_paths=None, force_llm=force_llm,
        )
        if error is None:
            assert index_mod.cmd_index(args) == multi_exit
        else:
            import pytest

            with pytest.raises(type(error)):
                index_mod.cmd_index(args)
        return recorded

    def test_a_superseded_run_records_no_problem(self, monkeypatch, tmp_path: Path):
        from fw_context_mcp.exit_codes import EXIT_SUPERSEDED

        assert self._run(monkeypatch, tmp_path, EXIT_SUPERSEDED) == []

    def test_a_terminated_run_exits_143_and_records_no_problem(
        self, monkeypatch, tmp_path: Path, capsys
    ):
        """A foreign SIGTERM is not a takeover and not a failed run."""
        from fw_context_mcp.exit_codes import EXIT_TERMINATED

        assert self._run(monkeypatch, tmp_path, EXIT_TERMINATED, sigterm_self=True) == []
        assert "Terminated:" in capsys.readouterr().err

    def test_a_failed_run_records_where_its_error_is(self, monkeypatch, tmp_path: Path):
        """A background run has no terminal, thus the text names reindex.log."""
        recorded = self._run(monkeypatch, tmp_path, 1)

        assert len(recorded) == 1
        assert "The last index run failed (exit code 1)" in recorded[0]
        assert str(tmp_path / "index" / "pid" / "reindex.log") in recorded[0]

    def test_a_run_with_a_failed_build_names_it(self, monkeypatch, tmp_path: Path):
        """The other builds have their index, thus the text and the marker must not speak for them."""
        failed: list[tuple[str, str | None]] = [("a", None), ("b", "boot")]
        recorded = self._run(monkeypatch, tmp_path, 1, failed_builds=failed)

        assert [text.split(" (")[0] for text in recorded] == [
            "('a', None): The last index run failed for the build a",
            "('b', 'boot'): The last index run failed for the build b/boot",
        ]

    @pytest.mark.parametrize(("multi_exit", "failed_builds", "indexed", "ended"), [
        (0, None, True, True), (1, [("a", None)], True, True), (1, [("a", None)], False, False), (1, None, False, False),
    ])
    def test_force_llm_ends_when_single_builds_failed(
        self, monkeypatch, tmp_path: Path, multi_exit, failed_builds, indexed, ended,
    ):
        """With a variant that never builds, the command never ended, and the next one took its analyses."""
        from fw_context_mcp.cli import _index as index_mod

        finished: list[bool] = []
        monkeypatch.setattr(index_mod.force_llm_marker, "since_for", lambda *a: ("2026-01-01 00:00:00", False))
        monkeypatch.setattr(index_mod.force_llm_marker, "finish", lambda db_dir: finished.append(True) or True)

        self._run(monkeypatch, tmp_path, multi_exit, failed_builds=failed_builds, force_llm=True, indexed=indexed)

        assert finished == ([True] if ended else [])

    def test_a_run_that_ends_well_clears_the_problem(self, monkeypatch, tmp_path: Path):
        assert self._run(monkeypatch, tmp_path, 0) == ["cleared"]

    def test_an_exception_records_the_problem_and_goes_on(self, monkeypatch, tmp_path: Path):
        """cli/__init__ makes the exit 1 of it; the MCP answers must say so too."""
        recorded = self._run(
            monkeypatch, tmp_path, 1, error=RuntimeError("config_header not found")
        )

        assert len(recorded) == 1
        assert "RuntimeError: config_header not found" in recorded[0]
