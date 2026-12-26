"""Auto-install functions for fixable dependencies.

Each fix function accepts a ``DepCheckResult`` and an optional project
root, then attempts to install or repair the dependency.  Returns
``(ok, message)``.

WHY: ``fw-context doctor --fix`` must be able to repair common issues
without the user typing multiple shell commands.  Each fix is a
separate function so the registry can map check names to fix actions
and so individual fixes can be tested in isolation.

Design:
* ``_pip_install`` wraps pip/uv with timeout and error handling.
* ``_ollama_pull`` uses the CLI binary when available (better UX
  with progress bar), falls back to HTTP API.
* Fix functions are thin wrappers — the real logic lives in the
  shared helpers to avoid duplication.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from shutil import which
from typing import Any

# Seconds without progress before a model pull is killed.  Pulling a
# multi-GB model can legitimately run far longer than any fixed timeout,
# so the timeout is stall-based: only an absence of progress (no new
# bytes) for this long aborts the pull.
STALL_TIMEOUT = 300


def _pip_install(package: str) -> tuple[bool, str]:
    """Install a Python package. Returns (ok, output)."""
    return _pip(["install", package])


def _pip(arguments: list[str]) -> tuple[bool, str]:
    """Run pip (or uv pip) with *arguments* in the environment of fw-context. Returns (ok, output).

    WHY (uv preference): ``uv pip install`` is 10-100× faster than
    ``pip install`` for cached packages.  However, uv only works inside
    a virtual environment (it requires VIRTUAL_ENV or a venv).  We
    check for both uv binary AND VIRTUAL_ENV before using it, then
    fall back to ``sys.executable -m pip`` which knows its own venv
    implicitly.
    """
    # Prefer uv only when inside a venv (VIRTUAL_ENV set) — otherwise
    # uv pip install fails with "No virtual environment found".
    # Always fall back to sys.executable which knows where its own venv is.
    if which("uv") and os.environ.get("VIRTUAL_ENV"):
        # `uv pip uninstall` never asks, and it refuses `-y` as an unknown
        # argument (measured with uv 0.11.7).
        rest = [a for a in arguments[1:] if not (arguments[0] == "uninstall" and a == "-y")]
        cmd = ["uv", "pip", arguments[0], "--python", sys.executable, *rest]
    else:
        cmd = [sys.executable, "-m", "pip", *arguments]

    # WHY PYTHONIOENCODING and UTF-8: pip writes the ANSI code page to a
    # pipe on Windows, and a character outside it (a path of the profile)
    # stopped pip with UnicodeEncodeError (measured on Windows 11 with a
    # Python child).  uv writes UTF-8.  Only a person reads the output, thus
    # a byte that is no UTF-8 becomes U+FFFD.
    try:
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=180,
        )
        if result.returncode == 0:
            return True, result.stdout.strip() or "installed"
        return False, result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
    except FileNotFoundError:
        return False, f"installer not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return False, "timed out after 180 s"


def _ollama_pull(model: str, url: str) -> tuple[bool, str]:
    """Pull an Ollama model onto the server at *url*. Returns (ok, output).

    *url* is the server that the check asks for the model: ``[llm]
    ollama_url`` for the embedding model, and the Ollama server of the
    chat calls for the chat model.  WHY no default: without the url, the
    pull goes to the local server.  With a remote ``ollama_url``, the
    model is then on the wrong server, or the pull fails.  The recheck
    then finds the model missing.

    WHY (CLI-first): The ``ollama pull`` CLI shows a progress bar and
    is already authenticated for self-hosted registries.  The HTTP API
    fallback exists for headless servers where the CLI is not installed
    but Ollama is running as a daemon.

    WHY stall-based timeout: a multi-GB pull may legitimately run for
    tens of minutes on a slow link.  A fixed timeout would kill a
    healthy download.  Instead the pull is aborted only when progress
    STOPS — no new bytes for ``STALL_TIMEOUT`` seconds means it is hung.
    """
    if which("ollama"):
        try:
            return _pull_via_cli(model, url)
        except FileNotFoundError:
            pass

    return _pull_via_api(model, url)


def _stalled(model: str, url: str) -> str:
    """Return the message of a pull that made no progress, with the manual command for the server at *url*."""
    from ..llm.ollama import ollama_pull_command
    from ._instructions import get_platform_info

    return (
        f"pull stalled — no progress for {STALL_TIMEOUT}s; "
        f"run `{ollama_pull_command(model, url, get_platform_info()['system'])}` manually"
    )


def _kill(proc: subprocess.Popen) -> None:
    """Terminate a subprocess, escalating to SIGKILL when it ignores SIGTERM."""
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass


def _extract_cli_error(tail: bytes) -> str:
    """Return the last meaningful error line from a merged ``ollama pull`` stream.

    Ollama prints carriage-return progress updates; on failure it emits an
    ``Error: ...`` line.  Splitting on both ``\\r`` and ``\\n`` and preferring
    a line that mentions "error" avoids returning garbled progress-bar bytes
    as the failure message.
    """
    text = tail.decode(errors="replace")
    parts = [p.strip() for p in text.replace("\r", "\n").split("\n") if p.strip()]
    for p in reversed(parts):
        if "error" in p.lower():
            return p
    return parts[-1] if parts else ""


def _pull_via_cli(model: str, url: str) -> tuple[bool, str]:
    """Pull *model* via the ``ollama`` CLI with a stall-based timeout.

    The CLI asks the server that ``OLLAMA_HOST`` names, thus the call sets
    it to *url*.  Without it, the CLI uses its own default server, or the
    ``OLLAMA_HOST`` of the shell, and not the server of the check.

    Reads the merged stdout+stderr stream from a background thread and
    echoes it to stderr, so the CLI progress bar stays visible during the
    pull.  Any new byte resets the stall clock; ``STALL_TIMEOUT`` seconds
    without bytes kills the process.

    WHY a reader thread instead of ``select``: ``select.select`` waits only
    on sockets on Windows, not on subprocess pipes, so the previous raw-fd
    approach would crash there.  A thread performing a blocking ``read`` is
    portable and keeps the same incremental-progress semantics.
    """
    import threading
    import time

    proc = subprocess.Popen(
        ["ollama", "pull", model],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "OLLAMA_HOST": url},
    )
    # Progress state is shared between the reader thread and this loop, so it
    # is guarded by a lock — a plain closure variable would be a data race.
    # ollama (a Go binary) writes progress to stderr unbuffered, so bytes
    # arrive promptly even when stdout is not a TTY (no block-buffer stalls).
    lock = threading.Lock()
    state: dict = {"last_byte": time.monotonic(), "tail": b""}

    def _read_stream() -> None:
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                sys.stderr.write(chunk.decode(errors="replace"))
                sys.stderr.flush()
                with lock:
                    state["last_byte"] = time.monotonic()
                    state["tail"] = (state["tail"] + chunk)[-4096:]
        except OSError:
            pass

    reader = threading.Thread(target=_read_stream, daemon=True)
    reader.start()
    try:
        while proc.poll() is None:
            with lock:
                last = state["last_byte"]
            if time.monotonic() - last > STALL_TIMEOUT:
                _kill(proc)
                reader.join(timeout=1.0)
                return False, _stalled(model, url)
            time.sleep(1.0)
        reader.join(timeout=5.0)
        # End the progress bar on a clean line — a trailing ``\r`` update
        # would otherwise leave the caller's result message mid-line.
        sys.stderr.write("\n")
        sys.stderr.flush()
        with lock:
            tail = state["tail"]
        if proc.returncode == 0:
            return True, "pulled"
        return False, _extract_cli_error(tail) or f"exit {proc.returncode}"
    finally:
        if proc.poll() is None:
            _kill(proc)


def _pull_via_api(model: str, url: str) -> tuple[bool, str]:
    """Pull *model* via the Ollama HTTP API with a stall-based timeout.

    Streams ``/api/pull`` and folds ``status``/``error`` from the
    NDJSON stream.  A stall is enforced by the httpx per-chunk ``read``
    timeout (``STALL_TIMEOUT``) — if the server stops sending bytes for
    that long, ``httpx.ReadTimeout`` fires and is reported as a stall.
    A long "verifying sha256 digest" phase (which keeps emitting lines)
    does not trigger a false abort, because each received line resets the
    read deadline.
    """
    import json

    import httpx

    from .. import net

    try:
        with net.stream(
            "POST",
            f"{url.rstrip('/')}/api/pull",
            json={"name": model, "stream": True},
            timeout=httpx.Timeout(connect=10.0, read=STALL_TIMEOUT, write=10.0, pool=10.0),
        ) as resp:
            resp.raise_for_status()
            status = "unknown"
            for line in resp.iter_lines():
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                status = data.get("status", status)
                if data.get("error"):
                    return False, data["error"]
                if status == "success":
                    return True, "pulled via API"
            if status == "success":
                return True, "pulled via API"
            return False, status or "unknown API error"
    except httpx.ConnectError:
        return False, f"Ollama not reachable at {url}"
    except httpx.ReadTimeout:
        return False, _stalled(model, url)
    except httpx.HTTPError as e:
        return False, str(e)
    except OSError as e:
        return False, str(e)


# ── Fix functions (one per fixable dependency) ──────────────────────────


def fix_pysqlite3(_result, _project_root=None) -> tuple[bool, str]:
    """Install pysqlite3."""
    return _pip_install("pysqlite3")


def fix_sqlite_vec(_result, _project_root=None) -> tuple[bool, str]:
    """Install sqlite-vec."""
    return _pip_install("sqlite-vec")


def fix_libclang_python(_result, _project_root=None) -> tuple[bool, str]:
    """Install the libclang-ng wheel that fw-context declares, and remove the old ``libclang``.

    WHY the reinstall after the removal: the two install the same ``clang``
    package, thus the removal of ``libclang`` also removes files that
    libclang-ng wrote.

    WHY the removal also when another package of the environment needs
    ``libclang``: the two packages write the same files, thus that package
    gets the files of libclang-ng anyway, and fw-context the files of
    whichever package pip wrote last.  No environment holds both correctly.
    """
    import importlib.metadata

    from ..indexer._clang_resource import libclang_requirement

    try:
        importlib.metadata.version("libclang")
    except importlib.metadata.PackageNotFoundError:
        pass
    else:
        ok, output = _pip(["uninstall", "-y", "libclang"])
        if not ok:
            return False, f"cannot remove the old libclang: {output}"
    return _pip(["install", "--force-reinstall", "--no-deps", libclang_requirement()])


def fix_watchfiles(_result, _project_root=None) -> tuple[bool, str]:
    """Install watchfiles."""
    return _pip_install("watchfiles")


def fix_tomli_w(_result, _project_root=None) -> tuple[bool, str]:
    """Install tomli-w (required for config writes during init)."""
    return _pip_install("tomli-w")


def _no_model_to_pull(result) -> tuple[bool, str] | None:
    """Refuse a pull when the check did not find the model missing.

    WHY: ``run_fixes`` also calls a fix for ``degraded``, for example a
    chat server that gives no model list.  Such a result names no model,
    thus the pull took the name ``"unknown"``.  The message of the failed
    pull then replaced the message of the check.
    """
    if result.status == "missing":
        return None
    return False, f"no model to pull: {result.message}"


def fix_chat_model(result, _project_root=None) -> tuple[bool, str]:
    """Pull the configured chat model onto the Ollama server of the chat calls.

    That server is ``ollama_url``, or the Ollama server of ``chat_api_base``
    (`chat_router.chat_ollama_server`), the server that the check asks.
    """
    from ..llm.chat_router import chat_ollama_server
    from . import load_project_config

    if refused := _no_model_to_pull(result):
        return refused
    cfg = load_project_config(_project_root).llm
    server = chat_ollama_server(cfg)
    if server is None:
        return False, "an OpenAI-compatible API (the chat profile) runs the chat model; Ollama cannot pull it"
    return _ollama_pull(cfg.model, server)


def fix_embed_model(result, _project_root=None) -> tuple[bool, str]:
    """Pull the configured embedding model onto the Ollama server of the embeddings (``ollama_url``).

    WHY the model name comes from the config and not from ``fix_cmd``:
    ``fix_cmd`` is a shell command for a person, and it starts with the
    setting of ``OLLAMA_HOST``.  The check read the same config.
    """
    from . import load_project_config

    if refused := _no_model_to_pull(result):
        return refused
    cfg = load_project_config(_project_root).llm
    return _ollama_pull(cfg.embed_model, cfg.ollama_url)




def fix_sqlite_ext(_result, _project_root=None) -> tuple[bool, str]:
    """Cannot auto-fix — Python must be reinstalled with --enable-loadable-sqlite-extensions."""
    return False, (
        "sqlite3 loadable extensions are not enabled. "
        "Reinstall Python with --enable-loadable-sqlite-extensions "
        "(e.g. PYTHON_CONFIGURE_OPTS=\"--enable-loadable-sqlite-extensions\" pyenv install <version>), "
        "or install pysqlite3 as a workaround."
    )

def fix_clang_resource(_result, _project_root=None) -> tuple[bool, str]:
    """Unpack the clang compiler headers that ship with fw-context.

    WHY the bundled archive and not the package manager: it needs no network
    and no administrator rights, and works the same on Linux, macOS and
    Windows.  Its SHA-256 is checked against ``SOURCE.json``.
    """
    from ..indexer._clang_resource import InstallError, install_managed, libclang_major

    major = libclang_major()
    if major is None:
        return False, "the libclang version is not known"
    try:
        include = install_managed(major)
    except InstallError as error:
        return False, str(error)
    return True, f"clang {major} headers installed in {include}"


def fix_obsolete_files(_result, project_root=None) -> tuple[bool, str]:
    """Remove what an older fw-context wrote and no version uses (``housekeeping.clean``)."""
    from ..housekeeping import clean
    from ..utils import resolve_project_root

    try:
        root: Path | None = resolve_project_root(str(project_root) if project_root else None)
    except OSError:
        root = None
    # The files under the index lock of the project (housekeeping.clean).
    report = clean(root, quiet=True, lock=True)
    removed = f"removed {len(report.lines())} item(s) of an older fw-context"
    if report.lines():
        removed += ": " + "; ".join(report.lines())
    if report.failures:
        # The message names what went too: doctor shows only "fix failed"
        # and this text, and a removed key in config.toml needs a commit.
        failed = "; ".join(f"cannot clean {path}: {reason}" for path, reason in report.failures)
        return False, f"{removed}; {failed}" if report.lines() else failed
    return True, removed


def fix_config(_result, project_root=None) -> tuple[bool, str]:
    """Remove each config value that ``load`` cannot use (``housekeeping.remove_unusable_values``).

    The value of a lower file, or the default, then applies to each
    removed key.  ``local.toml`` and the global config get a ``.bak`` copy
    of the old text first.  ``config.toml`` of a project gets no copy,
    because git holds its old text.
    """
    from ..housekeeping import remove_unusable_values
    from ..utils import resolve_project_root

    try:
        root: Path | None = resolve_project_root(str(project_root) if project_root else None)
    except OSError:
        root = None
    from .._llm_profile_migration import migrate_llm_profiles

    # First the old [llm] backend keys: they become LLM profiles.
    migration = migrate_llm_profiles(root)
    report = remove_unusable_values(root)
    changes = migration.removed_keys + report.removed_keys
    comments = "; ".join(f"{path}: {label}" for path, label in migration.comment_changes)
    failures = migration.failures + report.failures
    removed = "; ".join(f"{path}: {label}" for path, label in changes)
    message = f"changed {len(changes)} config value(s) that fw-context cannot use: {removed}"
    if comments:
        message += f"; changed comments: {comments}"
    if failures:
        failed = "; ".join(f"{path}: {reason}" for path, reason in failures)
        return False, f"{message}; {failed}" if changes or comments else failed
    return True, message


def fix_llm_models(_result, project_root=None) -> tuple[bool, str]:
    """Bring the list of the models of the global config to the list of this release (``config._model_list``).

    The global config is made from the template first when it is not
    there.  Comments stay.  An entry that the user changed stays.
    """
    import tomlkit

    from .. import __version__
    from ..config import settings
    from ..config._model_list import sync_global_config

    try:
        path = settings._ensure_global_config()
        report = sync_global_config(path, version=__version__)
    except (OSError, UnicodeDecodeError, tomlkit.exceptions.ParseError) as e:
        return False, f"cannot change the list of the models: {e}"
    lines = report.lines()
    return True, (f"{path}: " + "; ".join(lines)) if lines else "the list of the models was the list of this release"


def fix_llm_profile(_result, project_root: str | Path | None = None) -> tuple[bool, str]:
    """Make ``local.toml`` select the Ollama profile of this machine (``check_llm_profile``).

    The findings are read again: the state can change after the check.
    """
    from ..config import settings
    from ._checks import profile_findings

    findings = profile_findings(project_root)
    if findings.fix_profile is None or findings.root is None:
        return False, "nothing to fix: the check gives no profile to write"
    try:
        if findings.fix_profile:
            settings._update_local_toml(findings.root, {"profile": findings.fix_profile})
        else:
            settings._update_local_toml(findings.root, {}, clear_keys=["profile"])
    except (OSError, settings.ConfigError) as exc:
        return False, f".fw-context/local.toml cannot be changed: {exc}"
    if findings.fix_profile:
        return True, f".fw-context/local.toml selects the Ollama profile {findings.fix_profile!r}"
    return True, ".fw-context/local.toml selects no profile: the global default (the Ollama profile) applies"


# ── Registry ────────────────────────────────────────────────────────────


FIXABLE: dict[str, Any] = {
    "pysqlite3": fix_pysqlite3,
    "sqlite-vec": fix_sqlite_vec,
    "libclang-python": fix_libclang_python,
    "watchfiles": fix_watchfiles,
    "tomli-w": fix_tomli_w,
    "chat-model": fix_chat_model,
    "embed-model": fix_embed_model,
    "sqlite-ext": fix_sqlite_ext,
    "clang-resource": fix_clang_resource,
    "obsolete-files": fix_obsolete_files,
    "config": fix_config,
    "llm-models": fix_llm_models,
    "llm-profile": fix_llm_profile,
}


def run_fix(name: str, result, project_root: str | Path | None = None) -> tuple[bool, str]:
    """Run the fix for *name*. Returns (ok, message).

    WHY (registry dispatch): A dictionary lookup is safer and more
    testable than if/elif chains.  New fixes can be added by
    registering a function in FIXABLE without modifying dispatch logic.
    """
    fn = FIXABLE.get(name)
    if fn is None:
        return False, f"no fix available for '{name}'"
    try:
        return fn(result, project_root)
    except Exception as exc:
        return False, str(exc)
