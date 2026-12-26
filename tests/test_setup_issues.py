"""The MCP server gives an AI agent each setup issue, with its repair.

Before, the problems of the setup were in three tools and in different
fields, and a missing selection of the AI tools was in no answer.  An
agent has no terminal, thus ``fw-context init`` asks it no question: the
agent must get the command, the valid values and the link to the
documentation from ``get_project_status``.

Each item reads files only: the status tool runs at the start of each
session.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import fw_context_mcp
from fw_context_mcp._llm_profile_migration import migrate_llm_profiles
from fw_context_mcp.cli._init import cmd_init
from fw_context_mcp.config import _ai_tools, settings
from fw_context_mcp.config import tools as tool_registry
from fw_context_mcp.config.tools import MARKER_END, MARKER_START, TOOLS
from fw_context_mcp.deps import _checks, _setup_issues, run_full_check
from fw_context_mcp.deps._checks import check_config
from fw_context_mcp.mcp.handlers import maintenance
from fw_context_mcp.mcp.shared import client
from tests.test_ai_tools_selection import _init_args, home, project, registered  # noqa: F401 — fixtures

_DOCS = Path(__file__).resolve().parent.parent / "docs"


def _ids(issues) -> list[str]:
    return [issue.id for issue in issues]


def _status_issues(root: Path) -> list[dict]:
    return maintenance.get_project_status(project_root=str(root)).get("setup_issues", [])


@pytest.fixture
def no_client(monkeypatch):
    """No MCP client, as in a handler that is called outside an MCP request."""
    monkeypatch.setattr(client, "_reader", None)


# ── The selection of the AI tools ───────────────────────────────────────────


def test_without_a_selection_the_item_gives_the_command_and_each_id(home: Path, project: Path):
    issues = _setup_issues.ai_tool_issues(project, is_project=True)

    assert _ids(issues) == ["ai-tools-not-selected"]
    issue = issues[0]
    assert issue.scope == "global"
    assert issue.command == "fw-context ai-tools enable <id>"
    assert issue.choices == {tool_id: tool.name for tool_id, tool in TOOLS.items()}
    assert "in place of <id>" in issue.message


def test_without_a_selection_the_command_names_the_tool_of_the_client(home: Path, project: Path):
    issues = _setup_issues.ai_tool_issues(project, is_project=True, client_name="claude-code")

    assert issues[0].command == "fw-context ai-tools enable claude-code"
    # The operator can use more tools: the IDs stay in the item.
    assert issues[0].choices is not None and "cursor" in issues[0].choices


def test_an_unknown_client_names_no_tool(home: Path, project: Path):
    issues = _setup_issues.ai_tool_issues(project, is_project=True, client_name="some-new-client")

    assert issues[0].command == "fw-context ai-tools enable <id>"


def test_an_empty_selection_is_a_selection(home: Path, project: Path):
    """The operator uses no AI tool: the empty table is the answer, and no item asks again."""
    _ai_tools.write_states({})

    assert _setup_issues.ai_tool_issues(project, is_project=True) == []


def test_a_client_that_is_not_selected_gets_an_item(home: Path, project: Path, registered):  # noqa: F811
    _ai_tools.write_states({"claude-code": True})
    cmd_init_ok(project)

    issues = _setup_issues.ai_tool_issues(project, is_project=True, client_name="opencode")

    assert _ids(issues) == ["ai-tools-client-not-selected"]
    assert issues[0].command == "fw-context ai-tools enable opencode"
    assert issues[0].scope == "global"


def test_a_disabled_client_gets_no_item(home: Path, project: Path, registered):  # noqa: F811
    """A tool that a config file disables is a decision of the operator."""
    _ai_tools.write_states({"claude-code": True, "opencode": False})
    cmd_init_ok(project)

    assert _setup_issues.ai_tool_issues(project, is_project=True, client_name="opencode") == []


def test_a_client_that_local_toml_disables_gets_no_item(home: Path, project: Path, registered):  # noqa: F811
    _ai_tools.write_states({"claude-code": True})
    cmd_init_ok(project)
    _ai_tools.write_states({"opencode": False}, project_root=project)

    assert _setup_issues.ai_tool_issues(project, is_project=True, client_name="opencode") == []


@pytest.mark.parametrize(("name", "tool_id"), [
    ("claude-code", "claude-code"), ("opencode", "opencode"), ("codex-mcp-client", "codex"),
    ("Claude Code", None), ("", None), (None, None),
])
def test_the_client_name_matches_exactly(name, tool_id):
    assert tool_registry.tool_of_client(name) == tool_id


# ── The instruction files of the project ────────────────────────────────────


def cmd_init_ok(root: Path) -> None:
    assert cmd_init(_init_args(root)) == 0


@pytest.fixture
def initialized(home: Path, project: Path, registered) -> Path:  # noqa: F811 — pytest fixtures
    """A project with Claude Code selected, after ``fw-context init``."""
    _ai_tools.write_states({"claude-code": True})
    cmd_init_ok(project)
    return project


def test_after_init_no_item_is_left(initialized: Path):
    assert _setup_issues.ai_tool_issues(initialized, is_project=True) == []


def test_a_selected_tool_without_its_file_gets_an_item(initialized: Path):
    (initialized / "CLAUDE.md").unlink()

    issues = _setup_issues.ai_tool_issues(initialized, is_project=True)

    assert _ids(issues) == ["ai-tools-instructions"]
    assert issues[0].scope == "project"
    assert issues[0].command == "fw-context init"
    assert str(initialized / "CLAUDE.md") in issues[0].message


def test_the_instructions_of_an_older_version_get_an_item(initialized: Path):
    path = initialized / "CLAUDE.md"
    path.write_text(f"# Mine\n\n{MARKER_START}\nold text\n{MARKER_END}\n", encoding="utf-8")

    issues = _setup_issues.ai_tool_issues(initialized, is_project=True)

    assert _ids(issues) == ["ai-tools-instructions"]
    assert "different version" in issues[0].message
    # The command repairs it.
    cmd_init_ok(initialized)
    assert _setup_issues.ai_tool_issues(initialized, is_project=True) == []
    assert path.read_text(encoding="utf-8").startswith("# Mine\n")


def test_text_without_markers_gets_an_item_without_a_command(initialized: Path):
    """``init`` skips such a file, thus the command ``fw-context init`` would not repair it."""
    (initialized / "CLAUDE.md").write_text(
        "fw-context: use lookup_symbol, search_code and smart_search.\n", encoding="utf-8")

    issues = _setup_issues.ai_tool_issues(initialized, is_project=True)

    assert _ids(issues) == ["ai-tools-instructions"]
    assert issues[0].command is None
    assert "--force" in issues[0].message


def test_two_tools_that_read_one_file_give_one_item(home: Path, project: Path, registered):  # noqa: F811
    _ai_tools.write_states({"opencode": True, "kilocode": True})
    cmd_init_ok(project)
    (project / "AGENTS.md").unlink()

    issues = _setup_issues.ai_tool_issues(project, is_project=True)

    assert [issue.message.count("AGENTS.md") for issue in issues] == [1]


def test_a_tool_that_is_not_selected_gets_no_file_item(initialized: Path):
    """No ``AGENTS.md`` and no Cursor rule: the tools are not selected, thus nothing is missing."""
    assert not (initialized / "AGENTS.md").exists()
    assert _setup_issues.ai_tool_issues(initialized, is_project=True) == []


def test_a_directory_that_is_no_project_gets_no_file_item(home: Path, tmp_path: Path):
    _ai_tools.write_states({"claude-code": True})
    plain = tmp_path / "plain"
    plain.mkdir()

    assert _setup_issues.ai_tool_issues(plain, is_project=False) == []


# ── The config files ────────────────────────────────────────────────────────


def test_a_table_in_the_team_config_is_a_project_item_with_the_fix(initialized: Path):
    config = initialized / ".fw-context" / "config.toml"
    config.write_text(config.read_text(encoding="utf-8") + "\n[ai_tools]\ncursor = true\n", encoding="utf-8")

    issues = _setup_issues.config_issues(None, initialized)

    assert _ids(issues) == ["config-values"]
    assert issues[0].scope == "project"
    assert issues[0].command == "fw-context doctor --fix --only config"
    assert str(config) in issues[0].message


def test_a_value_of_the_global_config_is_a_global_item(initialized: Path):
    path = settings._GLOBAL_CONFIG_PATH
    text = path.read_text(encoding="utf-8")
    assert text.count("\n[ai_tools]\n") == 1
    path.write_text(text.replace("\n[ai_tools]\n", "\n[ai_tools]\nnot-a-tool = true\n"), encoding="utf-8")

    issues = _setup_issues.config_issues(None, initialized)

    assert [(issue.id, issue.scope) for issue in issues] == [("config-values", "global")]
    assert "not-a-tool" in issues[0].message


def _add_to_llm(project: Path, lines: str) -> None:
    """Put *lines* at the start of the section ``[llm]`` of ``local.toml``."""
    local = project / ".fw-context" / "local.toml"
    text = local.read_text(encoding="utf-8")
    assert text.count("\n[llm]\n") == 1
    local.write_text(text.replace("\n[llm]\n", f"\n[llm]\n{lines}"), encoding="utf-8")


#: Commented lines of the ``[llm]`` template of an old release.
_OLD_COMMENTS = '# ollama_url = "http://localhost:11434"\n# num_ctx = 16384\n'


def test_old_commented_lines_are_no_item(initialized: Path):
    """A comment has no effect: before, the item said that fw-context does not use these "values"."""
    _add_to_llm(initialized, _OLD_COMMENTS)
    migration = migrate_llm_profiles(initialized, dry_run=True)
    assert migration.comment_changes and not migration.removed_keys, "the project must hold old comments only"

    assert _setup_issues.config_issues(None, initialized) == []
    assert check_config(None, initialized).status == "ok"


def test_an_item_of_a_value_does_not_name_the_comments(initialized: Path):
    _add_to_llm(initialized, _OLD_COMMENTS + 'enabled = "x"\n')

    (issue,) = _setup_issues.config_issues(None, initialized)

    assert "enabled" in issue.message
    assert "comment" not in issue.message


def test_an_error_of_load_that_the_dry_runs_do_not_find_keeps_its_text(initialized: Path):
    problem = settings.ConfigError(settings._GLOBAL_CONFIG_PATH, "a problem of load", values=True)

    (issue,) = _setup_issues.config_issues(problem, initialized)
    row = check_config(problem, initialized)

    assert (issue.id, issue.scope, issue.command) == ("config-error", "global", None)
    assert "a problem of load" in issue.message
    assert (row.status, row.fix_cmd) == ("error", None)
    assert "a problem of load" in row.message


def test_a_file_that_is_not_toml_is_an_item_without_a_command(initialized: Path):
    local = initialized / ".fw-context" / "local.toml"
    local.write_text("[llm\n", encoding="utf-8")
    with pytest.raises(settings.ConfigError) as raised:
        settings.load(initialized)

    issues = _setup_issues.setup_issues(initialized, problem=raised.value, is_project=False)

    assert _ids(issues) == ["config-error"]
    assert issues[0].scope == "project"
    assert issues[0].command is None
    assert str(local) in issues[0].message


# ── get_project_status ──────────────────────────────────────────────────────


def test_the_status_of_a_project_gives_the_list(home: Path, project: Path, no_client):
    issues = _status_issues(project)

    assert [issue["id"] for issue in issues] == ["ai-tools-not-selected"]
    assert set(issues[0]) == {"id", "scope", "message", "command", "choices", "docs"}


def test_the_status_names_the_tool_of_the_client(home: Path, project: Path, monkeypatch):
    monkeypatch.setattr(client, "_reader", lambda: "codex-mcp-client")

    assert _status_issues(project)[0]["command"] == "fw-context ai-tools enable codex"


def test_the_status_of_a_directory_without_init_gives_the_list(home: Path, tmp_path: Path, no_client):
    plain = tmp_path / "plain"
    (plain / ".git").mkdir(parents=True)

    result = maintenance.get_project_status(project_root=str(plain))

    assert result["status"] == "not_initialized"
    assert [issue["id"] for issue in result["setup_issues"]] == ["ai-tools-not-selected"]


def test_the_status_of_a_config_error_gives_the_list(initialized: Path, no_client):
    (initialized / ".fw-context" / "local.toml").write_text("[llm\n", encoding="utf-8")

    result = maintenance.get_project_status(project_root=str(initialized))

    assert result["status"] == "config_error"
    assert [issue["id"] for issue in result["setup_issues"]] == ["config-error"]


def test_a_complete_setup_gives_no_list(initialized: Path, no_client):
    result = maintenance.get_project_status(project_root=str(initialized))

    assert "setup_issues" not in result


# ── fw-context doctor ───────────────────────────────────────────────────────


def test_the_doctor_check_reports_a_missing_selection(home: Path, project: Path):
    row = _checks.check_ai_tools(project)

    assert (row.name, row.status, row.critical) == ("ai-tools", "degraded", False)
    assert "fw-context ai-tools enable <id> (IDs: claude-code, opencode, kilocode, codex, cursor)" in row.message
    assert row.fix_cmd is None


def test_the_doctor_check_is_ok_after_init(initialized: Path):
    assert _checks.check_ai_tools(initialized).status == "ok"


def test_the_full_check_holds_the_row(initialized: Path):
    rows = run_full_check(initialized, subset={"ai-tools"})

    assert [(row.name, row.status) for row in rows] == [("ai-tools", "ok")]


# ── The links to the documentation ──────────────────────────────────────────


def _anchors(markdown: str) -> set[str]:
    """Return the anchor of each heading of *markdown*, by the rule of GitHub.

    Lower case; each character that is not a letter, a digit, a space, a
    hyphen or an underscore goes; each space becomes a hyphen.
    """
    anchors = set()
    for line in markdown.splitlines():
        match = re.match(r"#{1,6} +(.*)", line)
        if match:
            kept = re.sub(r"[^\w\- ]", "", match.group(1).strip().lower())
            anchors.add(kept.replace(" ", "-"))
    return anchors


@pytest.mark.parametrize("issue_id", sorted(_setup_issues.DOCS))
def test_each_link_names_a_heading_of_the_documentation(issue_id: str):
    file_name, anchor = _setup_issues.DOCS[issue_id]

    assert anchor in _anchors((_DOCS / file_name).read_text(encoding="utf-8"))


def test_each_item_kind_has_a_link():
    source = Path(_setup_issues.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'SetupIssue\(\s*"([a-z-]+)"', source))

    assert used == set(_setup_issues.DOCS)


def test_an_mcp_session_gives_the_name_of_its_client(home: Path, project: Path):
    """The whole path: the ``initialize`` request of a client, the server, the handler, the item.

    WHY a real session: ``get_project_status`` is a tool without the tool
    wrapper of the server.  A name that the wrapper recorded did not reach
    it, and each test that set the name directly passed.
    """
    import asyncio
    import json

    from mcp import types
    from mcp.shared.memory import create_connected_server_and_client_session

    from fw_context_mcp.mcp import server

    async def ask() -> dict:
        info = types.Implementation(name="codex-mcp-client", version="1")
        async with create_connected_server_and_client_session(server.mcp, client_info=info) as session:
            answer = await session.call_tool("get_project_status", {"project_root": str(project)})
        return json.loads(answer.content[0].text)

    issues = asyncio.run(ask())["setup_issues"]

    assert issues[0]["command"] == "fw-context ai-tools enable codex"


def test_a_call_outside_a_request_has_no_client():
    """The reader of the server gives None, and raises no error, when no MCP request is active."""
    from fw_context_mcp.mcp import server

    assert server._client_name_of_request() is None


def test_the_link_names_the_tag_of_a_release(monkeypatch):
    monkeypatch.setattr(fw_context_mcp, "__version__", "1.2.3")
    assert _setup_issues.docs_url("config-error").startswith(
        "https://github.com/turbyho/fw-context-mcp/blob/v1.2.3/docs/configuration.md#")


def test_the_link_of_a_development_version_names_main(monkeypatch):
    monkeypatch.setattr(fw_context_mcp, "__version__", "0.0.0-dev")
    assert "/blob/main/docs/" in _setup_issues.docs_url("config-error")
