"""The selection of the AI tools: the table ``[ai_tools]`` of the config.

The user selects the AI tools that ``fw-context init`` sets up.  fw-context
does not detect them.  WHY (decision of the user, 2026-12-12): an installed
tool is not a tool that the user uses.  The detection found each tool whose
config directory was in the home directory, and ``init`` then wrote the
files of each one into the project.

The table has one key for each tool ID of ``tools.TOOLS``, with a boolean::

    # ~/.fw-context/config.toml         the tools of this machine
    [ai_tools]
    claude-code = true
    cursor = true

    # <project>/.fw-context/local.toml  a change for one project
    [ai_tools]
    cursor = false

WHY a table and not a list: the merge of the config layers replaces a list
as a whole, and merges a table key by key.  A project can thus change one
tool, and each other tool keeps the state of the global config.

WHY not ``config.toml`` of a project: that file is in the repository of the
team.  A tool that it enables would get its files, and its global MCP
registration, on the machine of each person.  ``value_problems`` reports the
table there, and no reader uses it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import tomlkit

from . import settings
from ._toml_editor import _atomic_write
from .tools import TOOLS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

#: The name of the config table.
SECTION = "ai_tools"

#: The layer names of ``Selection.sources``.
GLOBAL = "global"
PROJECT = "project"


@dataclass(frozen=True)
class Selection:
    """The AI tools of one project, or of the machine, after the merge of the layers.

    Attributes:
        states: The state of each tool that a config file sets.  A tool
            that no file sets is not in the dict: it is not enabled.
        sources: The layer that gives the state of each tool of *states*:
            ``GLOBAL`` or ``PROJECT`` (``local.toml``).
        global_set: True when the global config has the table.  False
            tells that the user did not select the tools of this machine.
            An empty table is a selection: the user uses no tool.
    """

    states: dict[str, bool]
    sources: dict[str, str]
    global_set: bool

    @property
    def made(self) -> bool:
        """True when a config file selects the tools: the global table, or a key of the project.

        False tells that the user must still select the tools.  ``init``
        then writes no file of an AI tool.
        """
        return self.global_set or bool(self.states)

    @property
    def enabled(self) -> list[str]:
        """The IDs of the enabled tools, in the order of the registry."""
        return [tool_id for tool_id in TOOLS if self.states.get(tool_id)]


def _valid_states(layer: Mapping[str, object]) -> dict[str, bool]:
    """Return the usable keys of the table of one parsed config file.

    A key that is not a tool ID, and a value that is not a boolean, are not
    used.  ``value_problems`` reports each one, with the same two tests.
    """
    table = layer.get(SECTION)
    if not isinstance(table, dict):
        return {}
    return {key: value for key, value in table.items() if key in TOOLS and isinstance(value, bool)}


def read_selection(project_root: Path | None = None) -> Selection:
    """Read the selection of the machine, changed by ``local.toml`` of *project_root*.

    ``config.toml`` of the project is not read (see the module text).  A
    file that is not there reads as empty, and this function creates no
    file.

    Raises:
        ConfigError: a file cannot be read, or it is not valid TOML.
    """
    global_layer = settings.read_config_file(settings._GLOBAL_CONFIG_PATH)
    states = _valid_states(global_layer)
    sources = dict.fromkeys(states, GLOBAL)
    if project_root is not None:
        local_path = project_root / settings._PROJECT_CONFIG_DIR / settings._PROJECT_LOCAL_CONFIG_NAME
        local_states = _valid_states(settings.read_config_file(local_path))
        states.update(local_states)
        sources.update(dict.fromkeys(local_states, PROJECT))
    return Selection(states=states, sources=sources, global_set=isinstance(global_layer.get(SECTION), dict))


def write_states(
    states: Mapping[str, bool],
    *,
    project_root: Path | None = None,
    remove: Iterable[str] = (),
) -> Path:
    """Write *states* into the table of one config file, and remove the keys *remove*.

    Without *project_root*, the file is the global config.  With it, the
    file is ``.fw-context/local.toml`` of that project.  The function
    creates the file from its template when it is not there.  ``tomlkit``
    keeps each comment and each other key of the file.

    The table is written also when *states* is empty: the table itself
    tells that the user made a selection (``Selection.global_set``).

    Returns the path of the file.

    Raises:
        ValueError: a key of *states* is not a tool ID of ``TOOLS``.
        ConfigError: the file cannot be read, or it is not valid TOML.  The
            file is not changed.
        OSError: the file cannot be written.
    """
    unknown = sorted(set(states) - set(TOOLS))
    if unknown:
        raise ValueError(f"unknown AI tool: {', '.join(unknown)} (known: {', '.join(TOOLS)})")
    if project_root is None:
        path = settings._ensure_global_config()
    else:
        path = settings._ensure_project_local_config(project_root)
    # Before the edit: a file that is not valid TOML gets no more text.
    settings.read_config_file(path)
    document = tomlkit.parse(path.read_text(encoding="utf-8"))
    table = document.get(SECTION)
    if not isinstance(table, dict):
        # A value that is not a table cannot hold a key: the new table replaces it.
        table = tomlkit.table()
        document[SECTION] = table
    for tool_id in remove:
        table.pop(tool_id, None)
    # The order of the registry, thus two runs with the same states write the same file.
    for tool_id in TOOLS:
        if tool_id in states:
            table[tool_id] = bool(states[tool_id])
    _atomic_write(path.resolve(), tomlkit.dumps(document))
    return path


def value_problems(layer: Mapping[str, object], *, in_team_file: bool) -> list[settings.ValueProblem]:
    """Return each value of the table of one config file that fw-context does not use.

    *in_team_file* is True for ``config.toml`` of a project: the table has
    no effect there, and the problem names the two files that can hold it.

    No problem is critical.  WHY: without the value, ``init`` writes the
    files of a tool or does not write them, and a later run corrects that.
    No index and no query changes, thus the config stays usable
    (``Config.config_warnings``).
    """
    table = layer.get(SECTION)
    if not isinstance(table, dict):
        # A value that is not a table: config_value_problems reports it.
        return []
    if in_team_file:
        return [settings.ValueProblem(
            (SECTION,),
            f"[{SECTION}] has no effect in the config.toml of a project: "
            f"set it in the global config, or in .fw-context/local.toml",
            critical=False,
        )]
    problems: list[settings.ValueProblem] = []
    for key, value in table.items():
        if key not in TOOLS:
            problems.append(settings.ValueProblem(
                (SECTION, key),
                f"[{SECTION}] {key} is not an AI tool that fw-context knows (known: {', '.join(TOOLS)})",
                critical=False,
            ))
        elif not isinstance(value, bool):
            problems.append(settings.ValueProblem(
                (SECTION, key),
                f"[{SECTION}] {key} must be true or false, not {settings._toml_type(value)}",
                critical=False,
            ))
    return problems
