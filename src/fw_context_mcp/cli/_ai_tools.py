"""``fw-context ai-tools`` — select the AI tools that ``fw-context init`` sets up.

Three commands read and write the config table ``[ai_tools]``
(``config._ai_tools``):

- ``list`` shows the state of each tool, and the config layer that gives it.
- ``enable <id>...`` and ``disable <id>...`` write the state of the tools:
  to the global config, or with ``--project`` to ``.fw-context/local.toml``
  of one project.

WHY commands, and not only the questions of ``fw-context init``: an AI
agent that runs ``init`` has no terminal, and gets no question.  A script
and an agent need one command without a question for each change.

The commands write the config only.  ``fw-context init`` then writes the
files of the selected tools.  WHY two steps: a change of the selection of
the machine applies to each project, and only ``init`` of a project knows
its files.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _project_root(args: argparse.Namespace, *, required: bool) -> Path | None:
    """Return the project root that the command reads or writes, or None for the machine only.

    ``--project`` without a value selects the project of the current
    directory.  Without ``--project``, *required* False gives the project
    of the current directory when ``fw-context init`` ran there, thus
    ``list`` shows the states that apply in that directory.

    A project is a directory whose ``.fw-context/config.toml`` has
    ``[project] id``, the test of ``get_project_status``.  WHY not the
    directory ``.fw-context``: in the home directory that is the global
    directory of fw-context, and the home directory then read as a project.
    WHY the file and not ``config.load``: in the home directory the file is
    the global config, and ``load`` refuses its LLM profiles as keys of a
    project file.  This command must work there: it sets up the machine.

    Raises:
        ValueError: ``--project`` names a directory that ``fw-context
            init`` did not set up.  WHY an error: a write would make a
            ``.fw-context`` directory in a directory that is no project.
        ConfigError: ``config.toml`` of the directory cannot be read, or
            it is not valid TOML.
    """
    from ..config import settings
    from ..utils import resolve_project_root

    given = getattr(args, "project", None)
    if given is None and required:
        return None
    root = resolve_project_root(given or None)
    project = settings.read_config_file(
        root / settings._PROJECT_CONFIG_DIR / settings._PROJECT_CONFIG_NAME,
    ).get("project")
    if isinstance(project, dict) and project.get("id"):
        return root
    if given is None:
        return None
    raise ValueError(f"{root} is not a fw-context project: run 'fw-context init' there first")


def cmd_ai_tools_list(args: argparse.Namespace) -> int:
    """Show each AI tool of the registry, its state, and the config layer that gives the state.

    Exit codes: 0 = listed, 1 = a config file cannot be used, or
    ``--project`` names a directory that is no fw-context project.
    """
    from ..config import _ai_tools
    from ..config.settings import ConfigError
    from ..config.tools import TOOLS

    try:
        root = _project_root(args, required=False)
        selection = _ai_tools.read_selection(root)
    except (ConfigError, ValueError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    layers = {_ai_tools.GLOBAL: "global config", _ai_tools.PROJECT: ".fw-context/local.toml of this project"}
    width = max(len(tool_id) for tool_id in TOOLS)
    for tool_id, tool in TOOLS.items():
        if tool_id in selection.states:
            state = "enabled" if selection.states[tool_id] else "disabled"
            where = layers[selection.sources[tool_id]]
        else:
            state, where = "disabled", "not set"
        print(f"{tool_id:{width}}  {tool.name:11}  {state:8}  ({where})")
    if root is not None:
        print(f"\nProject: {root}")
    if not selection.made:
        print("\nNo AI tool is selected for this machine: 'fw-context init' writes no file of an AI tool.")
        print("Select the tools that you use: fw-context ai-tools enable <id>")
    return 0


def _cmd_set(args: argparse.Namespace, *, state: bool) -> int:
    """Write *state* for each tool of ``args.tools``, and print the selection that applies after it.

    Exit codes: 0 = written, 1 = a config file cannot be used or written,
    or ``--project`` names a directory that is no fw-context project.
    """
    from ..config import _ai_tools
    from ..config.settings import ConfigError
    from ..config.tools import TOOLS

    try:
        root = _project_root(args, required=True)
        path = _ai_tools.write_states(dict.fromkeys(args.tools, state), project_root=root)
        selection = _ai_tools.read_selection(root)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    names = ", ".join(TOOLS[tool_id].name for tool_id in selection.enabled) or "none"
    scope = f"of the project {root}" if root is not None else "of this machine"
    print(f"[ok] {path}: AI tools {scope}: {names}")
    if state:
        print("Run 'fw-context init' in a project to write the files of the selected tools.")
    else:
        print("fw-context init writes no file of a disabled tool. It does not remove the files that are there.")
    return 0


def cmd_ai_tools_enable(args: argparse.Namespace) -> int:
    """Enable the AI tools ``args.tools``: for the machine, or with ``--project`` for one project."""
    return _cmd_set(args, state=True)


def cmd_ai_tools_disable(args: argparse.Namespace) -> int:
    """Disable the AI tools ``args.tools``: for the machine, or with ``--project`` for one project."""
    return _cmd_set(args, state=False)
