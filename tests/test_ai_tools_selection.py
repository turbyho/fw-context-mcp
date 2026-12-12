"""The user selects the AI tools; fw-context detects none (decision of the user, 2026-12-12).

Before, ``fw-context init`` took each tool whose config directory was in
the home directory as a tool of the user, and wrote the files of each one
into the project.  A person with five installed tools who uses one got the
files of the five.  Three defects came with it:

* ``_install_skills`` wrote the skill for each tool of the registry, also
  for ``init --tool claude-code``.
* ``init --scope global`` made the directories that the detection looked
  for, thus each tool was "detected" from then on.
* The Codex skill went to ``.codex/skills``, which Codex does not read.

Now the config table ``[ai_tools]`` selects the tools: the global config
for the machine, ``local.toml`` for one project.  A tool that is not
selected gets no file and no directory.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from fw_context_mcp.cli import _ai_tools as cli_ai_tools
from fw_context_mcp.cli import _init_interactive, _mcp
from fw_context_mcp.cli._init import cmd_init
from fw_context_mcp.config import _ai_tools, settings
from fw_context_mcp.config.tools import MARKER_START, TOOLS

#: Each directory and file of an AI tool that ``init`` can make in a project.
_PROJECT_TOOL_PATHS = (
    "CLAUDE.md", "AGENTS.md", ".claude", ".opencode", ".kilo", ".codex", ".cursor", ".agents",
)
#: The same for the home directory.
_HOME_TOOL_PATHS = (".claude", ".config", ".kilo", ".codex", ".cursor", ".agents")


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """An empty home directory and an own global config: no test reads the selection of an other test."""
    directory = tmp_path / "home"
    directory.mkdir()
    # expanduser reads HOME on POSIX and USERPROFILE on Windows.
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("USERPROFILE", str(directory))
    monkeypatch.setattr(settings, "_GLOBAL_CONFIG_PATH", tmp_path / "fw-home" / "config.toml")
    return directory


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / ".fw-context").mkdir()
    (root / ".fw-context" / "config.toml").write_text('[project]\nid = "0123456789abcdef"\n', encoding="utf-8")
    return root


@pytest.fixture
def registered(monkeypatch) -> list[str]:
    """The IDs of the tools that init registered the MCP server for; no test runs a tool of the machine."""
    calls: list[str] = []
    monkeypatch.setattr(_mcp, "_register_mcp", lambda tool, mcp_bin, dry_run=False: calls.append(tool.id))
    monkeypatch.setattr(_mcp, "_resolve_mcp_bin", lambda: "fw-context-mcp")
    return calls


def _local(project: Path) -> Path:
    return project / ".fw-context" / "local.toml"


def _init_args(root: Path, **changes: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "dry_run": False, "force": False, "no_prune": False, "instructions_only": False, "scope": "project",
        "project": str(root), "quick": False, "skip_doctor": True, "skip_build": True,
        "non_interactive": True, "name": None,
    }
    values.update(changes)
    return argparse.Namespace(**values)


def _present(base: Path, names: tuple[str, ...]) -> list[str]:
    return [name for name in names if (base / name).exists()]


# ── The config table ────────────────────────────────────────────────────────


def test_without_a_table_no_tool_is_selected(home: Path, project: Path):
    selection = _ai_tools.read_selection(project)

    assert not selection.made
    assert selection.enabled == []
    # A read creates no file.
    assert not settings._GLOBAL_CONFIG_PATH.exists()
    assert not _local(project).exists()


def test_the_project_changes_one_tool_and_keeps_the_others(home: Path, project: Path):
    _ai_tools.write_states({"claude-code": True, "cursor": True})
    _ai_tools.write_states({"cursor": False, "codex": True}, project_root=project)

    selection = _ai_tools.read_selection(project)

    assert selection.enabled == ["claude-code", "codex"]
    assert selection.sources == {"claude-code": "global", "cursor": "project", "codex": "project"}
    # The machine, and each other project, keeps its selection.
    assert _ai_tools.read_selection().enabled == ["claude-code", "cursor"]


def test_an_empty_table_is_a_selection_of_no_tool(home: Path):
    _ai_tools.write_states({})

    selection = _ai_tools.read_selection()

    assert selection.made
    assert selection.enabled == []


def test_a_value_that_cannot_be_used_is_a_warning_and_selects_nothing(home: Path, project: Path):
    settings._GLOBAL_CONFIG_PATH.parent.mkdir(parents=True)
    settings._GLOBAL_CONFIG_PATH.write_text(
        '[ai_tools]\nclaude-code = true\ncopilot = true\ncursor = "yes"\n', encoding="utf-8",
    )

    cfg = settings.load(project)

    assert _ai_tools.read_selection(project).enabled == ["claude-code"]
    warnings = "\n".join(cfg.config_warnings)
    assert "[ai_tools] copilot is not an AI tool that fw-context knows" in warnings
    assert "[ai_tools] cursor must be true or false, not a string" in warnings


def test_the_table_has_no_effect_in_the_config_of_the_team(home: Path, project: Path):
    (project / ".fw-context" / "config.toml").write_text("[ai_tools]\ncursor = true\n", encoding="utf-8")

    cfg = settings.load(project)

    assert not _ai_tools.read_selection(project).made
    assert any("[ai_tools] has no effect in the config.toml of a project" in line for line in cfg.config_warnings)


def test_a_write_keeps_the_comments_and_the_other_keys(home: Path, project: Path):
    _local(project).write_text("# my note\n[llm]\nprofile = \"gpu\"  # the fast one\n", encoding="utf-8")

    _ai_tools.write_states({"cursor": False}, project_root=project)
    _ai_tools.write_states({"codex": True}, project_root=project, remove=["cursor"])

    text = _local(project).read_text(encoding="utf-8")
    assert "# my note" in text
    assert 'profile = "gpu"  # the fast one' in text
    assert settings.read_config_file(_local(project))["ai_tools"] == {"codex": True}


def test_a_write_refuses_an_unknown_tool(home: Path):
    with pytest.raises(ValueError, match="unknown AI tool: copilot"):
        _ai_tools.write_states({"copilot": True})

    assert not settings._GLOBAL_CONFIG_PATH.exists()


def test_a_write_does_not_change_a_file_that_is_not_toml(home: Path, project: Path):
    _local(project).write_text("[llm\n", encoding="utf-8")

    with pytest.raises(settings.ConfigError):
        _ai_tools.write_states({"cursor": False}, project_root=project)

    assert _local(project).read_text(encoding="utf-8") == "[llm\n"


# ── fw-context init ─────────────────────────────────────────────────────────


def test_init_without_a_selection_writes_no_file_of_an_ai_tool(home: Path, project: Path, registered, capsys):
    code = cmd_init(_init_args(project))

    out = capsys.readouterr().out
    assert code == 0
    assert _present(project, _PROJECT_TOOL_PATHS) == []
    assert _present(home, _HOME_TOOL_PATHS) == []
    assert registered == []
    assert "AI tools: no tool is selected" in out
    assert "[ai-tools]" in out
    assert "fw-context ai-tools enable <id>" in out


def test_init_writes_only_the_files_of_the_selected_tool(home: Path, project: Path, registered):
    _ai_tools.write_states({"claude-code": True})

    cmd_init(_init_args(project))

    assert _present(project, _PROJECT_TOOL_PATHS) == ["CLAUDE.md", ".claude"]
    assert (project / ".claude" / "skills" / "fw-review" / "SKILL.md").is_file()
    # The project scope writes no instruction, skill or agent file into the home directory.
    assert _present(home, _HOME_TOOL_PATHS) == []
    assert registered == ["claude-code"]


def test_init_writes_no_file_of_a_tool_that_the_project_disables(home: Path, project: Path, registered):
    _ai_tools.write_states({"claude-code": True, "cursor": True})
    _ai_tools.write_states({"cursor": False}, project_root=project)

    cmd_init(_init_args(project))

    assert _present(project, _PROJECT_TOOL_PATHS) == ["CLAUDE.md", ".claude"]
    assert registered == ["claude-code"]


def test_init_keeps_the_files_of_a_tool_that_is_not_selected(home: Path, project: Path, registered, capsys):
    rules = project / ".cursor" / "rules" / "fw-context.mdc"
    rules.parent.mkdir(parents=True)
    old = f"{MARKER_START}\nthe text of an earlier release\n<!-- /fw-context -->\n"
    rules.write_text(old, encoding="utf-8")
    _ai_tools.write_states({"claude-code": True})

    cmd_init(_init_args(project))

    assert rules.read_text(encoding="utf-8") == old
    out = capsys.readouterr().out
    assert f"{rules}: the fw-context section is not updated, Cursor is not a selected AI tool" in out


def test_two_tools_with_one_instruction_file_give_one_section(home: Path, project: Path, registered):
    _ai_tools.write_states({"opencode": True, "kilocode": True})

    cmd_init(_init_args(project))

    assert (project / "AGENTS.md").read_text(encoding="utf-8").count(MARKER_START) == 1
    assert registered == ["opencode", "kilocode"]


def test_the_codex_skill_goes_to_the_directory_that_codex_reads(home: Path, project: Path, registered):
    _ai_tools.write_states({"codex": True})

    cmd_init(_init_args(project))

    assert (project / ".agents" / "skills" / "fw-review" / "SKILL.md").is_file()
    assert not (project / ".codex" / "skills").exists()


def test_the_global_scope_writes_only_the_files_of_the_selected_tool(home: Path, project: Path, registered):
    _ai_tools.write_states({"claude-code": True})

    cmd_init(_init_args(project, scope="global"))

    assert _present(home, _HOME_TOOL_PATHS) == [".claude"]
    assert (home / ".claude" / "CLAUDE.md").is_file()
    assert _present(project, _PROJECT_TOOL_PATHS) == []


def test_a_dry_run_shows_the_skill_and_writes_nothing(home: Path, project: Path, registered, capsys):
    _ai_tools.write_states({"claude-code": True})

    cmd_init(_init_args(project, dry_run=True))

    assert _present(project, _PROJECT_TOOL_PATHS) == []
    assert f"Would install skill to {project / '.claude' / 'skills' / 'fw-review'}" in capsys.readouterr().out


# ── The question of init ────────────────────────────────────────────────────


def _answers(monkeypatch, *lines: str) -> list[str]:
    """Give *lines* as the answers of the user; a question after the last one fails the test."""
    left = list(lines)
    asked: list[str] = []

    def answer(prompt: str) -> str:
        asked.append(prompt)
        return left.pop(0)

    monkeypatch.setattr(_init_interactive, "_input", answer)
    return asked


def test_the_first_run_asks_and_saves_the_tools_of_the_machine(home: Path, project: Path, monkeypatch):
    _answers(monkeypatch, "1, cursor")

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=False, dry_run=False)

    assert chosen == ["claude-code", "cursor"]
    assert _ai_tools.read_selection().states == {
        "claude-code": True, "opencode": False, "kilocode": False, "codex": False, "cursor": True,
    }
    assert not _local(project).exists()


def test_an_empty_answer_saves_no_selection(home: Path, project: Path, monkeypatch, capsys):
    """The end of the input is also an empty answer: it must not select "no tool"."""
    _answers(monkeypatch, "")

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=False, dry_run=False)

    assert chosen == []
    assert not _ai_tools.read_selection().made
    assert "fw-context ai-tools enable <id>" in capsys.readouterr().out


def test_the_answer_none_saves_a_selection_of_no_tool(home: Path, project: Path, monkeypatch):
    _answers(monkeypatch, "none")

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=False, dry_run=False)

    assert chosen == []
    assert _ai_tools.read_selection().made


def test_an_answer_that_is_no_tool_asks_again(home: Path, project: Path, monkeypatch, capsys):
    asked = _answers(monkeypatch, "copilot, 9", "2")

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=False, dry_run=False)

    assert chosen == ["opencode"]
    assert len(asked) == 2
    assert "Not a row and not an ID: copilot, 9" in capsys.readouterr().out


def test_a_change_for_the_project_writes_only_the_difference(home: Path, project: Path, monkeypatch):
    _ai_tools.write_states({"claude-code": True, "cursor": True})
    _answers(monkeypatch, "y", "claude-code, codex", "2")

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=False, dry_run=False)

    assert chosen == ["claude-code", "codex"]
    assert settings.read_config_file(_local(project))["ai_tools"] == {"codex": True, "cursor": False}
    assert _ai_tools.read_selection().enabled == ["claude-code", "cursor"]


def test_a_change_for_the_machine_goes_to_the_global_config(home: Path, project: Path, monkeypatch):
    _ai_tools.write_states({"claude-code": True, "cursor": True})
    _answers(monkeypatch, "y", "claude-code", "")

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=False, dry_run=False)

    assert chosen == ["claude-code"]
    assert _ai_tools.read_selection().enabled == ["claude-code"]
    assert not _local(project).exists()


def test_a_selection_gets_no_question_without_a_terminal(home: Path, project: Path, monkeypatch):
    _ai_tools.write_states({"cursor": True})
    asked = _answers(monkeypatch)

    chosen = _init_interactive.resolve_ai_tools(project, non_interactive=True, dry_run=False)

    assert chosen == ["cursor"]
    assert asked == []


# ── fw-context ai-tools ─────────────────────────────────────────────────────


def test_enable_and_disable_write_the_global_config(home: Path, capsys):
    assert cli_ai_tools.cmd_ai_tools_enable(argparse.Namespace(tools=["claude-code", "cursor"], project=None)) == 0
    assert cli_ai_tools.cmd_ai_tools_disable(argparse.Namespace(tools=["cursor"], project=None)) == 0

    assert _ai_tools.read_selection().states == {"claude-code": True, "cursor": False}
    assert "AI tools of this machine: Claude Code" in capsys.readouterr().out


def test_disable_for_a_project_writes_its_local_config(home: Path, project: Path):
    _ai_tools.write_states({"claude-code": True, "cursor": True})

    code = cli_ai_tools.cmd_ai_tools_disable(argparse.Namespace(tools=["cursor"], project=str(project)))

    assert code == 0
    assert _ai_tools.read_selection(project).enabled == ["claude-code"]
    assert _ai_tools.read_selection().enabled == ["claude-code", "cursor"]


def test_a_write_for_a_directory_that_is_no_project_fails_and_makes_no_directory(home: Path, tmp_path: Path, capsys):
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)

    code = cli_ai_tools.cmd_ai_tools_disable(argparse.Namespace(tools=["cursor"], project=str(other)))

    assert code == 1
    assert not (other / ".fw-context").exists()
    assert "is not a fw-context project" in capsys.readouterr().err


def test_list_shows_each_tool_with_the_file_that_sets_it(home: Path, project: Path, capsys):
    _ai_tools.write_states({"claude-code": True, "cursor": True})
    _ai_tools.write_states({"cursor": False}, project_root=project)

    code = cli_ai_tools.cmd_ai_tools_list(argparse.Namespace(project=str(project)))

    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    assert [line.split()[0] for line in lines[: len(TOOLS)]] == list(TOOLS)
    assert "enabled   (global config)" in lines[0]
    assert "disabled  (not set)" in lines[1]
    assert "disabled  (.fw-context/local.toml of this project)" in lines[4]


def test_a_directory_with_only_the_global_directory_is_no_project(home: Path, tmp_path: Path, capsys):
    """The home directory holds ``.fw-context``, the global directory: it has no project ID."""
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    (other / ".fw-context").mkdir()
    (other / ".fw-context" / "config.toml").write_text("[index]\n", encoding="utf-8")

    code = cli_ai_tools.cmd_ai_tools_disable(argparse.Namespace(tools=["cursor"], project=str(other)))

    assert code == 1
    assert not (other / ".fw-context" / "local.toml").exists()
    assert "is not a fw-context project" in capsys.readouterr().err
