"""The setup issues of fw-context: what is not complete on the machine and in the project.

``setup_issues`` gives one list for an AI agent (``get_project_status``).
Each item names the problem, the command that repairs it when one command
does, and the part of the documentation that gives the procedure.

WHY one list: before, the problems of
the setup were in three tools and in different fields, and no place gave
each one with its repair.  A missing selection of the AI tools was in no
answer at all.

WHY a link and not the procedure: the procedure is in the documentation,
and a copy of it in each answer gets old.  The link names the tag of the
installed version, thus the text agrees with the code.

Only checks that read files are here: an agent calls the status tool at
the start of each session, and no item must wait for a server.  The checks
that ask Ollama, measure a model or read the database stay in
``check_dependencies`` (``_checks.CHECK_ORDER``).  ``llm-profile`` is one
of them: it asks each local Ollama server for its model list.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config._ai_tools import Selection

#: The scopes of an item: the setup of the machine, or of one project.
GLOBAL = "global"
PROJECT = "project"

#: The repository that holds the documentation.
_DOCS_REPOSITORY = "https://github.com/turbyho/fw-context-mcp"

#: The part of the documentation of each item: ``(file of docs/, anchor)``.
#: ``tests/test_setup_issues.py`` checks each anchor against the headings
#: of the file.
DOCS: dict[str, tuple[str, str]] = {
    "config-error": ("configuration.md", "a-config-file-that-fw-context-cannot-use"),
    "config-values": ("configuration.md", "a-config-file-that-fw-context-cannot-use"),
    "ai-tools-not-selected": ("configuration.md", "ai_tools--ai-tools"),
    "ai-tools-client-not-selected": ("configuration.md", "ai_tools--ai-tools"),
    "ai-tools-instructions": ("installation.md", "select-the-ai-tools"),
}

_FIX_CONFIG = "fw-context doctor --fix --only config"


@dataclass(frozen=True)
class SetupIssue:
    """One problem of the setup.

    Attributes:
        id: The kind of the problem, a key of ``DOCS``.
        scope: ``GLOBAL`` for the setup of the machine, ``PROJECT`` for the
            files of one project.
        message: The problem, and what the operator must decide.
        command: The command that repairs the item, or None when the
            operator must edit a file or decide first.  A command with
            ``<id>`` needs one ID or more of *choices*.
        choices: The values of ``<id>``: ``{ID: display name}``.
    """

    id: str
    scope: str
    message: str
    command: str | None = None
    choices: dict[str, str] | None = None

    def as_dict(self) -> dict:
        """Return the item for an MCP answer: the keys without a value are left out."""
        item: dict = {"id": self.id, "scope": self.scope, "message": self.message}
        if self.command:
            item["command"] = self.command
        if self.choices:
            item["choices"] = dict(self.choices)
        item["docs"] = docs_url(self.id)
        return item


def docs_ref() -> str:
    """Return the git ref of the documentation of the installed version: its tag, or ``main``.

    A release has the tag ``v<version>``.  A version that is no release (a
    development install, a local version) has no tag, thus ``main``.
    """
    from .. import __version__

    parts = __version__.split(".")
    is_release = len(parts) == 3 and all(part.isdigit() for part in parts)
    return f"v{__version__}" if is_release else "main"


def docs_url(issue_id: str) -> str:
    """Return the link to the documentation of the item *issue_id*."""
    file_name, anchor = DOCS[issue_id]
    return f"{_DOCS_REPOSITORY}/blob/{docs_ref()}/docs/{file_name}#{anchor}"


def _scope_of(path: Path) -> str:
    """Return ``GLOBAL`` when *path* is the global config file, else ``PROJECT``."""
    from ..config import settings

    try:
        same = path.resolve() == settings._GLOBAL_CONFIG_PATH.resolve()
    except OSError:
        same = False
    return GLOBAL if same else PROJECT


def _config_error(problem: Exception) -> SetupIssue:
    """Return the item for the error *problem* of ``load`` that no command repairs."""
    path = getattr(problem, "path", None)
    return SetupIssue("config-error", _scope_of(Path(path)) if path else PROJECT,
                      f"{problem} No fw-context command repairs the file.")


def config_issues(problem: Exception | None, root: Path | None) -> list[SetupIssue]:
    """Return the items of the config files: one for each file that holds a value that cannot be used.

    *problem* is the ``ConfigError`` of ``load``, or None when the files
    load.  The values come from the two dry runs that ``check_config``
    reads, thus the list names each value of the three files, and not only
    the first one of ``load``.

    A file that is not valid TOML gives one item without a command: no
    command repairs it.  The same item comes when ``load`` failed and the
    dry runs found no value: the error of ``load`` must not get lost.

    A change of commented lines gives no item: a comment has no effect.
    """
    if problem is not None and not getattr(problem, "values", False):
        return [_config_error(problem)]
    from .._llm_profile_migration import migrate_llm_profiles
    from ..housekeeping import remove_unusable_values

    migration = migrate_llm_profiles(root, dry_run=True)
    report = remove_unusable_values(root, dry_run=True)
    removable: dict[Path, list[str]] = {}
    failed: dict[Path, list[str]] = {}
    for path, label in migration.removed_keys + report.removed_keys:
        removable.setdefault(Path(path), []).append(label)
    for path, reason in migration.failures + report.failures:
        failed.setdefault(Path(path), []).append(reason)
    if problem is None:
        lead = "values that fw-context does not use (a lower file or the default applies)"
    else:
        lead = "values that fw-context cannot use"
    issues = []
    for path in sorted(set(removable) | set(failed)):
        labels = removable.get(path, []) + failed.get(path, [])
        can_fix = path in removable
        tail = " The command removes them: run it only with the approval of the operator." if can_fix else ""
        issues.append(SetupIssue(
            "config-values", _scope_of(path), f"{path}: {lead}: {'; '.join(labels)}.{tail}",
            command=_FIX_CONFIG if can_fix else None,
        ))
    if problem is not None and not issues:
        return [_config_error(problem)]
    return issues


def _choices() -> dict[str, str]:
    from ..config.tools import TOOLS

    return {tool_id: tool.name for tool_id, tool in TOOLS.items()}


def _selection_issues(selection: Selection, client_tool: str | None) -> list[SetupIssue]:
    """Return the item of the selection of the AI tools, when the selection is not complete.

    The text names no reader: ``fw-context doctor`` shows it to a person,
    and ``get_project_status`` gives it to an agent.  The instructions of
    the MCP server tell the agent to ask the operator.

    *client_tool* is the tool ID of the MCP client that asks, or None when
    the client is not known.  A tool that a config file disables is a
    decision of the operator, and gives no item.
    """
    from ..config.tools import TOOLS

    if not selection.made:
        if client_tool is not None:
            hint = (f"This client is {TOOLS[client_tool].name}, thus the command names it. Add the ID of each "
                    "other AI tool that is in use on this machine.")
        else:
            hint = "Put the ID of each AI tool that is in use on this machine in place of <id>."
        return [SetupIssue(
            "ai-tools-not-selected", GLOBAL,
            "No AI tool is selected for this machine, thus 'fw-context init' writes no instruction file, no "
            f"skill and no MCP registration. {hint} Then run 'fw-context init' in the project.",
            command=f"fw-context ai-tools enable {client_tool or '<id>'}",
            choices=_choices(),
        )]
    if client_tool is not None and client_tool not in selection.states:
        name = TOOLS[client_tool].name
        return [SetupIssue(
            "ai-tools-client-not-selected", GLOBAL,
            f"This client is {name}, and {name} is not a selected AI tool of this machine: 'fw-context init' "
            f"writes no file for it. If {name} is in use on this machine, run the command, then 'fw-context "
            "init' in the project.",
            command=f"fw-context ai-tools enable {client_tool}",
        )]
    return []


def _instruction_issues(selection: Selection, root: Path) -> list[SetupIssue]:
    """Return one item for each instruction file of *root* that a selected tool reads and that is not current.

    Only the files of the project: ``fw-context init`` writes the files of
    the home directory only with ``--scope global``.  Two tools that read
    one file (``AGENTS.md``) give one item.
    """
    from ..config import tools

    texts = {
        tools.INSTRUCTIONS_MISSING: ("has no fw-context instructions", "fw-context init"),
        tools.INSTRUCTIONS_OUTDATED: ("holds the fw-context instructions of a different version", "fw-context init"),
        tools.INSTRUCTIONS_UNMARKED: (
            "holds fw-context text without the markers, and 'fw-context init' does not change it. Remove "
            "that text, or run 'fw-context init --force' with the approval of the operator", None),
    }
    issues = []
    seen: set[Path] = set()
    for tool_id in selection.enabled:
        tool = tools.TOOLS[tool_id]
        for target in tool.targets:
            if target.scope != "project":
                continue
            path = target.resolve(root)
            if path in seen:
                continue
            seen.add(path)
            found = texts.get(tools.instruction_state(target, root))
            if found is None:
                continue
            text, command = found
            issues.append(SetupIssue(
                "ai-tools-instructions", PROJECT,
                f"{path}: the instruction file of {tool.name} {text}.", command=command,
            ))
    return issues


def ai_tool_issues(root: Path | None, *, client_name: str | None = None,
                   is_project: bool = False) -> list[SetupIssue]:
    """Return the items of the AI tools: the selection, and the instruction files of the project.

    *is_project*: *root* is a project that ``fw-context init`` set up.
    Without it, only the selection of the machine is examined: a directory
    that is no project has no ``local.toml`` and gets no instruction file.

    Raises:
        ConfigError: a config file cannot be read, or it is not valid TOML.
    """
    from ..config._ai_tools import read_selection
    from ..config.tools import tool_of_client

    project_root = root if is_project else None
    selection = read_selection(project_root)
    issues = _selection_issues(selection, tool_of_client(client_name))
    if project_root is not None:
        issues += _instruction_issues(selection, project_root)
    return issues


def setup_issues(
    root: Path | None,
    *,
    problem: Exception | None = None,
    is_project: bool = False,
    client_name: str | None = None,
) -> list[SetupIssue]:
    """Return each setup issue of the machine and of the project *root*.

    *problem* is the ``ConfigError`` of ``load`` for the project, or None.
    When a config file cannot be read, the AI tool items are left out:
    the item of the config file reports the cause.
    """
    from ..config.settings import ConfigError

    issues = config_issues(problem, root)
    try:
        issues += ai_tool_issues(root, client_name=client_name, is_project=is_project)
    except ConfigError as exc:
        if problem is None:
            # The file changed after the load of the caller: report it here.
            issues += config_issues(exc, root)
    return issues
