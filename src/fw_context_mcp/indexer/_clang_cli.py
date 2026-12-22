"""Run the clang command (not libclang) with the flags of a unit.

Two passes run clang as a program: the expansion of the macros
(``clang -dM -E``, macros.py) and the preprocessor of the assembly units
(``clang -E -C``, asm.py).  Both give it the flags of a unit, thus they
find the same binary and pass the flags the same way.  :func:`run_clang`
waits for the end of clang.  :func:`start_clang` does not: the macros pass
starts the next units meanwhile.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import ExitStack
from functools import lru_cache
from pathlib import Path
from typing import IO

from ..utils import CLANG_POSIX_RESPONSE_FILE, response_file

log = logging.getLogger(__name__)

#: How long :meth:`ClangProcess.close` waits for a process that it killed.
_KILL_WAIT_S = 5.0

#: How long one wait for the end of clang takes.  WHY not one wait for the
#: whole time: on Windows Python runs the handler of a stop only when the wait
#: returns, thus the stop of a run came after the end of clang.
_WAIT_SLICE_S = 0.1

#: The places where the installer of LLVM for Windows puts clang.  The
#: installer does not always put its bin directory on PATH.
_WINDOWS_LLVM = (
    r"C:\Program Files\LLVM\bin\clang.exe",
    r"C:\Program Files (x86)\LLVM\bin\clang.exe",
)


@lru_cache(maxsize=1)
def clang_binary() -> str:
    """Return the clang command: from PATH, else from the install place of LLVM on Windows.

    Without either, the result is ``"clang"``, and the start of the
    program raises FileNotFoundError, which each caller reports.
    """
    found = shutil.which("clang")
    if found:
        return found
    if sys.platform == "win32":
        for candidate in _WINDOWS_LLVM:
            if Path(candidate).exists():
                return candidate
    return "clang"


def run_clang(
    binary: str, arguments: Sequence[str], *, timeout: float, cwd: str | Path | None
) -> subprocess.CompletedProcess[bytes]:
    """Run *binary* with *arguments* in a response file, and return the result in bytes.

    WHY a response file: the flags of one unit can be longer than the
    command line of Windows (32767 characters).  CreateProcess then fails
    with error 206, and Python raises FileNotFoundError for it.  Measured:
    32798 characters for one unit of an ESP32 project, and the expansion of
    each such unit was skipped as if clang were missing.  The option
    ``--rsp-quoting=posix`` makes each host read the file the same way.
    """
    with response_file(arguments) as args_file:
        return subprocess.run(
            [binary, CLANG_POSIX_RESPONSE_FILE, f"@{args_file}"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, cwd=cwd, check=False,
        )


class ClangProcess:
    """A clang that runs while the caller does other work.

    The output goes to temporary files and not to pipes: a pipe holds 64 KB,
    and clang then waits until somebody reads it, thus several processes ran
    one after the other.  No thread reads or waits.  WHY no threads: the stop
    of a run is an exception in the main thread, and a thread that waits for
    clang does not see it.

    The caller must call :meth:`close` for each instance, also after an error.
    """

    def __init__(self, binary: str, arguments: Sequence[str], *, timeout: float, cwd: str | Path | None) -> None:
        """Start *binary* with *arguments* in a response file (see :func:`run_clang`).  Raises OSError when it cannot start."""
        self._timeout = timeout
        self._deadline = time.monotonic() + timeout
        with ExitStack() as files:
            args_file = files.enter_context(response_file(arguments))
            self._stdout: IO[bytes] = files.enter_context(tempfile.TemporaryFile(prefix="fwctx-out-"))
            self._stderr: IO[bytes] = files.enter_context(tempfile.TemporaryFile(prefix="fwctx-err-"))
            self._process = subprocess.Popen(
                [binary, CLANG_POSIX_RESPONSE_FILE, f"@{args_file}"],
                stdin=subprocess.DEVNULL, stdout=self._stdout, stderr=self._stderr, cwd=cwd,
            )
            # From here close() removes the files.
            self._files = files.pop_all()

    def result(self) -> subprocess.CompletedProcess[bytes]:
        """Wait for the end and return the result, as :func:`run_clang` does.

        Raises ``subprocess.TimeoutExpired`` when clang still runs *timeout*
        seconds after its start.
        """
        while True:
            remaining = self._deadline - time.monotonic()
            try:
                returncode = self._process.wait(min(max(0.0, remaining), _WAIT_SLICE_S))
                break
            except subprocess.TimeoutExpired:
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self._process.args, self._timeout) from None
        output = []
        for stream in (self._stdout, self._stderr):
            stream.seek(0)
            output.append(stream.read())
        return subprocess.CompletedProcess(self._process.args, returncode, *output)

    def kill(self) -> None:
        """Kill clang when it still runs, and do not wait for its end."""
        if self._process.poll() is None:
            self._process.kill()

    def close(self, deadline: float | None = None) -> None:
        """Kill clang when it still runs, wait for its end, and remove its files.

        *deadline* (``time.monotonic``) limits the wait; the default is
        :data:`_KILL_WAIT_S` from now.  WHY a limit: a process that waits for
        a network disk does not end, and the exception that stops a run can
        come inside a wait of ``Popen`` and leave its lock held, thus a wait
        without a limit never ended.
        """
        try:
            if self._process.poll() is None:
                self._process.kill()
                limit = _KILL_WAIT_S if deadline is None else max(0.0, deadline - time.monotonic())
                try:
                    self._process.wait(limit)
                except subprocess.TimeoutExpired:
                    log.warning("clang (pid %d) did not end after its kill", self._process.pid)
        finally:
            self._files.close()


def close_deadline() -> float:
    """Return the deadline for the close of several processes that were killed together."""
    return time.monotonic() + _KILL_WAIT_S


def start_clang(
    binary: str, arguments: Sequence[str], *, timeout: float, cwd: str | Path | None
) -> ClangProcess:
    """Start *binary* with *arguments* and return at once; the caller closes the result."""
    return ClangProcess(binary, arguments, timeout=timeout, cwd=cwd)
