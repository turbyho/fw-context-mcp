"""The watch of the daemon: which directories get a watch, and what happens when none fits.

A recursive watch of watchfiles added an inotify watch for each directory
of the project, the build output included.  A project with 2.16 million
directories under ``build/`` never got its watch, each try used the full
quota of the user and about 20 s of CPU, and the daemon tried again every
5 s.  The problem reached only the log of the daemon.

These tests hold the repair:

* The walk removes each directory whose events the filter discards, and
  the filter reads the path relative to the project root.
* On Linux each kept directory gets one watch, and nothing more.
* A new or renamed directory gets its watch, and a file written before
  the watch existed still sets the flag.
* A full quota stops the tries until an input changes, and the problem
  goes to the marker that each answer of a tool reads.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from fw_context_mcp.mcp import _tree_watch, _watch_scope
from fw_context_mcp.mcp._tree_watch import TreeWatch
from fw_context_mcp.mcp._watch_scope import (
    InotifyQuota,
    is_excluded,
    is_source_file,
    is_watch_limit_error,
    watch_tree,
)
from fw_context_mcp.mcp.shared.watch_problem import (
    WATCH_PROBLEM_MARKER,
    WatchProblems,
    read_watch_problem,
    remove_watch_problem_if_ours,
)

DLOG = logging.LoggerAdapter(logging.getLogger("test.daemon"), {})

LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="inotify: only Linux gives a watch to each directory",
)

LIMIT_ERROR = OSError(
    'OS file watch limit reached. about ["/p/build/x"] '
    "(Error { kind: MaxFilesWatch, paths: [] })"
)


def _make_project(root: Path) -> None:
    """Make a project with sources and directories that the rule excludes."""
    for rel in ("src/drv", "src/app", "include"):
        (root / rel).mkdir(parents=True)
    (root / "src/app/main.c").write_text("int main(void) { return 0; }\n")
    for rel in (
        "build/zephyr/CMakeFiles", ".git/objects/ab", ".venv/lib", ".fw-context/build/out",
        "BUILD/NRF52/obj", "src/__pycache__", "node_modules/x",
    ):
        (root / rel).mkdir(parents=True)


def _relative_keys(tree) -> set[str]:
    return set(tree.keys)


# ── The rule and the walk ────────────────────────────────────────────────────


class TestTheWalk:
    def test_the_walk_keeps_only_directories_that_can_hold_a_watched_file(self, tmp_path: Path):
        _make_project(tmp_path)

        tree = watch_tree(tmp_path, ["BUILD/", ".fw-context/"])

        assert _relative_keys(tree) == {"/", "/src/", "/src/drv/", "/src/app/", "/include/"}
        assert len(tree.paths) == len(tree.keys)

    def test_a_project_in_a_directory_named_build_is_watched(self, tmp_path: Path):
        """The rule reads the relative path: `/build/` above the root is not a match."""
        root = tmp_path / "build" / "proj"
        root.mkdir(parents=True)
        _make_project(root)

        tree = watch_tree(root, [])
        roots = _watch_scope.project_roots(root)

        assert "/src/app/" in tree.keys
        assert is_source_file(str(root / "src/app/main.c"), roots, [])
        assert not is_source_file(str(root / "build/zephyr/gen.c"), roots, [])

    @pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs a privilege on Windows")
    def test_a_symlink_cycle_ends_and_each_directory_counts_once(self, tmp_path: Path):
        _make_project(tmp_path)
        (tmp_path / "src/loop").symlink_to(tmp_path)
        (tmp_path / "src/twin").symlink_to(tmp_path / "src/drv")

        tree = watch_tree(tmp_path, [])

        identities = [os.stat(path) for path in tree.paths]
        assert len({(info.st_dev, info.st_ino) for info in identities}) == len(tree.paths)
        assert "/src/loop/" not in tree.keys

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads each directory")
    def test_a_directory_that_cannot_be_read_gets_no_watch(self, tmp_path: Path):
        _make_project(tmp_path)
        locked = tmp_path / "src/locked"
        locked.mkdir()
        locked.chmod(0)
        try:
            tree = watch_tree(tmp_path, [])
        finally:
            locked.chmod(0o755)

        assert "/src/locked/" not in tree.keys
        assert "/src/drv/" in tree.keys


class TestTheRule:
    @pytest.mark.parametrize(
        "rel",
        [".#main.c", "flycheck_main.c", ".venv/lib/x.c", ".idea/x.h", ".git/x.c", "build/x.c", "BUILD/x.c"],
    )
    def test_the_rule_discards_tool_and_editor_paths(self, tmp_path: Path, rel: str):
        """The rules of the default filter of watchfiles still apply, now to the relative path."""
        assert not is_source_file(str(tmp_path / rel), (tmp_path,), ["BUILD/"])

    def test_a_source_file_passes(self, tmp_path: Path):
        assert is_source_file(str(tmp_path / "src" / "main.c"), (tmp_path,), ["BUILD/"])

    def test_an_excluded_directory_excludes_each_path_under_it(self):
        for key in ("/build/", "/a/.git/", "/x/BUILD/", "/.venv/"):
            assert is_excluded(key, ["BUILD/"])
            assert is_excluded(key + "deep/file.c", ["BUILD/"])

    def test_the_limit_error_of_watchfiles_is_known(self):
        assert is_watch_limit_error(LIMIT_ERROR)
        assert not is_watch_limit_error(OSError("No such file or directory"))
        assert not is_watch_limit_error(RuntimeError("MaxFilesWatch"))


@LINUX_ONLY
def test_the_quota_reads_the_limit_and_the_watches_of_the_user():
    quota = _watch_scope.read_inotify_quota()

    assert quota is not None
    assert quota.limit == int(Path("/proc/sys/fs/inotify/max_user_watches").read_text())
    assert quota.used >= 0


# ── The tree watch with the real watchfiles ──────────────────────────────────


def _own_inotify_watches() -> int:
    """Count the inotify watches of this process (Linux)."""
    count = 0
    for descriptor in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{descriptor}") != "anon_inode:inotify":
                continue
            with open(f"/proc/self/fdinfo/{descriptor}") as info:
                count += sum(1 for line in info if line.startswith("inotify wd:"))
        except OSError:
            continue
    return count


async def _until(predicate, timeout: float = 15.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def _run_watch(root: Path, db_dir: Path, body, *, patterns=None, timeout_s: float = 0.2):
    """Run a TreeWatch over *root* while ``body(watch, pending)`` runs."""

    async def _main():
        shutdown = asyncio.Event()
        pending = asyncio.Event()
        watch = TreeWatch(
            root, list(patterns or []), pending, shutdown, DLOG, WatchProblems(db_dir, DLOG),
            debounce_ms=50, timeout_s=timeout_s,
        )
        task = asyncio.create_task(watch.run())
        try:
            await body(watch, pending)
        finally:
            shutdown.set()
            await asyncio.wait_for(task, timeout=15)

    asyncio.run(_main())


def _watching(watch: TreeWatch) -> bool:
    generation = watch._generation
    return generation is not None and generation.ready.is_set() and not watch._dirty


class TestTheRealWatch:
    @LINUX_ONLY
    def test_each_kept_directory_gets_one_watch_and_the_build_gets_none(self, tmp_path: Path):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        for index in range(2000):
            (root / "build" / f"twister.{index // 100}" / f"d{index}").mkdir(parents=True)
        expected = len(watch_tree(root, ["BUILD/"]).paths)
        before = _own_inotify_watches()

        async def _body(watch, pending):
            assert await _until(lambda: _watching(watch))
            assert _own_inotify_watches() - before == expected

        _run_watch(root, tmp_path / "db", _body, patterns=["BUILD/"])
        assert expected == 5

    def test_a_file_in_a_new_directory_sets_the_flag(self, tmp_path: Path):
        """The file comes before the watch of its directory: the scan after the start finds it."""
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)

        async def _body(watch, pending):
            assert await _until(lambda: _watching(watch))
            assert not pending.is_set()
            (root / "src/new").mkdir()
            (root / "src/new/radio.c").write_text("int radio;\n")
            assert await _until(pending.is_set)
            if _watch_scope.PER_DIRECTORY_WATCH:
                assert await _until(lambda: _watching(watch) and "/src/new/" in watch._generation.tree.keys)

        _run_watch(root, tmp_path / "db", _body)

    def test_a_file_in_a_renamed_directory_sets_the_flag(self, tmp_path: Path):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        (root / "lib/drv/spi").mkdir(parents=True)

        async def _body(watch, pending):
            assert await _until(lambda: _watching(watch))
            (root / "lib").rename(root / "lib2")
            if _watch_scope.PER_DIRECTORY_WATCH:
                assert await _until(
                    lambda: _watching(watch) and "/lib2/drv/spi/" in watch._generation.tree.keys
                )
            pending.clear()
            (root / "lib2/drv/spi/spi.c").write_text("int spi;\n")
            assert await _until(pending.is_set)

        _run_watch(root, tmp_path / "db", _body)

    def test_a_change_in_an_excluded_directory_does_not_set_the_flag(self, tmp_path: Path):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)

        async def _body(watch, pending):
            assert await _until(lambda: _watching(watch))
            (root / "build/zephyr/gen.c").write_text("int gen;\n")
            (root / "src/app/notes.md").write_text("text\n")
            await asyncio.sleep(1.0)
            assert not pending.is_set()

        _run_watch(root, tmp_path / "db", _body)


# ── A full quota, and other errors (fake watchfiles) ─────────────────────────


class _FakeWatchfiles:
    """A fake ``awatch``: it records each start, and raises *error* at the start when set."""

    def __init__(self) -> None:
        self.starts: list[tuple[str, ...]] = []
        self.error: BaseException | None = None
        self.active = 0
        # True: the watch gives no output until its stop event, thus it
        # never becomes ready.
        self.silent = False

    def awatch(self, *paths, stop_event, **kwargs):
        self.starts.append(paths)
        error = self.error
        silent = self.silent

        async def _gen():
            if error is not None:
                raise error
            self.active += 1
            try:
                while not stop_event.is_set():
                    if not silent:
                        yield set()
                    await asyncio.sleep(0.01)
            finally:
                self.active -= 1

        return _gen()


@pytest.fixture
def fake(monkeypatch):
    import watchfiles

    fake = _FakeWatchfiles()
    monkeypatch.setattr(watchfiles, "awatch", fake.awatch)
    # The logic of the quota is the same on each platform; the walk needs
    # only a directory.
    monkeypatch.setattr(_watch_scope, "PER_DIRECTORY_WATCH", True)
    return fake


def _marker(db_dir: Path) -> dict | None:
    try:
        return json.loads((db_dir / WATCH_PROBLEM_MARKER).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


class TestAFullQuota:
    def test_a_watch_that_does_not_fit_does_not_start_until_the_quota_changes(
        self, fake, monkeypatch, tmp_path: Path,
    ):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        need = len(watch_tree(root, []).paths)
        quota = {"value": InotifyQuota(limit=need + 2, used=8)}
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: quota["value"])

        async def _body(watch, pending):
            assert await _until(lambda: _marker(db_dir) is not None)
            await asyncio.sleep(0.5)  # many turns of the loop
            assert fake.starts == [], "a watch that cannot fit must not fill the quota of the user"
            text = read_watch_problem(db_dir)
            assert text is not None
            assert f"needs {need} inotify watches" in text
            assert f"is {need + 2}" in text
            assert f"higher than {need + 8}" in text
            assert "fw-context index" in text

            quota["value"] = InotifyQuota(limit=need + 100, used=8)
            assert await _until(lambda: _watching(watch))
            assert len(fake.starts) == 1
            assert _marker(db_dir) is None
            # No watch since the first try: the changes of that time have
            # no event, and the run compares each file.
            assert pending.is_set()

        _run_watch(root, db_dir, _body, timeout_s=0.02)

    def test_a_limit_error_of_watchfiles_waits_for_more_free_watches(self, fake, monkeypatch, tmp_path: Path):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        quota = {"value": InotifyQuota(limit=1000, used=100)}
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: quota["value"])
        fake.error = LIMIT_ERROR

        async def _body(watch, pending):
            assert await _until(lambda: len(fake.starts) == 1 and _marker(db_dir) is not None)
            await asyncio.sleep(0.5)
            assert len(fake.starts) == 1, "the same inputs must not start a second try"

            quota["value"] = InotifyQuota(limit=1000, used=150)  # less free: no try
            await asyncio.sleep(0.3)
            assert len(fake.starts) == 1

            fake.error = None
            quota["value"] = InotifyQuota(limit=1000, used=50)  # more free than at the failure
            assert await _until(lambda: _watching(watch))
            assert len(fake.starts) == 2
            assert _marker(db_dir) is None

        _run_watch(root, db_dir, _body, timeout_s=0.02)

    def test_the_same_free_watches_after_a_real_failure_start_no_new_try(
        self, fake, monkeypatch, tmp_path: Path,
    ):
        """Free watches that go down and back up to the value of the failure are not a new input."""
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        need = len(watch_tree(root, []).paths)
        quota = {"value": InotifyQuota(limit=1000, used=100)}
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: quota["value"])
        fake.error = LIMIT_ERROR

        async def _body(watch, pending):
            assert await _until(lambda: len(fake.starts) == 1 and _marker(db_dir) is not None)
            quota["value"] = InotifyQuota(limit=1000, used=1000 - need + 1)  # the prediction stops it
            await asyncio.sleep(0.3)
            quota["value"] = InotifyQuota(limit=1000, used=100)  # back to the free watches of the failure
            await asyncio.sleep(0.5)
            assert len(fake.starts) == 1, "the same free watches must not start a second real try"

        _run_watch(root, db_dir, _body, timeout_s=0.02)

    def test_a_tree_that_goes_back_to_the_watched_directories_clears_the_warning(
        self, fake, monkeypatch, tmp_path: Path,
    ):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        need = len(watch_tree(root, []).paths)
        # The running generation holds its watches: the user holds them.
        monkeypatch.setattr(
            _watch_scope, "read_inotify_quota",
            lambda: InotifyQuota(limit=need + 3, used=need * fake.active),
        )
        # The test changes the tree under this lock, and each walk holds it.
        # WHY: the walk runs in a thread.  A walk between two of the five
        # changes sees three new directories or less, which fit the quota,
        # and it correctly starts a generation over that tree.  Only one
        # start is what this test expects, thus each walk must see the tree
        # before or after all five changes (failed on a CI runner of macOS).
        walk_lock = threading.Lock()
        walk = _watch_scope.watch_tree

        def _walk_under_lock(*args, **kwargs):
            with walk_lock:
                return walk(*args, **kwargs)

        monkeypatch.setattr(_watch_scope, "watch_tree", _walk_under_lock)

        async def _body(watch, pending):
            assert await _until(lambda: _watching(watch))
            with walk_lock:
                for index in range(5):  # more new directories than the quota holds
                    (root / "src" / f"unpacked{index}").mkdir()
            watch._dirty = True  # the fake watch gives no event of the new directories
            assert await _until(lambda: _marker(db_dir) is not None)
            assert "only the directories of its last start" in read_watch_problem(db_dir)
            with walk_lock:
                for index in range(5):
                    (root / "src" / f"unpacked{index}").rmdir()
            assert await _until(lambda: _marker(db_dir) is None and not watch._dirty)
            assert len(fake.starts) == 1

        _run_watch(root, db_dir, _body, timeout_s=0.02)

    def test_a_directory_that_comes_during_the_start_gets_a_watch(self, fake, monkeypatch, tmp_path: Path):
        """The walk after each start finds a directory that came before the watch existed."""
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: None)
        start = fake.awatch
        made: list[bool] = []

        def _awatch(*paths, stop_event, **kwargs):
            if not made:
                made.append(True)
                (root / "src" / "late").mkdir()  # after the walk, before the watch
            return start(*paths, stop_event=stop_event, **kwargs)

        import watchfiles

        monkeypatch.setattr(watchfiles, "awatch", _awatch)

        async def _body(watch, pending):
            assert await _until(lambda: _watching(watch) and "/src/late/" in watch._generation.tree.keys)

        _run_watch(root, db_dir, _body, timeout_s=0.02)

    def test_a_cancel_during_a_start_stops_the_new_generation(self, fake, monkeypatch, tmp_path: Path):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: None)
        fake.silent = True

        async def _main():
            watch = TreeWatch(
                root, [], asyncio.Event(), asyncio.Event(), DLOG, WatchProblems(tmp_path, DLOG),
                debounce_ms=50, timeout_s=0.02,
            )
            task = asyncio.create_task(watch.run())
            assert await _until(lambda: fake.active == 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert fake.active == 0, "the generation that waited to be ready still holds its watches"

        asyncio.run(_main())

    def test_another_error_is_reported_and_tried_again(self, fake, monkeypatch, tmp_path: Path):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: None)
        monkeypatch.setattr(_tree_watch, "_ERROR_RETRY_S", 0.1)
        fake.error = RuntimeError("watch thread unexpectedly received a signal")

        async def _body(watch, pending):
            assert await _until(lambda: _marker(db_dir) is not None)
            assert "RuntimeError" in read_watch_problem(db_dir)
            assert await _until(lambda: len(fake.starts) >= 2)
            fake.error = None
            assert await _until(lambda: _watching(watch))
            assert _marker(db_dir) is None

        _run_watch(root, db_dir, _body, timeout_s=0.02)

    def test_new_patterns_start_a_new_generation_before_the_old_one_stops(
        self, fake, monkeypatch, tmp_path: Path,
    ):
        root = tmp_path / "proj"
        root.mkdir()
        _make_project(root)
        db_dir = tmp_path / "db"
        db_dir.mkdir()
        monkeypatch.setattr(_watch_scope, "read_inotify_quota", lambda: None)
        patterns: list[str] = []
        most_active: list[int] = []
        start = fake.awatch

        def _awatch(*paths, stop_event, **kwargs):
            most_active.append(fake.active)
            return start(*paths, stop_event=stop_event, **kwargs)

        import watchfiles

        monkeypatch.setattr(watchfiles, "awatch", _awatch)

        async def _main():
            shutdown = asyncio.Event()
            pending = asyncio.Event()
            watch = TreeWatch(
                root, patterns, pending, shutdown, DLOG, WatchProblems(db_dir, DLOG),
                debounce_ms=50, timeout_s=0.02,
            )
            task = asyncio.create_task(watch.run())
            try:
                assert await _until(lambda: _watching(watch))
                patterns.append("src/drv/")
                assert await _until(lambda: _watching(watch) and "/src/drv/" not in watch._generation.tree.keys)
                assert await _until(lambda: fake.active == 1)
            finally:
                shutdown.set()
                await asyncio.wait_for(task, timeout=15)

        asyncio.run(_main())
        assert most_active == [0, 1], "the old generation must run until the new one is ready"


# ── The marker for the LLM ───────────────────────────────────────────────────


class TestTheMarker:
    def test_a_kind_that_repeats_is_one_warning(self, tmp_path: Path, caplog):
        problems = WatchProblems(tmp_path, DLOG)
        with caplog.at_level(logging.DEBUG, logger="test.daemon"):
            for path in ("/a", "/b", "/c"):
                problems.report("tree", "limit", f"limit reached at {path}")
            problems.report("tree", "error:RuntimeError", "another failure")
            problems.clear("tree")
            problems.report("tree", "error:RuntimeError", "another failure")

        levels = [record.levelno for record in caplog.records]
        assert levels == [
            logging.WARNING, logging.DEBUG, logging.DEBUG, logging.WARNING, logging.INFO, logging.WARNING,
        ]

    def test_the_marker_holds_each_watch_and_goes_when_all_work(self, tmp_path: Path):
        problems = WatchProblems(tmp_path, DLOG)
        problems.report("tree", "limit", "tree text")
        problems.report("head", "error:OSError", "head text")

        assert read_watch_problem(tmp_path) == "tree text head text"
        problems.clear("tree")
        assert read_watch_problem(tmp_path) == "head text"
        problems.clear("head")
        assert not (tmp_path / WATCH_PROBLEM_MARKER).exists()

    def test_the_marker_of_a_daemon_that_does_not_run_is_ignored_and_removed(self, tmp_path: Path):
        process = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                                 capture_output=True, text=True, check=True)
        dead_pid = int(process.stdout)
        (tmp_path / WATCH_PROBLEM_MARKER).write_text(json.dumps({"pid": dead_pid, "problems": ["old"]}))

        assert read_watch_problem(tmp_path) is None
        assert not (tmp_path / WATCH_PROBLEM_MARKER).exists()

    def test_the_end_of_the_daemon_removes_only_its_own_marker(self, tmp_path: Path):
        marker = tmp_path / WATCH_PROBLEM_MARKER
        marker.write_text(json.dumps({"pid": os.getppid(), "problems": ["other daemon"]}))
        remove_watch_problem_if_ours(tmp_path)
        assert marker.exists()

        WatchProblems(tmp_path, DLOG).report("tree", "limit", "ours")
        remove_watch_problem_if_ours(tmp_path)
        assert not marker.exists()

    def test_each_answer_gets_the_warning(self, tmp_path: Path):
        from fw_context_mcp.mcp.shared.index_state import with_watch_warning

        assert with_watch_warning({"a": 1}, tmp_path) == {"a": 1}
        WatchProblems(tmp_path, DLOG).report("tree", "limit", "no watch")

        assert with_watch_warning({"a": 1}, tmp_path) == {"a": 1, "watch_warning": "no watch"}
        assert with_watch_warning([{"row": 1}], tmp_path) == [
            {"warning": "no watch", "watch_warning": True}, {"row": 1},
        ]

    def test_the_status_names_the_warning(self, tmp_path: Path):
        from fw_context_mcp.mcp.handlers.maintenance import _with_watch_note

        target = SimpleNamespace(db_path=tmp_path / "index.db")
        assert _with_watch_note({"index_message": "ok"}, target) == {"index_message": "ok"}

        WatchProblems(tmp_path, DLOG).report("tree", "limit", "no watch")
        noted = _with_watch_note({"index_message": "ok"}, target)

        assert noted["watch_warning"] == "no watch"
        assert noted["index_message"].startswith("A watch of the fw-context daemon does not work")
        assert noted["index_message"].endswith(" ok")
