"""``ClangProcess``: a clang that runs while the caller works, and that the stop of a run ends at once."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fw_context_mcp.indexer import _clang_cli
from fw_context_mcp.indexer._clang_cli import start_clang


@pytest.fixture
def program(tmp_path: Path, monkeypatch):
    """Give a function that starts a Python program in place of clang, with a temporary directory of the test."""
    scratch = tmp_path / "temporary"
    scratch.mkdir()
    monkeypatch.setattr(_clang_cli.tempfile, "tempdir", str(scratch))
    script = tmp_path / "program.py"

    def start(text: str, *, timeout: float = 30.0):
        script.write_text(text, encoding="utf-8")
        # The interpreter reads the first argument as its script, and the
        # option and the file of the arguments come after it.
        monkeypatch.setattr(_clang_cli, "CLANG_POSIX_RESPONSE_FILE", str(script))
        return start_clang(sys.executable, ["-dM"], timeout=timeout, cwd=tmp_path)

    start.scratch = scratch  # type: ignore[attr-defined]
    return start


def _left(program) -> list[str]:
    return [path.name for path in program.scratch.iterdir()]


def test_an_output_larger_than_a_pipe_does_not_stop_the_process(program) -> None:
    """Nobody reads the output while the process runs: a pipe of 64 KB held it until the read."""
    process = program("import sys; sys.stdout.write('x' * 1_000_000); sys.stderr.write('y' * 200_000)")
    deadline = time.monotonic() + 20
    while process._process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert process._process.poll() == 0
    result = process.result()
    assert (len(result.stdout), len(result.stderr), result.returncode) == (1_000_000, 200_000, 0)
    process.close()
    assert _left(program) == []


def test_the_exit_code_and_the_arguments(program) -> None:
    process = program("import sys; print(open(sys.argv[1][1:]).read().split()); sys.exit(3)")
    result = process.result()
    process.close()
    assert result.returncode == 3
    assert result.stdout.split() == [b"['-dM']"]


def test_close_ends_a_process_that_hangs(program) -> None:
    """The stop of a run must not wait for clang: another run takes the index after 10 s with SIGKILL."""
    process = program("import time; time.sleep(60)")
    start = time.monotonic()
    process.close()
    assert time.monotonic() - start < _clang_cli._KILL_WAIT_S
    assert process._process.returncode is not None
    assert _left(program) == []


def test_the_time_counts_from_the_start(program) -> None:
    """A unit that waits in the queue behind others gets no more time than its own."""
    process = program("import time; time.sleep(60)", timeout=1.5)
    time.sleep(1.6)
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired, match="1.5 seconds"):
        process.result()
    # A time that counts from here takes 1.5 s more.
    assert time.monotonic() - start < 1.0
    process.close()
    assert _left(program) == []


def test_a_result_before_the_end_waits(program) -> None:
    process = program("import time; time.sleep(0.5); print('done')")
    assert process.result().stdout.split() == [b"done"]
    process.close()


def test_a_program_that_does_not_exist_leaves_no_file(program, tmp_path: Path) -> None:
    with pytest.raises(OSError):
        start_clang(str(tmp_path / "no-clang"), ["-dM"], timeout=1, cwd=tmp_path)
    assert _left(program) == []


@pytest.mark.skipif(sys.platform == "win32", reason="the kernel of Windows has no file descriptors of this kind")
def test_many_runs_leave_no_open_file(program) -> None:
    before = len(os.listdir("/dev/fd"))
    for _ in range(5):
        process = program("")
        process.result()
        process.close()
    assert len(os.listdir("/dev/fd")) == before
