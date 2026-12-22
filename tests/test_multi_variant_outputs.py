"""Each variant of ``[[build.variants]]`` gets its own build and its own database.

Without sysbuild, ``_run_multi`` builds every variant first and indexes them
after that.  Each build once returned one shared ``compile_commands.json``,
thus each variant was indexed from the database of the LAST variant.  Now
each variant builds into its own output directory,
``.fw-context/build/<variant>/out`` (see ``build_layout``), and the variant
discovery (``_discover_existing_cc``) reads the same directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fw_context_mcp.indexer.build import (
    BuildConfig,
    BuildVariant,
    generate_compile_commands,
)
from fw_context_mcp.indexer.build_layout import BuildLayout
from fw_context_mcp.utils import cc_output_path


class _BoardBuilder:
    """A backend whose database names the board of the variant it built."""

    def build(self, project_root: Path, cfg: BuildConfig) -> Path:
        target = cc_output_path(project_root, cfg)
        target.write_text(json.dumps([{"file": f"{cfg.board}.c"}]), encoding="utf-8")
        return target


@pytest.fixture
def board_backend(monkeypatch):
    """Put ``_BoardBuilder`` in both registries under the name ``fake``."""
    import fw_context_mcp.indexer.build as build_mod
    import fw_context_mcp.indexer.builders as builders_pkg

    registry = SimpleNamespace(
        get=lambda name: _BoardBuilder if name == "fake" else None,
        keys=lambda: ["fake"],
    )
    monkeypatch.setattr(build_mod, "_builder_registry", registry)
    monkeypatch.setattr(builders_pkg, "registry", registry)


def test_the_variants_are_indexed_from_their_own_database(
    monkeypatch, tmp_path: Path, board_backend
):
    """THE regression test: two variants, two databases, two different contents."""
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    seen: dict[str, tuple[Path, list]] = {}

    def _run(**kw) -> str:
        path = Path(kw["compile_commands"])
        seen[kw["variant"]] = (path, json.loads(path.read_text(encoding="utf-8")))
        return "0" * 64

    monkeypatch.setattr(runner_mod, "run", _run)

    build = BuildConfig(
        system="fake",
        variants=[BuildVariant(name="alpha", board="a"), BuildVariant(name="beta", board="b")],
    )
    cfg = SimpleNamespace(build=build)
    args = SimpleNamespace(build=True)
    run_kwargs = {"vendor_paths": [], "project_paths": []}

    index_mod._run_multi(args, cfg, tmp_path, "pid", tmp_path / "index.db", "fake", run_kwargs)

    layout = BuildLayout(tmp_path)
    assert seen == {
        "alpha": (layout.out_dir("alpha") / "compile_commands.json", [{"file": "a.c"}]),
        "beta": (layout.out_dir("beta") / "compile_commands.json", [{"file": "b.c"}]),
    }


def test_the_discovery_finds_what_a_variant_build_wrote(tmp_path: Path, board_backend):
    """A run without ``--build`` must find the file that a build wrote."""
    from fw_context_mcp.cli import _index as index_mod

    variant = BuildVariant(name="alpha", board="a")
    build = BuildConfig(system="fake", variants=[variant])
    written = generate_compile_commands(tmp_path, BuildConfig(system="fake", board="a", variant_name="alpha"))

    found = index_mod._discover_existing_cc(tmp_path, [variant], build, _BoardBuilder())

    assert [(name, image, path) for name, image, path, _ in found] == [("alpha", "", written)]


def test_sysbuild_is_chosen_for_each_variant(monkeypatch, tmp_path: Path, board_backend):
    """sysbuild is a [build] key that a variant can override.

    The choice of the build command and the discovery of the images must read
    the same config, or the set of (variant, image) changes between a run
    with --build and a run without it.
    """
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    multi_built: list[list[str]] = []

    class _SysbuildBoardBuilder(_BoardBuilder):
        def build_multi(self, project_root, cfg, variants):
            multi_built.append([v.name for v in variants])
            return [(v.name, "app", tmp_path / f"{v.name}.json") for v in variants]

    import fw_context_mcp.indexer.build as build_mod
    import fw_context_mcp.indexer.builders as builders_pkg

    registry = SimpleNamespace(get=lambda name: _SysbuildBoardBuilder if name == "fake" else None, keys=lambda: ["fake"])
    monkeypatch.setattr(build_mod, "_builder_registry", registry)
    monkeypatch.setattr(builders_pkg, "registry", registry)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(runner_mod, "run", lambda **kw: seen.append((kw["variant"], kw["image"])) or "0" * 64)

    build = BuildConfig(
        system="fake",
        variants=[
            BuildVariant(name="multi", board="a", overrides={"sysbuild": True}),
            BuildVariant(name="single", board="b"),
        ],
    )
    index_mod._run_multi(
        SimpleNamespace(build=True), SimpleNamespace(build=build), tmp_path, "pid",
        tmp_path / "index.db", "fake", {"vendor_paths": [], "project_paths": []},
    )

    assert multi_built == [["multi"]]
    assert sorted(seen) == [("multi", "app"), ("single", "")]


@pytest.mark.parametrize("no_clean", [False, True])
def test_no_clean_reaches_each_variant_build(monkeypatch, tmp_path: Path, no_clean: bool):
    """``--build --no-clean`` gives an incremental build to each variant, ``--build`` a clean one.

    ``_run_multi`` did not read ``--no-clean``, thus a variant built clean
    also with the option.  The option of the command line wins over
    ``clean`` in the table of a variant, and the config of the project
    stays as it is.
    """
    import fw_context_mcp.indexer.build as build_mod
    import fw_context_mcp.indexer.builders as builders_pkg
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    cleans: dict[str, bool] = {}

    class _CleanRecorder(_BoardBuilder):
        def build(self, project_root, cfg):
            cleans[cfg.variant_name] = cfg.clean
            return super().build(project_root, cfg)

        def build_multi(self, project_root, cfg, variants):
            for v in variants:
                cleans[v.name] = build_mod.build_variant_config(cfg, v).clean
            return [(v.name, "app", tmp_path / f"{v.name}.json") for v in variants]

    registry = SimpleNamespace(get=lambda name: _CleanRecorder if name == "fake" else None, keys=lambda: ["fake"])
    monkeypatch.setattr(build_mod, "_builder_registry", registry)
    monkeypatch.setattr(builders_pkg, "registry", registry)
    monkeypatch.setattr(runner_mod, "run", lambda **kw: "0" * 64)

    build = BuildConfig(
        system="fake",
        variants=[
            BuildVariant(name="multi", board="a", overrides={"sysbuild": True}),
            BuildVariant(name="single", board="b"),
            BuildVariant(name="pinned", board="c", overrides={"sysbuild": True, "clean": True}),
        ],
    )
    index_mod._run_multi(
        SimpleNamespace(build=True, no_clean=no_clean),
        SimpleNamespace(build=build),
        tmp_path,
        "pid",
        tmp_path / "index.db",
        "fake",
        {"vendor_paths": [], "project_paths": []},
    )

    assert cleans == {"multi": not no_clean, "single": not no_clean, "pinned": not no_clean}
    assert build.clean is True
    assert build.variants[2].overrides == {"sysbuild": True, "clean": True}


def test_a_failed_sysbuild_variant_does_not_stop_the_others(monkeypatch, tmp_path: Path, capsys):
    """A failed sysbuild build of one variant must not stop the next variant.

    ``build_multi`` raised out of ``_build_variants`` at the first failed
    variant, thus the variants after it got no build and no index.
    """
    import fw_context_mcp.indexer.build as build_mod
    import fw_context_mcp.indexer.builders as builders_pkg
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    class _FailingFirstBuilder(_BoardBuilder):
        def build_multi(self, project_root, cfg, variants):
            if any(v.name == "broken" for v in variants):
                raise RuntimeError("Build command failed (exit 1): west build")
            return [(v.name, "app", tmp_path / f"{v.name}.json") for v in variants]

    registry = SimpleNamespace(get=lambda name: _FailingFirstBuilder if name == "fake" else None, keys=lambda: ["fake"])
    monkeypatch.setattr(build_mod, "_builder_registry", registry)
    monkeypatch.setattr(builders_pkg, "registry", registry)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(runner_mod, "run", lambda **kw: seen.append((kw["variant"], kw["image"])) or "0" * 64)

    build = BuildConfig(
        system="fake",
        sysbuild=True,
        variants=[BuildVariant(name="broken", board="a"), BuildVariant(name="good", board="b")],
    )
    args = SimpleNamespace(build=True)
    exit_code = index_mod._run_multi(
        args, SimpleNamespace(build=build), tmp_path, "pid",
        tmp_path / "index.db", "fake", {"vendor_paths": [], "project_paths": []},
    )

    assert seen == [("good", "app")]
    assert "error: variant 'broken':" in capsys.readouterr().err
    assert exit_code == 1, "the command did not index each build that it was for"
    assert args.failed_builds == [("broken", None)]


def test_a_build_that_fails_to_index_fails_the_command(monkeypatch, tmp_path: Path, board_backend, capsys):
    """The other builds get their index, and the exit code tells a CI and the daemon of the failed one."""
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    seen: list[str] = []

    def _run(**kw) -> str:
        if kw["variant"] == "alpha":
            raise RuntimeError("no space left on device")
        seen.append(kw["variant"])
        return "0" * 64

    monkeypatch.setattr(runner_mod, "run", _run)
    build = BuildConfig(
        system="fake", variants=[BuildVariant(name="alpha", board="a"), BuildVariant(name="beta", board="b")],
    )
    args = SimpleNamespace(build=True)

    assert index_mod._run_multi(
        args, SimpleNamespace(build=build), tmp_path, "pid", tmp_path / "index.db", "fake",
        {"vendor_paths": [], "project_paths": []},
    ) == 1
    assert seen == ["beta"]
    assert args.failed_builds == [("alpha", "")]
    assert "indexing variant=alpha image=: no space left on device" in capsys.readouterr().err


@pytest.mark.parametrize(("options", "covered"), [
    ({}, None),
    ({"variant": "a"}, [("a", None), ("a", "app"), ("a", "boot")]),
    ({"variants": "a, b"}, [("a", None), ("a", "app"), ("a", "boot"), ("b", "app")]),
    ({"image": "app"}, [("a", None), ("a", "app"), ("b", "app")]),
    ({"variant": "a", "exclude_image": ["boot"]}, [("a", None), ("a", "app")]),
])
def test_the_builds_that_a_run_is_for(options: dict, covered: list | None):
    """A run changes the marker of a failed run only for these builds."""
    from fw_context_mcp.cli._index import _run_covers
    from fw_context_mcp.indexer.autobuild import FailedBuild

    builds = [("a", None), ("a", "app"), ("a", "boot"), ("b", "app")]
    covers = _run_covers(SimpleNamespace(**options))

    if covered is None:
        assert covers is None
    else:
        assert covers is not None
        assert [build for build in builds if covers(FailedBuild(*build, "text"))] == covered


def test_a_variant_that_does_not_build_is_no_failure_of_the_others(monkeypatch, tmp_path: Path, board_backend):
    """The images of a variant without a build are not known, thus --image names an unknown image."""
    from fw_context_mcp.cli import _index as index_mod

    monkeypatch.setattr(index_mod, "_build_variants", lambda *a: [])
    args = SimpleNamespace(build=True, variant="broken", image="app")

    assert index_mod._run_multi(
        args, SimpleNamespace(build=BuildConfig(system="fake", variants=[BuildVariant(name="broken", board="a")])),
        tmp_path, "pid", tmp_path / "index.db", "fake", {"vendor_paths": [], "project_paths": []},
    ) == 1
    assert (args.failed_builds, args.indexed_a_build) == ([("broken", None)], False)


def test_a_run_whose_only_variant_does_not_build_names_it(monkeypatch, tmp_path: Path, board_backend):
    """``--variant broken``: the marker must not speak for the builds that the command was not for."""
    from fw_context_mcp.cli import _index as index_mod

    monkeypatch.setattr(index_mod, "_build_variants", lambda *a: [])
    build = BuildConfig(
        system="fake", variants=[BuildVariant(name="broken", board="a"), BuildVariant(name="good", board="b")],
    )
    args = SimpleNamespace(build=True, variant="broken")

    assert index_mod._run_multi(
        args, SimpleNamespace(build=build), tmp_path, "pid", tmp_path / "index.db", "fake",
        {"vendor_paths": [], "project_paths": []},
    ) == 1
    assert args.failed_builds == [("broken", None)]


def test_a_variant_without_a_build_gets_no_entry(tmp_path: Path, board_backend):
    from fw_context_mcp.cli import _index as index_mod

    variant = BuildVariant(name="alpha", board="a")
    found = index_mod._discover_existing_cc(
        tmp_path, [variant], BuildConfig(system="fake", variants=[variant]), _BoardBuilder()
    )

    assert found == []


def _run_without_build(monkeypatch, tmp_path: Path, background: bool, may_build: bool, exit_code: int = 0) -> list[str]:
    """Run ``_run_multi`` without --build: alpha was built before, beta never was."""
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    seen: list[str] = []
    monkeypatch.setattr(runner_mod, "run", lambda **kw: seen.append(kw["variant"]) or "0" * 64)
    monkeypatch.setattr(index_mod, "_may_build_in_background", lambda cfg, system: may_build)
    generate_compile_commands(tmp_path, BuildConfig(system="fake", board="a", variant_name="alpha"))
    build = BuildConfig(
        system="fake",
        variants=[BuildVariant(name="alpha", board="a"), BuildVariant(name="beta", board="b")],
    )
    assert index_mod._run_multi(
        SimpleNamespace(build=False, background=background), SimpleNamespace(build=build),
        tmp_path, "pid", tmp_path / "index.db", "fake", {"vendor_paths": [], "project_paths": []},
    ) == exit_code
    return seen


def test_a_run_without_build_builds_the_variant_with_no_build(monkeypatch, tmp_path: Path, board_backend):
    """The single build does the same (`_resolve_compile_commands`); the index needs the build."""
    seen = _run_without_build(monkeypatch, tmp_path, background=False, may_build=False)

    assert sorted(seen) == ["alpha", "beta"]
    assert (BuildLayout(tmp_path).out_dir("beta") / "compile_commands.json").is_file()


def test_a_background_run_builds_only_when_the_backend_may(monkeypatch, tmp_path: Path, board_backend, capsys):
    seen = _run_without_build(monkeypatch, tmp_path, background=True, may_build=False, exit_code=1)

    assert seen == ["alpha"]
    assert "no build for variant 'beta'" in capsys.readouterr().err
    assert not (BuildLayout(tmp_path).out_dir("beta") / "compile_commands.json").exists()


def test_the_build_without_variants_has_its_own_directory(tmp_path: Path, board_backend):
    result = generate_compile_commands(tmp_path, BuildConfig(system="fake", board="a"))

    assert result == BuildLayout(tmp_path).out_dir("") / "compile_commands.json"


def test_a_variant_name_that_cannot_be_a_directory_stops_the_run_before_any_build(
    monkeypatch, tmp_path: Path, board_backend, capsys
):
    """The name is a directory name, and the config is wrong as a whole."""
    import fw_context_mcp.indexer.runner as runner_mod
    from fw_context_mcp.cli import _index as index_mod

    seen: list[str] = []
    monkeypatch.setattr(runner_mod, "run", lambda **kw: seen.append(kw["variant"]) or "0" * 64)

    build = BuildConfig(
        system="fake",
        variants=[BuildVariant(name="nrf/dev", board="a"), BuildVariant(name="beta", board="b")],
    )
    args = SimpleNamespace(build=True)
    run_kwargs = {"vendor_paths": [], "project_paths": []}

    assert index_mod._run_multi(
        args, SimpleNamespace(build=build), tmp_path, "pid", tmp_path / "index.db", "fake", run_kwargs
    ) == 1
    assert seen == []
    assert not (tmp_path / ".fw-context").exists()
    assert "'nrf/dev'" in capsys.readouterr().err


def test_two_variant_names_of_one_directory_stop_the_run(
    monkeypatch, tmp_path: Path, board_backend, capsys
):
    """macOS and Windows file systems do not tell case apart."""
    from fw_context_mcp.cli import _index as index_mod

    build = BuildConfig(
        system="fake",
        variants=[BuildVariant(name="Dev", board="a"), BuildVariant(name="dev", board="b")],
    )
    args = SimpleNamespace(build=True)

    assert index_mod._run_multi(
        args, SimpleNamespace(build=build), tmp_path, "pid", tmp_path / "index.db", "fake",
        {"vendor_paths": [], "project_paths": []},
    ) == 1
    assert "differ only in case" in capsys.readouterr().err
