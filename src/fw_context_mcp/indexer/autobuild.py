"""State of the automatic build, shared by the CLI and the MCP handlers.

A source file that the build system never saw has no translation unit: it
is absent from compile_commands.json, and only a build puts it there.  A
plain reindex skips it without a word, thus fw-context runs the build
itself where it safely can.

WHY this lives in ``indexer/`` rather than in ``cli/``: two layers need the
same answers.  ``cli/_index.py`` needs them to decide whether to build, and
``mcp/handlers/maintenance.py`` needs them to tell the caller what will
happen.  An import from ``cli/`` into ``mcp/`` would cross the layer
boundary that CLAUDE.md draws; ``indexer/`` sits below both.

Two markers live next to the index database:

* ``build_problem.json`` — why the last index run failed: a text for the
  project (the build is not there, or the run stopped), and a text for
  each build that failed while the run went on with the others.  The
  query tool answers about the builds concerned carry the text as a
  warning, and ``get_project_status`` names it as a reason.  A file and
  not a check per query: the check reads compile_commands.json, and the
  index run already did it.  The next run of a build that ends well
  removes its text (``record_run``).
* ``excluded_sources.json`` — files that a build ran for and still did not
  cover.  The build system does not want them, thus reporting them again
  only tells the caller to run a command that changes nothing.

A failed automatic build is not blocked for a time.  The daemon starts a
run only on a change of a C/C++ file, and only one run at a time, thus a
build that fails again costs one build per edit.  A pause hid the error
from the user and kept a repaired build off for no reason.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

log = logging.getLogger(__name__)

PROBLEM_MARKER = "build_problem.json"
EXCLUDED_MARKER = "excluded_sources.json"


@dataclass(frozen=True)
class FailedBuild:
    """A build that failed in an index run that went on with the other builds."""

    variant: str

    image: str | None
    """None for a variant whose build failed: its images are then not known."""

    text: str
    """The sentence for the caller; it names the command that repairs it."""

    @property
    def label(self) -> str:
        """``variant/image`` for a text for the user."""
        return "/".join(part for part in (self.variant, self.image) if part) or "(no name)"

    def is_build(self, variant: str, image: str) -> bool:
        """True when *variant* and *image* name this build, or an image of this variant."""
        return variant == self.variant and self.image in (None, image)


@dataclass(frozen=True)
class BuildProblem:
    """The content of the problem marker."""

    text: str = ""
    """The sentence about the project; it names the command that repairs it.
    Empty when only single builds failed."""

    build_missing: bool = False
    """True when the run stopped because the build is not there.  A reader
    that finds the build there again knows that ``text`` is out of date;
    the text of a failed run stays true until a run ends well."""

    builds: tuple[FailedBuild, ...] = ()
    """The builds that failed.  WHY apart from the project: one variant that
    does not build made the answers about each other build look old."""

    def text_for(self, variant: str, image: str) -> str:
        """Return the text that the answers about one build must carry, or "" for a build that did not fail."""
        return self.text or next((build.text for build in self.builds if build.is_build(variant, image)), "")

    @property
    def whole_text(self) -> str:
        """Everything that the marker says, for an answer whose build is not known."""
        return self.text or " ".join(build.text for build in self.builds)


class AutobuildState(Enum):
    """What will happen to a source file that compile_commands.json misses."""

    WILL_BUILD = "will_build"
    """fw-context builds it on its own; the caller does nothing."""

    UNSUPPORTED = "unsupported"
    """The backend cannot build in the background; the caller must act."""

    USER_DATABASE = "user_database"
    """The index reads a database of the user (``build.user_database``),
    and no build of fw-context changes it; the user makes it again."""


def record_problem(db_dir: Path, text: str, *, build_missing: bool = False) -> None:
    """Remember why the last index run stopped, for the MCP answers about each build.

    The texts of single builds stay below it: they are true again when the
    problem of the project is repaired.
    """
    _write(db_dir, BuildProblem(text, build_missing, (read_problem(db_dir) or BuildProblem()).builds))


def record_run(
    db_dir: Path, failed: Sequence[FailedBuild], covers: Callable[[FailedBuild], bool] | None, *, indexed: bool,
) -> None:
    """Remember the result of an index run that went through its builds: *failed*, and the others ended well.

    *indexed* is True when the run indexed a build.  The text about the
    project is then out of date: what stopped the earlier run did not stop
    this one.

    *covers* tells if the run was for a build, and None is a run for all
    builds.  A run for some builds (``--variant``, ``--image``) says nothing
    about the others, thus their texts stay.
    """
    before = read_problem(db_dir) or BuildProblem()
    kept = tuple(build for build in before.builds if not covers(build)) if covers is not None else ()
    project = BuildProblem() if indexed else before
    _write(db_dir, BuildProblem(project.text, project.build_missing, (*kept, *failed)))


def clear_missing_build(db_dir: Path) -> None:
    """Drop the text about a build that is there again; the texts of single builds stay."""
    _write(db_dir, BuildProblem(builds=(read_problem(db_dir) or BuildProblem()).builds))


def clear_problem(db_dir: Path) -> None:
    """Remove the marker with all its texts (``reset_index``)."""
    try:
        (db_dir / PROBLEM_MARKER).unlink(missing_ok=True)
    except OSError:
        log.debug("could not remove the build problem marker", exc_info=True)


def _write(db_dir: Path, problem: BuildProblem) -> None:
    """Write the marker, or remove it when it says nothing.

    A marker that cannot be written costs the warning, never the run, thus
    the error goes to the debug log only.
    """
    if not problem.whole_text:
        clear_problem(db_dir)
        return
    try:
        db_dir.mkdir(parents=True, exist_ok=True)
        (db_dir / PROBLEM_MARKER).write_text(json.dumps(asdict(problem), indent=2), encoding="utf-8")
    except OSError:
        log.debug("could not write the build problem marker", exc_info=True)


def read_problem(db_dir: Path) -> BuildProblem | None:
    """Give the content of the marker, or None when there is none."""
    try:
        data = json.loads((db_dir / PROBLEM_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # ValueError covers UnicodeDecodeError and json.JSONDecodeError.  A
        # damaged marker reads as no marker; the next index run writes or
        # removes it again.
        return None
    if not isinstance(data, dict):
        return None
    text = data.get("text")
    builds = data.get("builds")
    problem = BuildProblem(
        text.strip() if isinstance(text, str) else "",
        data.get("build_missing") is True,
        tuple(build for entry in builds if (build := _failed_build(entry))) if isinstance(builds, list) else (),
    )
    return problem if problem.whole_text else None


def _failed_build(entry: object) -> FailedBuild | None:
    """Return the build of one entry of the marker, or None for a damaged entry."""
    match entry:
        case {"variant": str(variant), "image": str() | None as image, "text": str(text)} if text.strip():
            return FailedBuild(variant, image, text.strip())
    return None


def state(builder_cls, build_cfg) -> AutobuildState:
    """Say what will happen to a source file that compile_commands.json misses.

    *builder_cls* is the class from the registry, or None when no build
    system was detected.  The question goes to the backend with the config
    the build would really use — ``protocol.py`` states that the answer may
    depend on it, as the makefile backend answers by ``make_dry_run`` and
    ``out_dir_var``.
    """
    from .builders import background_build_safe

    if builder_cls is None or not background_build_safe(builder_cls(), build_cfg):
        return AutobuildState.UNSUPPORTED
    return AutobuildState.WILL_BUILD


def project_state(project_root: Path, cfg) -> AutobuildState:
    """Say what will happen to a source file of the project that compile_commands.json misses.

    *cfg* is the config of the project.  The status tools word their advice
    with it, and the check at the start of the daemon starts an index run
    only when the run can build.  WHY one function: the two must agree on
    what fw-context builds.  When the detection finds no build system, the
    answer is UNSUPPORTED: without a backend nothing builds on its own, and
    that answer tells the caller to act and not to wait.
    """
    from .build import detect_build_system, user_database
    from .builders import registry

    # The index run builds nothing for a database of the user
    # (`build.user_database`), and the advice must not promise a build.
    if user_database(project_root, cfg) is not None:
        return AutobuildState.USER_DATABASE
    # A `[build] command` is a build that the user wrote, and the index run
    # never starts it on its own (`cli._index._may_build_in_background`).
    if cfg.build.command:
        return AutobuildState.UNSUPPORTED
    try:
        system = cfg.build.system or detect_build_system(project_root)
    except (ValueError, TypeError, RuntimeError) as exc:
        log.debug("Build system detection failed for %s: %s", project_root, exc)
        system = None
    builder_cls = registry.get(system) if system else None
    return state(builder_cls, cfg.build)


def build_advice(project_root: Path, cfg) -> str:
    """Return the action that makes compile_commands.json of the project again.

    The status tools give it for a checkout and for a new source file, and
    the state of a query answer gives it too.  WHY one function: each of
    those places selected the command on its own, they did not agree, and
    some named ``--build`` where it fails.  The cases:

    * A database of the user (``build.user_database``): fw-context does not
      build it, and the CLI refuses ``--build``.
    * A build that fw-context cannot run (``build.can_run_build``): a stub
      such as an IDE project, or a build system that no builder knows.
      ``--build`` fails there.  A ``[[build.variants]]`` table can name the
      build system or the command alone: when fw-context can run the build
      of one variant, ``--build`` builds the variants.
    * Each other project: ``fw-context index --build``.

    The text is an instruction without a subject, thus a caller can write
    "tell the user to <text>".
    """
    from .build import build_variant_config, can_run_build, detect_build_system, user_database

    try:
        system = cfg.build.system or detect_build_system(project_root)
        # The CLI refuses a database of the user next to variants.
        user_db = None if cfg.build.variants else user_database(project_root, cfg)
    except (ValueError, TypeError, RuntimeError) as exc:
        log.debug("Build system detection failed for %s: %s", project_root, exc)
        system, user_db = None, None
    if user_db is not None:
        return (
            "make the database again (the file that [index] compile_commands names, which "
            "fw-context does not build), then run `fw-context index`"
        )
    variants = [build_variant_config(cfg.build, variant) for variant in cfg.build.variants]
    if not (
        can_run_build(cfg.build, system)
        or any(can_run_build(variant, variant.system or system) for variant in variants)
    ):
        return (
            "build the project outside of fw-context (fw-context cannot run its build, for "
            "example the build of an IDE project), then run `fw-context index`"
        )
    return "run `fw-context index --build`"


def load_excluded(db_dir: Path) -> dict[str, str]:
    """Return ``{path: source_hash}`` of files the build system does not want.

    An unreadable or damaged marker reads as empty.  Erring towards one
    extra report is right: the alternative is to hide a file that the index
    really does not cover.
    """
    try:
        data = json.loads((db_dir / EXCLUDED_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def record_excluded(db_dir: Path, paths_with_hashes: dict[str, str]) -> None:
    """Store the files a build ran for and still did not cover.

    The value is the hash of the content, not a timestamp.  An edit changes
    it and the file is reported again — which is right, because the user may
    have just added it to the build.  A timestamp would either expire while
    nothing changed or never expire at all.

    An empty mapping removes the marker: every file it named is now covered.
    """
    if not paths_with_hashes:
        clear_excluded(db_dir)
        return
    try:
        db_dir.mkdir(parents=True, exist_ok=True)
        (db_dir / EXCLUDED_MARKER).write_text(
            json.dumps(paths_with_hashes, indent=2, sort_keys=True), encoding="utf-8"
        )
    except OSError:
        log.debug("could not write the excluded-sources marker", exc_info=True)


def clear_excluded(db_dir: Path) -> None:
    """Drop the excluded-sources marker."""
    try:
        (db_dir / EXCLUDED_MARKER).unlink(missing_ok=True)
    except OSError:
        log.debug("could not remove the excluded-sources marker", exc_info=True)


def build_missing_reason(compile_commands: Path) -> str:
    """Say why the build of *compile_commands* is not there, or give "".

    The build is not there when compile_commands.json does not exist, or
    when a ``directory`` of its entries does not exist.  A build of
    fw-context keeps the database in its output directory, thus a removed
    output directory takes the database with it.  The ``directory`` check
    covers a database that the user names, whose build directory is
    elsewhere.  WHY it matters: the parse asks the compiler of each
    unit in that directory, as the build runs it (``_driver_query``), and the
    build makes its generated headers there.  Without the directory, each
    unit gets no answer of its compiler.

    A file that does not parse gives "": the run that reads it reports the
    real error.  A ``directory`` is read as compile_commands.json gives it,
    as ``compile_commands.parse`` reads it.
    """
    from .compile_commands import load_entries

    if not compile_commands.exists():
        return f"compile_commands.json {compile_commands} does not exist"
    try:
        entries = load_entries(compile_commands)
    except (OSError, ValueError):
        return ""
    if not isinstance(entries, list):
        return ""
    directories = {
        str(entry["directory"]) for entry in entries
        if isinstance(entry, dict) and entry.get("directory")
    }
    missing = sorted(d for d in directories if not Path(d).is_dir())
    if not missing:
        return ""
    more = f" and {len(missing) - 1} more" if len(missing) > 1 else ""
    return f"the build directory {missing[0]}{more} of {compile_commands} does not exist"
