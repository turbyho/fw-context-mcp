"""An incremental run after random changes gives the index of a full run.

The other tests of this rule (``test_index_equivalence.py``,
``test_header_ownership.py``) each make one change that somebody thought
of.  This test makes changes that nobody chose, a few at a time, and
compares each table of the index.  The seeds are fixed, thus a failure
comes again.

The second test also stops some of the runs after a random unit, and can
change the project again before the next run: a stopped run must leave
nothing that the next run does not repair.
"""
from __future__ import annotations

import random
import shutil
from pathlib import Path

import pytest

from fw_context_mcp.indexer import runner
from tests._index_dump import differences, dump_index
from tests._random_project import RandomProject

pytestmark = pytest.mark.libclang

_PROJECT_ID = "0" * 32
_STEPS = 5

#: After a change of ``_random_project.py`` a seed gives another project:
#: then select the seeds again.  The second row fails when a header without
#: an owner keeps its text (``runner._settle_texts_without_owner`` without
#: effect), and the third row when a symbol that lost its row does not come
#: back (``runner._settle_shadowed_symbols`` without effect).
_SEEDS = (
    0, 1, 2, 3, 4,
    15, 23, 48, 51, 53,
    28, 31,
)

#: Each of these seeds fails when a stopped run leaves no marks
#: (``runner._mark_units_to_parse`` without effect).
_SEEDS_WITH_STOPS = (100, 106, 107, 113, 114, 118, 119, 120, 121, 122, 124, 128)


def _index(root: Path, db_dir: Path) -> str:
    """Run the index over *root* into *db_dir*, and return the ``config_hash``.

    ``purge_max_missing_percent=100``: the project has about ten files, thus
    one unit that leaves can take more than the 20 % of the default along,
    and the run then keeps their text.  That limit is not the subject here.
    """
    db_dir.mkdir(exist_ok=True)
    return runner.run(
        root / "compile_commands.json", db_dir / "index.db", project_root=root, project_id=_PROJECT_ID,
        build_system="makefile", index_refs=True, record_git=False, purge_max_missing_percent=100,
    )


def _index_and_stop(root: Path, db_dir: Path, units: int, monkeypatch: pytest.MonkeyPatch) -> str:
    """Stop an index run after it stored *units* units, as a SIGTERM does; return what happened."""
    original = runner._process_unit
    stored = 0

    def store(*args, **kwargs):
        nonlocal stored
        if stored == units:
            raise runner.IndexTerminated("the test stops the run")
        stored += 1
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_process_unit", store)
        try:
            _index(root, db_dir)
        except runner.IndexTerminated:
            return f"a run stopped after {units} unit(s)"
    return "a run ended"


def _assert_equals_a_full_run(root: Path, db_dir: Path, full_dir: Path, config_hash: str, history: list[str]) -> None:
    shutil.rmtree(full_dir, ignore_errors=True)
    assert _index(root, full_dir) == config_hash
    found = differences(dump_index(db_dir, config_hash), dump_index(full_dir, config_hash))
    assert not found, "\n".join(["the incremental index is not the index of a full run, after:", *history, found])


@pytest.fixture
def places(tmp_path: Path) -> tuple[Path, Path, Path]:
    """The directory of the project, of the incremental index and of the full index."""
    root = tmp_path / "project"
    root.mkdir()
    return root.resolve(), tmp_path / "incremental", tmp_path / "full"


@pytest.mark.parametrize("seed", _SEEDS)
def test_random_changes(seed: int, places: tuple[Path, Path, Path], sdk_toolchain) -> None:
    root, db_dir, full_dir = places
    toolchain = sdk_toolchain("arm-zephyr")
    project, chance = RandomProject(seed), random.Random(seed)
    project.write(root, toolchain)
    _index(root, db_dir)
    history: list[str] = []
    for _ in range(_STEPS):
        history += [project.change() for _ in range(chance.randint(1, 3))]
        project.write(root, toolchain)
        config_hash = _index(root, db_dir)
        _assert_equals_a_full_run(root, db_dir, full_dir, config_hash, history)


@pytest.mark.parametrize("seed", _SEEDS_WITH_STOPS)
def test_random_changes_with_stopped_runs(
    seed: int, places: tuple[Path, Path, Path], sdk_toolchain, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, db_dir, full_dir = places
    toolchain = sdk_toolchain("arm-zephyr")
    project, chance = RandomProject(seed), random.Random(seed)
    project.write(root, toolchain)
    _index(root, db_dir)
    history: list[str] = []
    for _ in range(_STEPS):
        before = {path.name: path.read_bytes() for path in root.iterdir()}
        history += [project.change() for _ in range(chance.randint(1, 3))]
        project.write(root, toolchain)
        # 0 seconds: a checkpoint of the manifest after each unit.
        monkeypatch.setattr(runner, "MANIFEST_CHECKPOINT_S", chance.choice((0.0, 60.0)))
        history.append(_index_and_stop(root, db_dir, chance.randint(1, 6), monkeypatch))
        if chance.random() < 0.5:
            # The text goes back, as a checkout of the branch before does.
            after = {path.name: path.read_bytes() for path in root.iterdir()}
            _restore(root, before)
            history.append("the text goes back")
            config_hash = _index(root, db_dir)
            _assert_equals_a_full_run(root, db_dir, full_dir, config_hash, history)
            _restore(root, after)
            history.append("the change comes again")
        config_hash = _index(root, db_dir)
        _assert_equals_a_full_run(root, db_dir, full_dir, config_hash, history)


def _restore(root: Path, files: dict[str, bytes]) -> None:
    """Give *root* the content *files*, and no other file."""
    for path in root.iterdir():
        path.unlink()
    for name, content in files.items():
        (root / name).write_bytes(content)
