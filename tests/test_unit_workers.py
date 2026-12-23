"""An index run whose units are prepared in processes gives the index of a run with one process."""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from fw_context_mcp.indexer import _unit_workers, runner
from fw_context_mcp.indexer._claims import UnitReads
from fw_context_mcp.indexer._unit_workers import UnitWorkerError, UnitWorkerPool
from tests._toolchains import Toolchain, write_compile_commands

# Each header is included in another way, because the way decides who owns it.
SOURCES = {
    "shared.h": (
        "#ifndef SHARED_H\n#define SHARED_H\n"
        "#ifdef FIRST\nstatic inline int first_view(void) { return 1; }\n"
        "#else\nstatic inline int other_view(void) { return 2; }\n#endif\n#endif\n"
    ),
    "in_linkage.h": "int c_function(int value);\n",
    "in_enum.inc": "KIND_A,\nKIND_B,\n",
    "in_body.inc": "int from_body = 3;\nvalue += from_body;\n",
    "only_macro_name.h": "#ifdef FIRST\nint only_first(void);\n#endif\n",
    "a.c": (
        '#include "shared.h"\nenum kind {\n#include "in_enum.inc"\n};\n'
        "int a_f(int value) { return other_view() + value; }\n"
    ),
    "b.cpp": (
        'extern "C" {\n#include "in_linkage.h"\n}\n#include "only_macro_name.h"\n'
        "struct base { virtual int run() { return 0; } };\n"
        "struct derived : base { int run() override { return c_function(1); } };\n"
    ),
    "c.c": (
        '#define FIRST 1\n#include "shared.h"\n#include "only_macro_name.h"\n#include "in_linkage.h"\n'
        'int c_f(int value) {\n#include "in_body.inc"\n  return value + first_view();\n}\n'
    ),
    "d.c": '#include "in_linkage.h"\nenum kind_d {\n#include "in_enum.inc"\n};\nint c_function(int value) { return value; }\n',
    "e.c": 'int e_f(int value) {\n#include "in_body.inc"\n  return value;\n}\n',
}
UNITS = [name for name in SOURCES if name.endswith((".c", ".cpp"))]

TABLES = (
    "files", "symbols", "refs", "macros", "inheritance", "overrides", "slot_sites", "slot_sources", "slot_flows",
    "internal_decls", "header_owners", "owner_units",
)


class Project:
    def __init__(self, base: Path, toolchain: Toolchain) -> None:
        self.base = base
        self.root = (base / "project").resolve()
        self.root.mkdir()
        self.toolchain = toolchain
        for name, text in SOURCES.items():
            (self.root / name).write_text(text, encoding="utf-8")
        self.list_units(UNITS)

    def list_units(self, names: list[str], missing: tuple[str, ...] = ()) -> None:
        write_compile_commands(
            self.root / "compile_commands.json",
            [
                {"directory": str(self.root), "file": name, "arguments": self.toolchain.arguments(name, output=f"{name}.o")}
                for name in names
            ],
            broken={name: name for name in missing},
        )

    def index(self, name: str, jobs: int) -> dict[str, list[tuple]]:
        db_dir = self.base / name
        db_dir.mkdir(exist_ok=True)
        with UnitWorkerPool(jobs) as pool:
            runner.run(
                self.root / "compile_commands.json", db_dir / "index.db", project_root=self.root, index_refs=True,
                build_system="manual", record_git=False, project_id="p" * 32, worker_pool=pool,
            )
        return self.rows(name)

    def rows(self, name: str) -> dict[str, list[tuple]]:
        from fw_context_mcp.indexer.db import open_db

        conn = open_db(self.base / name / "index.db")
        try:
            paths = dict(conn.execute("SELECT id, path FROM files").fetchall())
            found = {}
            for table in TABLES:
                columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
                kept = [column for column in columns if column not in ("id", "mtime")]
                found[table] = sorted(
                    tuple(paths.get(value) if column == "file_id" else value for column, value in zip(kept, row, strict=True))
                    for row in conn.execute(f"SELECT {', '.join(kept)} FROM {table}")
                )
            return found
        finally:
            conn.close()


@pytest.fixture
def project(tmp_path: Path, toolchain: Toolchain) -> Project:
    return Project(tmp_path, toolchain)


def _count_started(monkeypatch: pytest.MonkeyPatch) -> list[_unit_workers.UnitWorkers]:
    started: list[_unit_workers.UnitWorkers] = []
    opened = _unit_workers.UnitWorkers.open
    monkeypatch.setattr(_unit_workers.UnitWorkers, "open", lambda self: started.append(self) or opened(self))
    return started


def test_the_index_does_not_depend_on_the_count_of_processes(project: Project, monkeypatch: pytest.MonkeyPatch):
    one = project.index("one", 1)
    started = _count_started(monkeypatch)
    assert project.index("three", 3) == one
    assert len(started) == 1, "the run used no processes, thus the test proves nothing"
    empty = [table for table, rows in one.items() if not rows and not table.startswith(("slot_", "internal"))]
    assert not empty, f"the project gives no row for {empty}"


def test_an_incremental_run_with_processes_equals_a_new_index(project: Project, monkeypatch: pytest.MonkeyPatch):
    """Two units change; the owner of ``shared.h`` stays unchanged and keeps it from them."""
    project.index("index", 1)
    for name in ("c.c", "d.c"):
        path = project.root / name
        path.write_text(path.read_text(encoding="utf-8") + f"int new_in_{name[0]}(void);\n", encoding="utf-8")
    started = _count_started(monkeypatch)
    assert project.index("index", 2) == project.index("new", 1)
    assert len(started) == 1


def test_a_wrong_prediction_changes_no_row(project: Project, monkeypatch: pytest.MonkeyPatch):
    """The plan gives no file an owner: each unit whose skip set is then wrong is prepared again."""
    one = project.index("one", 1)
    started = _count_started(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(UnitReads, "claimed_with", lambda self, skip_files: set())
        assert project.index("three", 3) == one
    assert started[0].prepared_again > 0


def test_a_plan_goes_on_from_the_real_skip_set_after_a_wrong_prediction(project: Project, monkeypatch: pytest.MonkeyPatch):
    """One wrong prediction does not spoil the units after it."""
    names = [f"u{number:02}.c" for number in range(30)]
    (project.root / "common.h").write_text("#pragma once\nstatic inline int common(void) { return 1; }\n", encoding="utf-8")
    for name in names:
        (project.root / name).write_text(
            f'#include "common.h"\nint {name[:3]}(void) {{ return common(); }}\n', encoding="utf-8",
        )
    project.list_units(names)
    one = project.index("one", 1)
    started = _count_started(monkeypatch)
    predicted = UnitReads.claimed_with
    first = str(project.root / "u00.c")
    monkeypatch.setattr(_unit_workers, "_AHEAD_PER_JOB", 1)
    monkeypatch.setattr(
        UnitReads, "claimed_with",
        lambda self, skip_files: set() if first in self.reads else predicted(self, skip_files),
    )
    take = _unit_workers.UnitWorkers.take

    def take_late(self, index, skip_files):
        # The first unit waits until the next units have their skip sets.  Without
        # this, a slow process gets the corrected one, and nothing is wrong.
        end = time.monotonic() + 60
        while index == 0 and self._plan.position < 3 and time.monotonic() < end:
            time.sleep(0.01)
        return take(self, index, skip_files)

    monkeypatch.setattr(_unit_workers.UnitWorkers, "take", take_late)
    assert project.index("two", 2) == one
    # The plan gave the header to the second unit, and the real run gave it to
    # the first: only the second unit had a wrong skip set.
    assert started[0].prepared_again == 1


def test_a_unit_that_cannot_be_parsed_is_left_out_with_a_warning(project: Project, caplog: pytest.LogCaptureFixture):
    """The warning of the process comes out in the log of the run."""
    project.list_units([*UNITS[:2], "gone.c", *UNITS[2:]], missing=("gone.c",))
    one = project.index("one", 1)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert project.index("three", 3) == one
    assert [record.getMessage() for record in caplog.records if "gone.c" in record.getMessage()]


def test_a_process_that_dies_stops_the_run_and_names_its_unit(project: Project, monkeypatch: pytest.MonkeyPatch):
    receive = _unit_workers.UnitWorkers._receive
    processes: list = []

    def kill_at_the_first_answer(self, worker, kind, *content):
        if not processes:
            processes.extend(other.process for other in self._workers)
            worker.process.kill()
            return
        receive(self, worker, kind, *content)

    monkeypatch.setattr(_unit_workers.UnitWorkers, "_receive", kill_at_the_first_answer)
    with pytest.raises(UnitWorkerError) as error:
        project.index("three", 3)
    assert any(str(project.root / name) in str(error.value) for name in UNITS)
    assert "--jobs" in str(error.value)
    assert processes and not any(process.is_alive() for process in processes)


def test_a_stopped_run_ends_its_processes(project: Project, monkeypatch: pytest.MonkeyPatch):
    started = _count_started(monkeypatch)
    processes: list = []

    def stop(*_args, **_kwargs):
        processes.extend(worker.process for worker in started[0]._workers)
        raise runner.IndexTerminated("the test stops the run")

    monkeypatch.setattr(runner, "_process_unit", stop)
    start = time.monotonic()
    with pytest.raises(runner.IndexTerminated):
        project.index("three", 3)
    assert processes and not any(process.is_alive() for process in processes)
    assert time.monotonic() - start < 20


def _force_include(project: Project, text: str) -> None:
    """Give each unit a header of the command line that declares nothing."""
    (project.root / "forced.h").write_text(text, encoding="utf-8")
    write_compile_commands(project.root / "compile_commands.json", [
        {
            "directory": str(project.root), "file": name,
            "arguments": project.toolchain.arguments(name, "-include", "forced.h", output=f"{name}.o"),
        }
        for name in UNITS
    ])


@pytest.mark.parametrize("text", ["", "/* nothing */\n", "#pragma once\n", "#if 0\nint dead;\n#endif\n"])
def test_a_header_of_the_command_line_that_declares_nothing(project: Project, text: str):
    """It has no directive in a file, and the prediction failed on that: each unit was left out."""
    _force_include(project, text)
    one = project.index("one", 1)
    assert one["symbols"]
    assert project.index("three", 3) == one


def test_a_unit_whose_prediction_fails_is_not_lost(project: Project, monkeypatch: pytest.MonkeyPatch):
    """The process cannot tell the claims: the main process prepares the unit."""
    one = project.index("one", 1)
    started = _count_started(monkeypatch)
    receive = _unit_workers.UnitWorkers._receive

    def without_prediction(self, worker, kind, *content):
        if kind == "reads" and worker.unit in (1, 2):
            # What the process sends when ``read_unit`` raises.  The process
            # itself waits for a skip set, thus it gets one.
            self._send(worker, ("skip", frozenset()))
            self._plan.reads[worker.unit] = None
            failed.add(worker.unit)
            return
        if kind == "done" and content[0] in failed:
            index = content[0]
            kind, content = "no prediction", (index, None, 0.0, [])
        receive(self, worker, kind, *content)

    failed: set[int] = set()
    monkeypatch.setattr(_unit_workers.UnitWorkers, "_receive", without_prediction)
    assert project.index("three", 3) == one
    assert failed == {1, 2}
    assert started[0].prepared_again >= 2


def test_a_process_tells_that_its_prediction_failed(project: Project, monkeypatch: pytest.MonkeyPatch):
    """An error of the prediction is none of the errors that mean "this unit cannot be parsed"."""
    import multiprocessing
    import queue

    from fw_context_mcp.indexer import _claims
    from fw_context_mcp.indexer.compile_commands import parse

    def fail(*_args):
        raise AttributeError("a fault of the prediction")

    monkeypatch.setattr(_claims, "read_unit", fail)
    unit = next(iter(parse(project.root / "compile_commands.json")))
    here, there = multiprocessing.Pipe()
    settings = _unit_workers._Settings(project.root, None, True, logging.WARNING)
    ends: list[type[BaseException]] = []

    def answer() -> None:
        try:
            _unit_workers._answer(there, settings, queue.SimpleQueue())
        except EOFError as exc:
            ends.append(type(exc))

    # A thread, as the two ends are two processes in a run: on Windows, a
    # message that is larger than the buffer of the pipe waits for its reader.
    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    here.send(("decisions", None))
    here.send(("unit", 7, unit, None))
    assert here.poll(60), "no answer"
    kind, index, prepared, _seconds, _records = here.recv()
    here.close()
    thread.join(60)
    assert ends == [EOFError], "the end of the pipe did not end the process"
    assert (kind, index, prepared) == ("no prediction", 7, None)


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
def test_an_error_at_the_start_of_the_processes_comes_out(
    project: Project, monkeypatch: pytest.MonkeyPatch, error: type[BaseException],
):
    """The end of the pool waited for a thread that never started, and its error hid the first one."""
    import multiprocessing.context

    processes: list = []
    start = multiprocessing.context.SpawnProcess.start

    def fail_at_the_second(self):
        processes.append(self)
        if len(processes) == 2:
            raise error("the test stops the start")
        start(self)

    monkeypatch.setattr(multiprocessing.context.SpawnProcess, "start", fail_at_the_second)
    with pytest.raises(error, match="the test stops the start"):
        project.index("three", 3)
    assert len(processes) == 2 and not processes[0].is_alive()


def test_the_end_does_not_wait_for_a_lock_that_a_signal_left_taken(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A handler that raises between the take and the ``with`` block leaves the lock taken for good."""
    monkeypatch.setattr(_unit_workers, "_JOIN_S", 0.5)
    pool = UnitWorkerPool(2)
    workers = pool.start([], to_parse=2, project_root=tmp_path, build_dir_patterns=None, with_refs=True)
    assert workers is not None
    processes = [worker.process for worker in workers._workers]
    workers._changed.acquire()
    try:
        start = time.monotonic()
        pool.stop()
        assert time.monotonic() - start < 10
    finally:
        workers._changed.release()
    assert not any(process.is_alive() for process in processes)


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A process that ended and that nobody waited for still has its number.
    state = Path(f"/proc/{pid}/stat")
    return not state.exists() or state.read_text(encoding="ascii").rsplit(")", 1)[1].split()[0] != "Z"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGKILL; TerminateProcess closes the pipe in the same way")
def test_the_processes_end_when_the_main_process_is_killed(project: Project):
    """Nothing of the main process runs then: the processes find the end of their pipe."""
    script = textwrap.dedent(f"""
        import os, signal, sys
        from pathlib import Path
        from fw_context_mcp.indexer import runner
        from fw_context_mcp.indexer._unit_workers import UnitWorkerPool

        def kill(*args, **kwargs):
            workers = pool._workers._workers
            print(*(worker.process.pid for worker in workers), flush=True)
            os.kill(os.getpid(), signal.SIGKILL)

        if __name__ == "__main__":
            root, db = Path({str(project.root)!r}), Path({str(project.base / "killed")!r})
            db.mkdir()
            runner._process_unit = kill
            with UnitWorkerPool(3) as pool:
                runner.run(root / "compile_commands.json", db / "index.db", project_root=root, index_refs=True,
                           build_system="manual", record_git=False, project_id="p" * 32, worker_pool=pool)
    """)
    path = project.base / "killed.py"
    path.write_text(script, encoding="utf-8")
    done = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == -signal.SIGKILL, done.stderr
    pids = [int(pid) for pid in done.stdout.split()]
    assert len(pids) == 3
    end = time.monotonic() + 20
    while time.monotonic() < end and any(_is_running(pid) for pid in pids):
        time.sleep(0.1)
    assert not [pid for pid in pids if _is_running(pid)]


@pytest.mark.parametrize("skipped", [(), ("shared.h",), ("in_linkage.h", "in_enum.inc"), ("b.cpp",)])
@pytest.mark.parametrize("name", ["a.c", "b.cpp", "c.c", "d.c"])
def test_the_prediction_is_the_claim_of_the_extraction(project: Project, name: str, skipped: tuple[str, ...]):
    """Also for a header in a linkage specification, in the braces of an ``enum`` and in the body of a function."""
    from fw_context_mcp.indexer._claims import read_unit
    from fw_context_mcp.indexer.compile_commands import parse
    from fw_context_mcp.indexer.symbols import extract_all, parse_unit

    unit = next(unit for unit in parse(project.root / "compile_commands.json") if unit.file.name == name)
    skip = {str(project.root / other) for other in skipped}
    parsed = parse_unit(unit)
    reads = read_unit(parsed, unit.file.resolve())
    claimed = extract_all(unit, with_refs=True, skip_files=skip, parsed=parsed).newly_seen_files
    assert reads.claimed_with(skip) == claimed
    assert claimed <= reads.reads
