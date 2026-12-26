"""Dependency audit + auto-fix + checklist helpers for ``fw-context init``.

Kept separate from ``_init.py`` so ``cmd_init`` stays a thin orchestrator
(cognitive-complexity budget).  Three responsibilities:

1. ``_run_deps_auto_fix`` — full check + auto-fix of pip packages.
2. ``_model_status`` — fresh chat/embed model status (after LLM config).
3. ``_print_checklist`` — the remaining-steps checklist.
4. ``missing_required`` — the critical checks of the installation that
   failed, which make ``init`` end with exit code 1.
"""

from __future__ import annotations

from pathlib import Path

from ..deps import DepCheckResult, installation_checks, run_fixes, run_full_check
from ._init_build import _count_cc_entries

_PIP_DEPS = ("pysqlite3", "sqlite-vec", "libclang-python", "watchfiles", "tomli-w")


def _run_deps_auto_fix(project_root: Path, *, dry_run: bool = False) -> tuple[list[DepCheckResult], list[DepCheckResult]]:
    """Run full check, auto-fix fixable issues, return (before, after) results.

    Passes ``skip_model_pulls=True`` — chat/embed model pulls (multi-GB)
    are owned exclusively by ``prompt_llm_config``; init must never pull a
    model without consent.  Pip packages (pysqlite3, sqlite-vec, libclang,
    watchfiles, tomli-w) are fixed without consent — small and standard.
    ``fix_config=False``: the fix of ``config`` removes values from the
    config files, ``config.toml`` of the team too.  Only
    ``fw-context doctor --fix --only config`` does that, or a full
    ``doctor --fix``.

    In *dry_run* mode, only the check runs (no ``pip install`` side
    effects) — ``after`` equals ``before``.

    The check ``ai-tools`` does not run here.  WHY: it reports the
    instruction files that this run of ``init`` writes in a later step,
    thus the summary named a problem that the same run repairs.  The AI
    tool step and the checklist of ``init`` report the selection.
    """
    from ..deps._checks import CHECK_ORDER

    checks = {name for name, _ in CHECK_ORDER} - {"ai-tools"}
    before = run_full_check(project_root=project_root, subset=checks)
    after = (
        run_fixes(before, project_root=project_root, skip_model_pulls=True, fix_config=False)
        if not dry_run else list(before)
    )
    _print_deps_summary(after)
    return before, after


def _index_exists(cfg) -> bool:
    """Return True when an index database exists for the loaded config.

    The checklist uses this to decide whether to list ``fw-context index``
    as a remaining step.  An empty ``project.id`` means init has not
    written it yet, so no index path is resolvable and the answer is False.
    """
    if not cfg.project.id:
        return False
    return (cfg.index.db_dir / cfg.project.id / "index.db").exists()


def _print_deps_summary(results: list[DepCheckResult]) -> None:
    """Print a compact dependency summary (one line per check).

    Shown after auto-fix so the user sees the final state, not the noisy
    per-``pip install`` output.  Each status maps to a marker (``[ok]`` /
    ``[..]`` skipped / ``[✗]``) plus a one-line ``run: ...`` hint for
    anything that was not fixed.
    """
    print("── Dependencies ──")
    for r in results:
        if r.status == "ok":
            print(f"  [ok]  {r.name}: {r.message}")
        elif r.status == "skipped":
            print(f"  [..]  {r.name}: {r.message}")
        else:
            cmd = f" — run: {r.fix_cmd}" if r.fix_cmd else ""
            print(f"  [✗]  {r.name}: {r.message}{cmd}")
            # WHY: a check without a fix command (the clang program, a
            # system package) printed no repair at all.
            if not r.fix_cmd and r.instructions:
                for line in r.instructions.splitlines():
                    print(f"        {line}")


def _failed_installation_checks(results: list[DepCheckResult]) -> list[DepCheckResult]:
    """The checks of the installation that failed: not ok, and not skipped for a failed prerequisite."""
    names = installation_checks()
    return [r for r in results if r.name in names and r.status not in ("ok", "skipped")]


def missing_required(results: list[DepCheckResult]) -> list[DepCheckResult]:
    """The critical checks of the installation that failed after the fixes.

    WHY: ``init`` printed "Setup complete" and ended with exit code 0 when
    libclang or pysqlite3 was missing, and no index run can work then.
    """
    return [r for r in _failed_installation_checks(results) if r.critical]


def _model_status(project_root: Path) -> dict[str, DepCheckResult]:
    """Re-check chat/embed model status against a freshly loaded config.

    Used by the checklist AFTER ``prompt_llm_config`` so the ``[model]``
    entries reflect what was actually pulled interactively — not the
    pre-fix ``after_results`` where models were deliberately left as
    ``missing`` (``skip_model_pulls=True``).
    """
    from ..config import load as load_config
    from ..deps._checks import check_ollama_chat_model, check_ollama_embed_model

    cfg = load_config(project_root=project_root)
    return {
        "chat-model": check_ollama_chat_model(cfg.llm),
        "embed-model": check_ollama_embed_model(cfg.llm),
    }


def _print_checklist(
    after_results: list[DepCheckResult],
    model_results: dict[str, DepCheckResult],
    *,
    build_ok: bool,
    cc_path: Path | None,
    build_system: str | None,
    tools_registered: list[str],
    index_exists: bool,
    build_skipped: bool = False,
    multi_variant: bool = False,
    ai_tools_missing: bool = False,
) -> None:
    """Print the remaining-steps checklist, grouped by category.

    Categories: ``[system]`` (sudo packages), ``[model]`` (ollama pull),
    ``[ai-tools]`` (the selection of the AI tools), ``[build]`` (compile
    DB), ``[index]`` (indexing).

    *ai_tools_missing* is True when the user selected no AI tool for the
    machine: ``init`` then wrote no file of an AI tool, and the list names
    the command that selects the tools.
    """
    print("\n── Checklist ──")

    # ── Done ──
    done: list[str] = []
    pip_ok = sum(1 for r in after_results if r.name in _PIP_DEPS and r.status == "ok")
    if pip_ok:
        done.append(f"pip dependencies ({pip_ok}/{len(_PIP_DEPS)})")
    if build_ok and cc_path is not None:
        done.append(f"compile_commands.json ({_count_cc_entries(cc_path)} entries)")
    if tools_registered:
        done.append(f"AI tool configuration ({', '.join(tools_registered)})")

    if done:
        print("  Done:")
        for item in done:
            print(f"    ✓ {item}")

    # ── Remaining ──
    # ``needs_init_rerun`` marks items fixed by re-running ``init`` (deps,
    # models, build params).  The ``[build]`` multi-variant and ``[index]``
    # items are fixed by ``fw-context index --build``, not by init.
    remaining: list[tuple[str, str]] = []
    needs_init_rerun = False
    # Each check of the installation that failed, with its repair.  WHY not
    # only libclang-so: the clang program, the clang headers and a pip
    # package whose fix failed were not in the list.
    for failed in _failed_installation_checks(after_results):
        repair = failed.fix_cmd or failed.instructions or "fw-context doctor"
        remaining.append(("[system]", f"{failed.name}: {failed.message}\n" + repair))
        needs_init_rerun = True

    for name, label in (("chat-model", "chat model"), ("embed-model", "embedding model")):
        r = model_results.get(name)
        if r is not None and r.status == "missing":
            remaining.append(("[model]", r.fix_cmd or f"ollama pull <{label}>"))
            needs_init_rerun = True

    if ai_tools_missing:
        from ..config.tools import TOOLS

        remaining.append((
            "[ai-tools]",
            f"fw-context ai-tools enable <id>  (IDs: {', '.join(TOOLS)})\n"
            "No AI tool is selected: init wrote no file of an AI tool",
        ))
        needs_init_rerun = True

    if not build_ok:
        if multi_variant:
            remaining.append(
                ("[build]", "compile_commands.json — multi-variant project: run 'fw-context index --build'")
            )
        elif build_skipped:
            remaining.append(
                ("[build]", "compile_commands.json — re-run init without --skip-build (or fw-context index --build)")
            )
            needs_init_rerun = True
        else:
            remaining.append(("[build]", "compile_commands.json — set build system / build params and re-run init"))
            needs_init_rerun = True

    if not index_exists:
        remaining.append(("[index]", "fw-context index --build"))

    if remaining:
        print("  Remaining:")
        for i, (cat, cmd) in enumerate(remaining, start=1):
            first, *rest = cmd.splitlines()
            print(f"    {cat:<10} {i}. {first}")
            for line in rest:
                print(f"    {'':<10}    {line}")
        if needs_init_rerun:
            print("\n  (re-run `fw-context init` after fixing remaining items — it is safe to re-run)")
