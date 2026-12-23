"""CLI entry point for the ``fw-context`` tool.

This module owns the top-level ``fw-context`` command dispatched to users.
It is responsible for:

* Parsing CLI arguments via ``argparse`` subcommands.
* Running fast pre-flight dependency checks on every invocation
  (except ``doctor`` / ``--version`` / ``--help``) so broken installs
  fail immediately with actionable error messages.
* Formatting verbose output with phase headers when the user passes
  ``--verbose``.
* Mapping subcommand names to their implementation modules (each in a
  private ``_*.py`` file under this package).

Subcommands are implemented in separate modules to keep argument
registration concise and to avoid importing heavy dependencies
(libclang, httpx) until the user actually runs the command.
"""

# ruff: noqa: I001 — lazy imports in functions must stay near use sites

from __future__ import annotations

import argparse
import logging
import os
import sys

from .. import __version__


log = logging.getLogger(__name__)


def _positive_int(text: str) -> int:
    """Parse an integer of 1 or more, for argparse ``type=``.

    WHY: ``type=int`` accepts 0 and negative numbers.  ``cache push --batch
    -5`` then gave an empty loop and the false result "Done: 0 inserted, N
    already on" with exit 0.  argparse shows the ``ArgumentTypeError`` text
    as a usage error.
    """
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"{value} is less than 1")
    return value


class VerboseFormatter(logging.Formatter):
    """Structured output with phase headers for ``--verbose`` mode.

    Phase headers are emitted via ``log.info("", extra={"phase": "name"})``
    and rendered as framed separators.  Body messages are indented.  Phase
    results (single-line summaries) use ``extra={"result": True}`` to align
    timing info right after the phase header on the same line.

    WHY: Indexing can take minutes and goes through many phases (compile,
    parse, extract refs, embeddings, LLM analysis).  A flat stream of log
    lines makes it impossible to tell which phase is currently running or
    how long each took.  This formatter groups output by phase so the user
    can see progress at a glance and identify slow phases.
    """

    WIDTH: int = 60

    def format(self, record: logging.LogRecord) -> str:
        """Render a log record with phase-aware formatting.

        Three render modes:
        * ``extra={"phase": "name"}`` — framed phase header, delimits a new phase.
        * ``extra={"result": True}`` — same-line summary after the phase header,
          typically contains timing information.
        * default — indented body line within the current phase.

        WHY: A single formatter class replaces having to sprinkle print()
        calls throughout the indexing pipeline.  All code logs normally;
        the formatter decides the visual structure.
        """
        msg = record.getMessage()

        # Phase header — printed once when a new phase begins.
        # The caller emits this via log.info("", extra={"phase": "extracting refs"})
        phase = getattr(record, "phase", None)
        if phase:
            header = f"── {phase} "
            padding = max(2, self.WIDTH - len(header))
            return "\n" + header + ("─" * padding)

        # Phase result — printed on the same visual line as the header.
        # Used to show elapsed time without breaking the grouping.
        if getattr(record, "result", False):
            return f"  {msg}"

        # Regular message within a phase — indented to show subordination.
        return f"  {msg}"


def main() -> None:
    """Entry point for the ``fw-context`` CLI — dispatches subcommands.

    Subcommands: index, search, list, status, init, export, cache, db,
    watch, finetune, analyze, doctor, cleanup, version.  Parses arguments via
    argparse and calls the corresponding ``cmd_*`` handler.

    WHY: All CLI subcommands share common setup (pre-flight checks,
    logging, error formatting).  Centralizing that here avoids
    duplicating it in every ``cmd_*`` function and ensures consistent
    behaviour regardless of which subcommand is invoked.
    """
    from ..utils import use_utf8_stdio

    use_utf8_stdio()
    # ── Fast pre-flight: critical dependency checks (<50ms) ──
    # Skipped for doctor/init/quickstart (they run their own dependency
    # audit), and for version/--version/--help/-h.
    # WHY: Fail-fast for broken installs.  Most CLI errors come from
    # missing pysqlite3 or sqlite-vec.  Running a 50 ms check on every
    # invocation catches those before the user wastes time waiting for a
    # command that will inevitably crash.  The FW_CONTEXT_SKIP_PREFLIGHT
    # env var provides an escape hatch for CI/test environments.
    _argv = sys.argv[1:] if len(sys.argv) > 1 else []
    # The subcommand is the first non-flag token (e.g. "-v index" → "index").
    # Matching only that token — not every argv element — avoids skipping
    # preflight when a subcommand ARGUMENT happens to equal "init"/"doctor".
    _subcmd = next((a for a in _argv if not a.startswith("-")), None)
    if (
        os.environ.get("FW_CONTEXT_SKIP_PREFLIGHT") is None
        and _subcmd not in ("doctor", "init", "quickstart", "version")
        and not any(a in ("--version", "--help", "-h") for a in _argv)
    ):
        from ..deps import run_preflight

        failures = [r for r in run_preflight() if r.status != "ok"]
        if failures:
            for r in failures:
                print(
                    f"fw-context: error: [{r.status.upper()}] {r.name}: {r.message}",
                    file=sys.stderr,
                )
                if r.fix_cmd:
                    print(f"  auto-fix: {r.fix_cmd}", file=sys.stderr)
                if r.instructions:
                    print(f"  {r.instructions}", file=sys.stderr)
            sys.exit(1)

    # ── Argument parser — top-level flags + subcommand dispatch ──
    # Each subcommand is registered inline (not via entry_points)
    # because argparse subparsers need lazy imports to avoid pulling in
    # heavy modules (libclang, httpx) before the subcommand is selected.
    parser = argparse.ArgumentParser(prog="fw-context", description="Firmware code intelligence")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--version",
        action="version",
        version=f"fw-context-mcp {__version__}",
        help="Show version and exit",
    )
    sub = parser.add_subparsers(dest="cmd")

    from ._index import cmd_index  # noqa: I001
    p_index = sub.add_parser(
        "index",
        help="Build the symbol index from compile_commands.json (reuses existing compile_commands.json, builds only if missing)",
    )
    p_index.add_argument("-v", "--verbose", action="store_true")
    p_index.add_argument(
        "compile_commands",
        nargs="?",
        default=None,
        metavar="compile_commands.json",
        help="Use an explicit compile_commands.json (skips build)",
    )
    p_index.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_index.add_argument(
        "--build", action="store_true", help="Force a clean build and regenerate compile_commands.json"
    )
    p_index.add_argument(
        "--no-clean",
        action="store_true",
        help="With --build: skip clean, do incremental build (may produce incomplete compile_commands.json)",
    )
    p_index.add_argument("--vendor-paths", nargs="*", default=None,
                         help="Vendor/SDK directories.  Added to what the build "
                              "system detects, and REPLACES [index] vendor_paths. "
                              "A [[build.variants]] entry adds to this.")
    p_index.add_argument("--project-paths", nargs="*", default=None,
                         help="Project directories.  They win over every vendor "
                              "pattern, and REPLACE [index] project_paths. "
                              "A [[build.variants]] entry adds to this.")
    p_index.add_argument("--name", metavar="NAME", help="Project name override")
    p_index.add_argument("--no-refs", action="store_true", help="Skip cross-reference indexing (on by default)")
    p_index.add_argument(
        "-j", "--jobs", type=_positive_int, metavar="N", default=None,
        help="Parse with N processes (default: [index] jobs, or one for each physical core that the free memory "
             "permits). 1 uses no other process. The index is the same with each value",
    )
    p_index.add_argument("--no-embeddings", action="store_true", dest="no_embeddings", help="Skip embedding generation")
    p_index.add_argument(
        "--embeddings",
        action="store_true",
        dest="embeddings",
        default=None,
        help="Generate symbol embeddings (default)",
    )
    p_index.add_argument(
        "--analyze",
        action="store_true",
        dest="analyze",
        default=False,
        help="Generate LLM-based symbol analysis (summary, inputs, outputs)",
    )
    p_index.add_argument("--no-analyze", action="store_true", dest="no_analyze", help="Skip LLM analysis generation")
    p_index.add_argument(
        "--llm", metavar="PROFILE",
        help="The LLM profile of the analysis of this run (default: the profile of the project; on a terminal "
             "with two profiles or more, a question at the start)",
    )
    p_index.add_argument(
        "--analyze-vendor", action="store_true", dest="analyze_vendor", default=False,
        help="Also analyze vendor/SDK code (mbed-os, Zephyr, etc.)",
    )
    p_index.add_argument(
        "--no-analyze-vendor", action="store_true", dest="no_analyze_vendor",
        help="Skip vendor/SDK analysis (overrides config)",
    )
    p_index.add_argument(
        "--force",
        action="store_true",
        help="Force re-index of all files, embeddings, overrides, and caches (skip the hash checks). "
        "The LLM analysis comes from the cache: use --force-llm for a new analysis",
    )
    p_index.add_argument(
        "--force-llm",
        action="store_true",
        dest="force_llm",
        default=False,
        help="Make the LLM analysis of each symbol again, and replace the entries of the cache. "
        "It turns on the analysis. It takes much longer than an index run",
    )
    p_index.add_argument(
        "--background",
        action="store_true",
        dest="background",
        default=False,
        help="The mode of the file-watcher daemon. The run does not rebuild or repair "
        "compile_commands.json, builds only with a backend that can build on its own, "
        "and prunes no registry row",
    )
    p_index.add_argument(
        "--takeover",
        action="store_true",
        default=False,
        help="Terminate another running foreground index run for this project instead of refusing "
        "(a background run is always taken over)",
    )
    p_index.add_argument(
        "--variant",
        metavar="NAME",
        help="Restrict to one build variant (name from [[build.variants]])",
    )
    p_index.add_argument(
        "--variants",
        metavar="A,B",
        help="Comma-separated list of build variants to index",
    )
    p_index.add_argument(
        "--image",
        metavar="NAME",
        help="Index only this image of the build (Zephyr sysbuild, ESP-IDF). The build stays complete.",
    )
    p_index.add_argument(
        "--exclude-image",
        metavar="NAME",
        action="append",
        default=[],
        help="Do not index this image of the build (repeatable)",
    )
    p_index.add_argument(
        "--no-prune",
        action="store_true",
        dest="no_prune",
        help="Keep the registry rows that nothing on disk answers for "
             "(they are named, not removed)",
    )
    p_index.set_defaults(func=cmd_index)

    from ._builds import add_build_selector  # noqa: I001
    from ._search import cmd_list, cmd_search, cmd_status  # noqa: I001
    p_search = sub.add_parser("search", help="Search indexed symbols")
    p_search.add_argument("-v", "--verbose", action="store_true")
    p_search.add_argument("query")
    p_search.add_argument("--project", metavar="DIR")
    p_search.add_argument("--limit", type=int, default=20)
    add_build_selector(p_search, "to search")
    p_search.set_defaults(func=cmd_search)

    from ._init import cmd_init  # noqa: I001
    p_init = sub.add_parser(
        "init", help="Set up the project, and the AI tools that 'fw-context ai-tools' selects",
    )
    p_init.add_argument("--dry-run", action="store_true", help="Show what would be done without making changes")
    p_init.add_argument("--force", action="store_true", help="Overwrite even when collisions are detected")
    p_init.add_argument(
        "--no-prune",
        action="store_true",
        dest="no_prune",
        help="Keep the registry rows that nothing on disk answers for "
             "(they are named, not removed)",
    )
    p_init.add_argument(
        "--instructions-only", action="store_true", help="Only inject instructions, skip MCP registration"
    )
    p_init.add_argument(
        "--scope",
        choices=["all", "global", "project"],
        default="project",
        help="Which scope to inject (default: project — only the current project)",
    )
    p_init.add_argument("--project", metavar="DIR", help="Project root (for project-scoped targets)")
    p_init.add_argument(
        "--quick", action="store_true",
        help="Skip AI tool registration (still provisions project ID, config, deps, build, checklist)",
    )
    p_init.add_argument("--skip-doctor", action="store_true", help="Skip dependency audit")
    p_init.add_argument("--skip-build", action="store_true", help="Skip compile_commands.json generation")
    p_init.add_argument("--non-interactive", action="store_true", help="Disable interactive prompts (CI/pipe)")
    p_init.add_argument("--name", metavar="NAME", help="Project name in the global registry")
    p_init.set_defaults(
        func=cmd_init, dry_run=False, force=False, instructions_only=False,
        quick=False, skip_doctor=False, skip_build=False, non_interactive=False,
    )

    # ── init-variants — manage [[build.variants]] for an initialized project ──
    from ._init_variants import cmd_init_variants  # noqa: I001
    p_iv = sub.add_parser("init-variants", help="Manage [[build.variants]] (add/remove/list build variants)")
    p_iv_sub = p_iv.add_subparsers(dest="variants_command")

    p_iv_list = p_iv_sub.add_parser("list", help="List declared [[build.variants]]")
    p_iv_list.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_iv_list.set_defaults(func=cmd_init_variants)

    p_iv_add = p_iv_sub.add_parser("add", help="Add a build variant to config.toml")
    p_iv_add.add_argument("--name", metavar="NAME", help="Variant name (unique key)")
    p_iv_add.add_argument("--board", metavar="BOARD", help="Board/target/chip qualifier")
    p_iv_add.add_argument("--description", metavar="TEXT", help="Human-readable description")
    p_iv_add.add_argument("--env", metavar="K=V", action="append", default=None,
                          help="Build env var (repeatable)")
    p_iv_add.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_iv_add.set_defaults(func=cmd_init_variants)

    p_iv_remove = p_iv_sub.add_parser("remove", help="Remove a build variant from config.toml")
    p_iv_remove.add_argument("name", help="Variant name to remove")
    p_iv_remove.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_iv_remove.set_defaults(func=cmd_init_variants)

    p_iv.set_defaults(func=cmd_init_variants)

    # quickstart — alias for `init --quick` (skip only AI tool registration).
    p_qs = sub.add_parser(
        "quickstart",
        help="Provision project without AI tool registration (alias for 'init --quick')",
    )
    p_qs.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_qs.add_argument("--dry-run", action="store_true", help="Show what would be done without making changes")
    p_qs.add_argument("--skip-doctor", action="store_true", help="Skip dependency audit")
    p_qs.add_argument("--skip-build", action="store_true", help="Skip compile_commands.json generation")
    p_qs.add_argument("--non-interactive", action="store_true", help="Disable interactive prompts (CI/pipe)")
    p_qs.add_argument("--name", metavar="NAME", help="Project name in the global registry")
    p_qs.set_defaults(
        func=cmd_init, quick=True,
        scope="project", force=False,
        instructions_only=False,
        dry_run=False, skip_doctor=False, skip_build=False, non_interactive=False,
    )

    p_list = sub.add_parser("list", help="List all indexed projects")
    p_list.add_argument("-v", "--verbose", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="Show index status for the current project")
    p_status.add_argument("--project", metavar="DIR")
    p_status.set_defaults(func=cmd_status)

    from ._export import cmd_analyze, cmd_export  # noqa: I001
    p_export = sub.add_parser("export", help="Export the symbol index as JSON")
    p_export.add_argument("--project", metavar="DIR")
    p_export.add_argument("-o", "--output", metavar="PATH", help="Output file (default: stdout)")
    p_export.add_argument("--no-refs", action="store_true", help="Omit cross-references")
    add_build_selector(p_export, "to export")
    p_export.set_defaults(func=cmd_export)

    p_analyze = sub.add_parser("analyze", help="Re-run LLM symbol analysis on existing index (idempotent)")
    p_analyze.add_argument(
        "--llm", metavar="PROFILE",
        help="The LLM profile of the analysis of this run (default: the profile of the project; on a terminal "
             "with two profiles or more, a question at the start)",
    )
    p_analyze.add_argument("-v", "--verbose", action="store_true")
    p_analyze.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_analyze.add_argument(
        "--analyze-vendor", action="store_true", dest="analyze_vendor", default=False,
        help="Also analyze vendor/SDK code (mbed-os, Zephyr, etc.)",
    )
    p_analyze.add_argument(
        "--no-analyze-vendor", action="store_true", dest="no_analyze_vendor",
        help="Skip vendor/SDK analysis (overrides config)",
    )
    p_analyze.add_argument(
        "--force-llm",
        action="store_true",
        dest="force_llm",
        default=False,
        help="Make the LLM analysis of each symbol again, and replace the entries of the cache, "
        "as 'fw-context index --force-llm' does, without an index run",
    )
    add_build_selector(p_analyze, "to analyze", each_build=True)
    p_analyze.set_defaults(func=cmd_analyze)

    # Cache management subcommands
    from ._cache import cmd_cache_clear, cmd_cache_push, cmd_cache_remote_init, cmd_cache_stats  # noqa: I001
    p_cache = sub.add_parser("cache", help="Manage LLM analysis cache (local + remote)")
    p_cache_sub = p_cache.add_subparsers(dest="cache_command")

    p_cache_stats = p_cache_sub.add_parser("stats", help="Show cache statistics")
    p_cache_stats.add_argument("--project", metavar="DIR", help="Project root for remote config (default: cwd)")
    p_cache_stats.add_argument("--remote", action="store_true", help="Show only remote server cache (Tier 2)")
    p_cache_stats.set_defaults(func=cmd_cache_stats)

    p_cache_clear = p_cache_sub.add_parser("clear", help="Delete cache entries")
    p_cache_clear.add_argument("--project", metavar="DIR", help="Project root for remote config (default: cwd)")
    p_cache_clear.add_argument(
        "--remote", action="store_true", help="Clear remote server cache for this project (Tier 2)"
    )
    p_cache_clear.add_argument("--all", action="store_true", help="Clear both local and remote")
    p_cache_clear.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_cache_clear.set_defaults(func=cmd_cache_clear)

    p_cache_push = p_cache_sub.add_parser(
        "push", help="Upload local cache entries that the remote server does not have yet"
    )
    p_cache_push.add_argument("--project", metavar="DIR", help="Project root for remote config (default: cwd)")
    p_cache_push.add_argument(
        "--batch", type=_positive_int, metavar="N",
        help="Number of entries in one request, 1 or more; a value above 1000 gives 1000 (default: from config, 100)",
    )
    p_cache_push.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace entries that the server already has with the local ones (token needs can_overwrite)",
    )
    p_cache_push.set_defaults(func=cmd_cache_push)

    p_cache_remote = p_cache_sub.add_parser(
        "remote-init", help="Interactive setup: configure remote cache URL and token"
    )
    p_cache_remote.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_cache_remote.set_defaults(func=cmd_cache_remote_init)

    # ── db management subcommands ──
    from ._db import cmd_db, cmd_db_cleanup, cmd_db_delete, cmd_db_list, cmd_db_stats  # noqa: I001
    p_db = sub.add_parser("db", help="Manage the index database (builds, stats, cleanup)")
    p_db_sub = p_db.add_subparsers(dest="db_command")

    p_db_list = p_db_sub.add_parser("list", help="List all builds for a project")
    p_db_list.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_db_list.add_argument("-v", "--verbose", action="store_true", help="Show full config_hash (64 chars)")
    p_db_list.set_defaults(func=cmd_db_list)

    p_db_stats = p_db_sub.add_parser("stats", help="Show detailed statistics for a build")
    p_db_stats.add_argument("config_hash", help="Build config hash (first 12+ chars)")
    p_db_stats.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_db_stats.set_defaults(func=cmd_db_stats)

    p_db_delete = p_db_sub.add_parser("delete", help="Delete a specific build or all builds (--all)")
    p_db_delete.add_argument("config_hash", nargs="?", default=None, help="Build config hash to delete")
    p_db_delete.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_db_delete.add_argument("--force", action="store_true", help="Also delete a row that the queries of its build read, or a row of an index run")
    p_db_delete.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    p_db_delete.add_argument("--all", action="store_true", help="Delete the entire index (all builds)")
    p_db_delete.set_defaults(func=cmd_db_delete)

    p_db_cleanup = p_db_sub.add_parser("cleanup", help="Remove orphaned per-build artifacts")
    p_db_cleanup.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_db_cleanup.set_defaults(func=cmd_db_cleanup)

    # Without a subcommand, show help
    p_db.set_defaults(func=cmd_db)

    from ._watch import cmd_watch, cmd_watch_restart, cmd_watch_status  # noqa: I001
    p_watch = sub.add_parser("watch", help="Manage the background watcher daemon")
    p_watch_sub = p_watch.add_subparsers(dest="watch_command")
    p_watch_status = p_watch_sub.add_parser("status", help="Show daemon status")
    p_watch_status.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_watch_status.set_defaults(func=cmd_watch_status)
    p_watch_restart = p_watch_sub.add_parser("restart", help="Restart the daemon")
    p_watch_restart.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_watch_restart.set_defaults(func=cmd_watch_restart)
    # Without a subcommand, show help
    p_watch.set_defaults(func=cmd_watch)

    from ._export import cmd_version  # noqa: I001
    p_version = sub.add_parser("version", help="Show version information")
    p_version.set_defaults(func=cmd_version)

    from ._finetune import cmd_finetune  # noqa: I001
    p_finetune = sub.add_parser("finetune", help="Self-supervised fine-tune the embedding model on project code")
    p_finetune.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_finetune.add_argument("--sample-limit", type=int, default=2000, metavar="N",
                            help="Max synthetic queries to mine (default: 2000)")
    p_finetune.add_argument("--epochs", type=int, default=3, metavar="N",
                            help="Training epochs (default: 3)")
    p_finetune.add_argument("--batch-size", type=int, default=16, metavar="N",
                            help="Training batch size (default: 16)")
    p_finetune.set_defaults(func=cmd_finetune)

    from ._doctor import cmd_doctor  # noqa: I001
    p_doctor = sub.add_parser("doctor", help="Audit dependencies and repair broken installs")
    p_doctor.add_argument("--fix", action="store_true", help="Attempt auto-repair of fixable issues")
    p_doctor.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    p_doctor.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_doctor.add_argument(
        "--only", metavar="NAMES",
        help="Run only these checks (comma-separated names, e.g. clang-resource)",
    )
    p_doctor.set_defaults(func=cmd_doctor)

    from ._cleanup import cmd_cleanup  # noqa: I001
    p_cleanup = sub.add_parser(
        "cleanup",
        help="Remove the files, directories and config keys of an older fw-context",
    )
    p_cleanup.add_argument("--dry-run", action="store_true", help="Only list what would go")
    p_cleanup.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_cleanup.set_defaults(func=cmd_cleanup)

    # ── ai-tools — the AI tools that `init` sets up ──
    from ..config.tools import TOOLS as _AI_TOOLS  # noqa: I001
    from ._ai_tools import cmd_ai_tools_disable, cmd_ai_tools_enable, cmd_ai_tools_list  # noqa: I001
    p_tools = sub.add_parser(
        "ai-tools", help="Select the AI tools that 'fw-context init' sets up (fw-context detects none)",
    )
    p_tools_sub = p_tools.add_subparsers(dest="ai_tools_command")
    p_tools_list = p_tools_sub.add_parser("list", help="Show each AI tool, its state, and the config file that sets it")
    p_tools_list.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_tools_list.set_defaults(func=cmd_ai_tools_list)
    for name, func, text in (
        ("enable", cmd_ai_tools_enable, "Enable AI tools: 'fw-context init' then writes their files"),
        ("disable", cmd_ai_tools_disable, "Disable AI tools: 'fw-context init' then writes no file of them"),
    ):
        p_tools_set = p_tools_sub.add_parser(name, help=text)
        p_tools_set.add_argument("tools", nargs="+", metavar="ID", choices=list(_AI_TOOLS),
                                 help=f"The ID of an AI tool: {', '.join(_AI_TOOLS)}")
        p_tools_set.add_argument(
            "--project", metavar="DIR", nargs="?", const="",
            help="Write the state for one project only, to its .fw-context/local.toml "
                 "(default: the project of the cwd). Without --project: the global config",
        )
        p_tools_set.set_defaults(func=func)
    p_tools.set_defaults(func=cmd_ai_tools_list, project=None)

    from ._llm import cmd_llm, cmd_llm_key_delete, cmd_llm_key_set, cmd_llm_key_status  # noqa: I001
    p_llm = sub.add_parser(
        "llm",
        help="Set up the LLM services, and manage the LLM profiles, their API keys and the ChatGPT sign-in",
    )
    p_llm_sub = p_llm.add_subparsers(dest="llm_command")
    p_llm_key = p_llm_sub.add_parser("key", help="Store, remove or show the API key of an LLM profile")
    p_llm_key_sub = p_llm_key.add_subparsers(dest="llm_key_command")
    p_llm_key_set = p_llm_key_sub.add_parser(
        "set", help="Store the API key of a profile (from the terminal without echo, or one line of stdin)",
    )
    p_llm_key_set.add_argument("profile", help="The name of the LLM profile")
    p_llm_key_set.set_defaults(func=cmd_llm_key_set)
    p_llm_key_delete = p_llm_key_sub.add_parser("delete", help="Remove the stored API key of a profile")
    p_llm_key_delete.add_argument("profile", help="The name of the LLM profile")
    p_llm_key_delete.set_defaults(func=cmd_llm_key_delete)
    p_llm_key_status = p_llm_key_sub.add_parser(
        "status", help="Show which place gives the API key of each API profile (never the key)",
    )
    p_llm_key_status.add_argument("profile", nargs="?", help="Only this profile")
    p_llm_key_status.set_defaults(func=cmd_llm_key_status)
    from ._llm import cmd_llm_login, cmd_llm_logout, cmd_llm_models  # noqa: I001
    for name, func, text in (
        ("login", cmd_llm_login, "Sign a profile of provider chatgpt in with ChatGPT, in the browser"),
        ("logout", cmd_llm_logout, "Revoke the ChatGPT sign-in of a profile and remove its tokens"),
        ("models", cmd_llm_models, "List the models of the ChatGPT plan of a profile"),
    ):
        p_llm_plan = p_llm_sub.add_parser(name, help=text)
        p_llm_plan.add_argument("profile", help="The name of the LLM profile (provider chatgpt)")
        p_llm_plan.set_defaults(func=func)
    from ._llm import cmd_llm_default, cmd_llm_list, cmd_llm_remove, cmd_llm_setup, cmd_llm_test  # noqa: I001
    p_llm_setup = p_llm_sub.add_parser("setup", help="Set up LLM services: the same setup as fw-context init")
    p_llm_setup.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_llm_setup.set_defaults(func=cmd_llm_setup)
    p_llm_list = p_llm_sub.add_parser("list", help="List the LLM profiles and where each sends the source code")
    p_llm_list.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_llm_list.set_defaults(func=cmd_llm_list)
    p_llm_test = p_llm_sub.add_parser("test", help="Send a request without code through a profile")
    p_llm_test.add_argument("profile", help="The name of the LLM profile")
    p_llm_test.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_llm_test.set_defaults(func=cmd_llm_test)
    p_llm_default = p_llm_sub.add_parser("default", help="Select the LLM profile of the project, or of each project")
    p_llm_default.add_argument("profile", help="The name of the LLM profile")
    p_llm_default_scope = p_llm_default.add_mutually_exclusive_group()
    p_llm_default_scope.add_argument("--ollama", action="store_true",
                                     help="The Ollama profile of this machine: each project that uses Ollama uses it")
    p_llm_default_scope.add_argument("--global", dest="global_default", action="store_true",
                                     help="The profile of each project that selects none (the global config)")
    p_llm_default.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_llm_default.set_defaults(func=cmd_llm_default)
    from ._recommend import cmd_llm_recommend
    p_llm_recommend = p_llm_sub.add_parser(
        "recommend", help="Measure the installed local models and recommend a chat and an embedding model",
    )
    p_llm_recommend.add_argument("--again", action="store_true",
                                 help="Measure each installed model again (another program used the memory)")
    p_llm_recommend.add_argument("--project", metavar="DIR", help="Project root (default: cwd)")
    p_llm_recommend.set_defaults(func=cmd_llm_recommend)
    p_llm_remove = p_llm_sub.add_parser("remove", help="Remove a profile, its own key and its ChatGPT sign-in")
    p_llm_remove.add_argument("profile", help="The name of the LLM profile")
    p_llm_remove.set_defaults(func=cmd_llm_remove)
    # Without a subcommand, show the usage
    p_llm.set_defaults(func=cmd_llm)
    p_llm_key.set_defaults(func=cmd_llm)

    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        sys.exit(0)

    # ── Execute subcommand — catch-and-classify exceptions ──
    # All subcommands return an exit code (0 = ok, 1 = error).
    # Unhandled exceptions are caught here so the CLI always produces
    # a clean error message instead of a raw traceback.
    # WHY: Users should never see a Python traceback for expected
    # failures (missing project, bad config).  Only fatal exceptions
    # (KeyboardInterrupt, MemoryError) propagate unhandled.
    try:
        sys.exit(args.func(args))
    except KeyboardInterrupt:
        # Ctrl-C at a question or during a run: the shell convention 128 + SIGINT.
        print("fw-context: interrupted", file=sys.stderr)
        sys.exit(130)
    except BaseException as exc:
        from ..utils import is_fatal
        if is_fatal(exc):
            raise
        # ProjectNotInitializedError — lazy import to avoid circular deps
        from ..config.settings import ProjectNotInitializedError

        if isinstance(exc, ProjectNotInitializedError):
            print(f"error: {exc}", file=sys.stderr)
        else:
            print(f"fw-context: error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
