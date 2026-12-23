"""A config value of the wrong type gives a ConfigError that names the file and the key.

Before, ``load`` handled such a value in three ways:

- a crash with no file name (``db_dir = 5``, ``variants = 3``,
  ``ollama_url = 5``), which stopped each tool;
- a value of the wrong type in the config (``[project] id = 5``), which
  failed later;
- a warning in the log and the default (``timeout = "x"``, a section that
  is not a table, a variant without a name).

``fw-context doctor`` lists each such value, and ``doctor --fix`` removes
it (``housekeeping.remove_unusable_values``).
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

import pytest

import fw_context_mcp.config.settings as settings
from fw_context_mcp.config import ConfigError, load

PID = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home" / "config.toml"
    path.parent.mkdir()
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr(settings, "_GLOBAL_CONFIG_PATH", path)
    return path


def _project(tmp_path: Path, committed: str = "", local: str | None = None) -> Path:
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / ".fw-context").mkdir()
    (root / ".fw-context" / "config.toml").write_text(committed, encoding="utf-8")
    if local is not None:
        (root / ".fw-context" / "local.toml").write_text(local, encoding="utf-8")
    return root


WRONG = [
    ("[project]\nid = 5", "[project] id must be a string, not an integer"),
    ("[index]\ndb_dir = 5", "[index] db_dir must be a string, not an integer"),
    ("[index]\ncompile_commands = []", "[index] compile_commands must be a string, not an array"),
    pytest.param(
        '[index]\ndb_dir = "~no-such-user-of-fw-context/x"', "[index] db_dir must be a path whose home directory (~) is known",
        marks=pytest.mark.skipif(
            sys.platform == "win32",
            reason="Python on Windows guesses the home of ~name from the profile directory of the current user, and "
                   "does not refuse an unknown name",
        ),
    ),
    ('[[build.variants]]\nname = "a"\ndefines = "X"', "[[build.variants]] 'a' defines must be an array of strings, not a string"),
    ("[index]\nvendor_paths = [1]", "[index] vendor_paths must be an array of strings, or a string, not an array with an item"),
    ('[build]\nsystem = { x = "y" }', "[build] system must be a string, not a table"),
    ("[build]\nvariants = 3", "[build] variants must be an array of tables ([[build.variants]]), not an integer"),
    ('[build]\nenv = { X = 1 }', "[build] env must be a table of strings, not a table with a value of a different type"),
    ('[build]\nmake_vars = { X = [1] }', "[build] make_vars must be a table of strings and numbers"),
    ("[llm]\nembed_model = 5", "[llm] embed_model must be a string, not an integer"),
    # An old backend key of [llm]: the migration moves it, doctor --fix does not remove it.
    ('[llm]\nollama_url = "http://localhost:11434"', "[llm] ollama_url is a key of an LLM profile now: move it to "),
    # A profile names the server that gets the source code: a committed file cannot hold one.
    ('[llm.profiles.p]\nprovider = "ollama"\nmodel = "m"', "[llm.profiles] is in the global config only"),
    ('llm = "x"', "'llm' must be a table ([llm]), not a string"),
    ('[[build.variants]]\ndescription = "x"', "[[build.variants]] entry 1 must have a name"),
    ("[build]\nvariants = [3]", "[[build.variants]] entry 1 must be a table, not an integer"),
    ('[[build.variants]]\nname = "a"\nenv = 5', "[[build.variants]] 'a' env must be a table of strings, not an integer"),
    ('[[build.variants]]\nname = "a"\nimages = [3]', "[[build.variants]] 'a' image 1 must be a table, not an integer"),
    ('[[build.variants]]\nname = "a"\nimages = [{ dir = 5 }]', "[[build.variants]] 'a' image 1 dir must be a string"),
    ('[[build.variants]]\nname = "a"\ntimeout = "x"', "[[build.variants]] 'a' timeout must be a number, not a string"),
    # An override goes to the build as it is: "9" is not a number there.
    ('[[build.variants]]\nname = "a"\ntimeout = "9"', "[[build.variants]] 'a' timeout must be a number, not a string"),
    ('[[build.variants]]\nname = "a"\nindex_refs = "yes"', "[[build.variants]] 'a' index_refs must be true or false, not a string"),
]


#: Keys of ``_TUNING_KEYS``: a warning, and the tools keep working.
TUNING = [
    ("[project]\nname = false", "[project] name must be a string, not a boolean"),
    ('[index]\nmax_symbol_body_lines = "x"', "[index] max_symbol_body_lines must be an integer, not a string that holds no integer"),
    ('[index]\nmax_symbol_body_lines = "1.5"', "[index] max_symbol_body_lines must be an integer, not a string that holds no integer"),
    ("[index]\nmax_symbol_body_lines = 1.5", "[index] max_symbol_body_lines must be an integer, not a number"),
    ("[index]\nindex_refs = 1", "[index] index_refs must be true or false, not an integer"),
    ('[llm]\nenabled = "maybe"', "[llm] enabled must be true or false, not a string"),
    ('[llm]\nanalyze_vendor = 3', "[llm] analyze_vendor must be true or false, not an integer"),
    ('[cache_server]\nbatch_size = "x"', "[cache_server] batch_size must be an integer"),
    ('[updates]\ncheck = 3', "[updates] check must be true or false, not an integer"),
    ('[llm]\nreranker_model = 5', "[llm] reranker_model must be a string, not an integer"),
    ('[build]\ntimeout = "x"', "[build] timeout must be a number, not a string that holds no number"),
    # A wrong rule of the SDK model loses only its own edges.
    ('[call_graph]\ndispatch_bridges = { "a" = "b" }',
     "[call_graph] dispatch_bridges is removed: write each rule as [[call_graph.sdk]]"),
    ("[call_graph]\nsdk = 3", "[[call_graph.sdk]] must be an array of tables"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"',
     "[[call_graph.sdk]] number 1: give one of 'param', 'field' and 'slot'"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nparam = -1',
     "[[call_graph.sdk]] number 1: 'param' must be an integer of 0 or more"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfrom = { field = "a::b" }',
     "[[call_graph.sdk]] number 1: a rule holds 'sdk', 'entry' and either 'from' and 'to'"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfrom = { field = "a::b" }\nto = { function = "f" }',
     "[[call_graph.sdk]] number 1 'to' must hold 'function' and 'param', or 'field' only"),
    ('[[call_graph.sdk]]\nentry = "e"\nfunction = "f"\nparam = 0',
     "[[call_graph.sdk]] number 1: 'sdk' must be a text that is not empty"),
    ('[[call_graph.sdk]]\nsdk = " "\nentry = "e"\nfunction = "f"\nparam = 0',
     "[[call_graph.sdk]] number 1: 'sdk' must be a text that is not empty"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nparam = true',
     "[[call_graph.sdk]] number 1: 'param' must be an integer of 0 or more"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nparam = 0\nalways = 1',
     "[[call_graph.sdk]] number 1: 'always' must be true or false"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nparam = 0\nslot = { function = "g", param = 1 }',
     "[[call_graph.sdk]] number 1: give one of 'param', 'field' and 'slot'"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nslot = 1',
     "[[call_graph.sdk]] number 1 'slot' must be a table {function = \"f\", param = 0}: a field is the key 'field'"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nslot = { field = "a::b" }',
     "[[call_graph.sdk]] number 1 'slot' must be a table {function = \"f\", param = 0}: a field is the key 'field'"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\nparam = 0\nqueue = 1',
     "[[call_graph.sdk]] number 1: a rule holds 'sdk', 'entry' and either 'from' and 'to'"),
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfrom = { field = "a::b", param = 1 }\nto = { field = "c::d" }',
     "[[call_graph.sdk]] number 1 'from' must hold 'function' and 'param', or 'field' only"),
    # A flow rule takes 'always' as a call rule does.
    ('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfrom = { field = "a::b" }\nto = { field = "c::d" }\nalways = "yes"',
     "[[call_graph.sdk]] number 1: 'always' must be true or false"),
]

#: The first lines of an Ollama profile of the global config.  A wrong
#: value of a profile is in the global config, because only that file
#: can hold a profile.
PROFILE = '[llm.profiles.p]\nprovider = "ollama"\nmodel = "m"\n'

#: A profile value that stops ``load``: it selects the backend.
WRONG_PROFILE = [
    ("url = 5", "[llm.profiles.p] url must be a string, not an integer"),
    ('url = "http://[::1"', "[llm.profiles.p] url is not a valid URL"),
    ('api_key_env = "X"', "[llm.profiles.p] api_key_env is not a key of a profile of provider ollama"),
]

#: A profile value of ``_PROFILE_TUNING_KEYS``, and the ``LLMConfig``
#: field that gets the default: a warning, and the tools keep working.
PROFILE_TUNING = [
    ('timeout = "x"', "[llm.profiles.p] timeout must be a number, not a string that holds no number", "timeout"),
    ("stream = 3", "[llm.profiles.p] stream must be true or false, not an integer", "stream"),
    ('num_ctx = "x"', "[llm.profiles.p] num_ctx must be an integer, not a string that holds no integer", "num_ctx"),
    ("keep_alive = 5", "[llm.profiles.p] keep_alive must be a string, not an integer", "keep_alive"),
    ("auto_pull = 3", "[llm.profiles.p] auto_pull must be true or false, not an integer", "auto_pull"),
    ('max_concurrent = "x"', "[llm.profiles.p] max_concurrent must be an integer, not a string that holds no integer",
     "ollama_max_concurrent"),
]


@pytest.mark.parametrize(("text", "message"), WRONG)
def test_a_value_of_the_wrong_type_names_the_file_and_the_key(tmp_path, home, text, message):
    root = _project(tmp_path, text + "\n")

    with pytest.raises(ConfigError) as caught:
        load(root)

    assert caught.value.path == root / ".fw-context" / "config.toml"
    assert caught.value.problem.startswith(message), caught.value.problem


@pytest.mark.parametrize(("text", "message"), WRONG_PROFILE)
def test_a_profile_value_of_the_wrong_type_names_the_global_file_and_the_key(tmp_path, home, text, message):
    """The profiles are in the global config only, thus the error names that file.

    ``urlparse`` raised ``ValueError`` for ``"http://[::1"``, with no file
    name, and that stopped the MCP server at its start.
    """
    home.write_text(PROFILE + text + "\n", encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        load(_project(tmp_path))

    assert caught.value.path == home
    assert caught.value.problem.startswith(message), caught.value.problem


@pytest.mark.parametrize("layer", ["global", "local"])
def test_the_error_names_the_file_of_the_value(tmp_path, home, layer):
    text = "[index]\ndb_dir = 5\n"
    root = _project(tmp_path, local=text if layer == "local" else "")
    if layer == "global":
        home.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        load(root)

    assert caught.value.path == (home if layer == "global" else root / ".fw-context" / "local.toml")


@pytest.mark.parametrize("text", [
    "",
    '[index]\nmax_symbol_body_lines = "200"',
    '[llm]\nenabled = "yes"',
    '[index]\nvendor_paths = "vendor"',
    '[build]\nmake_vars = { JOBS = 4, V = "1" }',
    '[cache_server]\nurl = "http://localhost:9"\nbatch_size = "10"\nforce = "no"',
    '[[build.variants]]\nname = "a"\nboard = "b"\ntimeout = 9\nimages = [{ name = "app", dir = "app" }]',
])
def test_a_value_that_load_can_use_loads(tmp_path, home, text):
    """The string forms of an older config still work: they are not a wrong type."""
    load(_project(tmp_path, text + "\n"))


def test_the_string_forms_are_converted(tmp_path, home):
    """A profile takes the string forms too: ``load`` copies its values with the converters of ``[llm]``."""
    home.write_text(PROFILE + 'timeout = "12.5"\nnum_ctx = "8192"\nstream = "yes"\n', encoding="utf-8")
    cfg = load(_project(tmp_path, '[index]\nmax_symbol_body_lines = "200"\n[llm]\nenabled = "off"\n'
                                  '[cache_server]\nurl = "http://localhost:9"\nbatch_size = "10"\nforce = "yes"\n'))

    assert cfg.index.max_symbol_body_lines == 200
    assert (cfg.llm.timeout, cfg.llm.num_ctx, cfg.llm.stream, cfg.llm.enabled) == (12.5, 8192, True, False)
    assert cfg.cache_server is not None
    assert (cfg.cache_server.batch_size, cfg.cache_server.force) == (10, True)


def test_the_message_holds_no_value(tmp_path, home):
    """A key such as chat_api_key or token holds a secret, and the message goes to logs and to the LLM.

    Three paths: a critical value, an old ``[llm] chat_api_key`` (the
    error tells where the key goes, and must not repeat the key), and a
    value of the warning level (``[cache_server] token``).
    """
    root = _project(tmp_path, local='[cache_server]\nurl = 123456789\n')

    with pytest.raises(ConfigError) as caught:
        load(root)

    assert "123456789" not in str(caught.value)
    root = _project(tmp_path / "moved", local='[llm]\nchat_api_key = "sk-555666777"\n')
    with pytest.raises(ConfigError, match=r"\[llm\] chat_api_key is a key of an LLM profile now") as caught:
        load(root)
    assert "555666777" not in str(caught.value)
    root = _project(tmp_path / "second", local="[cache_server]\ntoken = 987654321\n")
    warnings = load(root).config_warnings
    assert warnings and not any("987654321" in line for line in warnings), warnings


def test_the_message_counts_the_other_values_and_names_the_fix(tmp_path, home):
    root = _project(tmp_path, "[index]\ndb_dir = 5\ncompile_commands = 5\n")

    with pytest.raises(ConfigError) as caught:
        load(root)

    assert caught.value.problem.endswith("(and 1 more)"), caught.value.problem
    assert "'fw-context doctor --fix --only config'" in str(caught.value), "a full --fix also pulls models"


def test_a_wrong_project_id_is_not_removable(tmp_path, home):
    """Without an ID the project reads as not initialized, and init writes a new ID."""
    root = _project(tmp_path, "[project]\nid = 5\n")

    with pytest.raises(ConfigError) as caught:
        load(root)

    assert not caught.value.removable
    assert "doctor --fix" not in str(caught.value)


class TestRemoval:
    """``housekeeping.remove_unusable_values``: what ``doctor --fix`` removes, and what stays."""

    def test_each_value_goes_and_the_rest_of_the_file_stays(self, tmp_path, home):
        from fw_context_mcp.housekeeping import remove_unusable_values

        text = (
            '# the comment of the team\n[project]\nid = "' + PID + '"\n\n'
            '[llm]\nembed_model = "m"  # stays\nanalyze_vendor = "x"\n\n'
            '[[build.variants]]\nname = "a"\nenv = { X = 1 }\n\n'
            '[[build.variants]]\ndescription = "no name"\n\n'
            '[[build.variants]]\nname = "c"\ntimeout = "9"\n'
        )
        root = _project(tmp_path, text)
        config = root / ".fw-context" / "config.toml"

        report = remove_unusable_values(root)

        after = config.read_text(encoding="utf-8")
        assert "# the comment of the team" in after and 'embed_model = "m"  # stays' in after
        data = tomllib.loads(after)
        assert [variant["name"] for variant in data["build"]["variants"]] == ["a", "c"]
        assert "analyze_vendor" not in data["llm"]
        assert [label for _, label in report.removed_keys] == [
            "[llm] analyze_vendor must be true or false, not a string",
            "[[build.variants]] 'a' env must be a table of strings, not a table with a value of a different type",
            "[[build.variants]] entry 2 must have a name (a string that is not empty)",
            "[[build.variants]] 'c' timeout must be a number, not a string",
        ]
        assert not report.failures
        load(root)
        assert not (config.parent / "config.toml.bak").exists(), "config.toml has git"

    def test_a_rule_of_the_sdk_model_in_local_toml_must_move(self, tmp_path, home):
        """The indexer reads the rules only from config.toml: the fix does not delete a rule that the user wrote."""
        from fw_context_mcp.housekeeping import remove_unusable_values

        text = '[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "start"\nparam = 0\n'
        root = _project(tmp_path, local=text)

        cfg = load(root)
        report = remove_unusable_values(root)

        message = "[[call_graph.sdk]] is read only from .fw-context/config.toml of the project: move the rules there"
        assert cfg.config_warnings == [f"{root / '.fw-context' / 'local.toml'}: {message}"]
        assert (root / ".fw-context" / "local.toml").read_text(encoding="utf-8") == text
        assert [reason.split(".")[0] for _, reason in report.failures] == [message.split(".")[0]]

    def test_a_rule_of_the_sdk_model_in_config_toml_gives_no_warning(self, tmp_path, home):
        root = _project(tmp_path, '[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "start"\nparam = 0\n')

        assert load(root).config_warnings == []

    def test_a_rule_in_the_config_of_a_project_in_the_home_directory_gives_no_warning(self, tmp_path, home):
        """In the home directory, config.toml of the project is the global config: the indexer reads its rules."""
        from fw_context_mcp.housekeeping import remove_unusable_values

        home.write_text('[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "start"\nparam = 0\n', encoding="utf-8")
        root = tmp_path / "dotfiles"
        (root / ".git").mkdir(parents=True)
        (root / ".fw-context").symlink_to(home.parent, target_is_directory=True)

        assert load(root).config_warnings == []
        assert not remove_unusable_values(root, dry_run=True).failures

    def test_two_wrong_rules_give_two_warnings(self, tmp_path, home):
        """The load removes the two tables from its copy, the last one first."""
        bad = '[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\n\n'
        good = '[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "start"\nparam = 0\n\n'
        root = _project(tmp_path, bad + good + bad)

        cfg = load(root)

        assert [warning.split(": ", 1)[1].split(":")[0] for warning in cfg.config_warnings] == [
            "[[call_graph.sdk]] number 1", "[[call_graph.sdk]] number 3",
        ]

    def test_a_wrong_rule_of_the_sdk_model_goes_and_the_other_rules_stay(self, tmp_path, home):
        from fw_context_mcp.housekeeping import remove_unusable_values

        good = '[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "start"\nparam = 0\n\n'
        text = good + '[[call_graph.sdk]]\nsdk = "x"\nentry = "e"\nfunction = "f"\n\n' + good
        root = _project(tmp_path, text)

        report = remove_unusable_values(root)

        rules = tomllib.loads((root / ".fw-context" / "config.toml").read_text(encoding="utf-8"))["call_graph"]["sdk"]
        assert [rule.get("param") for rule in rules] == [0, 0]
        assert [label for _, label in report.removed_keys] == [
            "[[call_graph.sdk]] number 2: give one of 'param', 'field' and 'slot'",
        ]

    def test_local_toml_gets_a_copy_of_its_old_text(self, tmp_path, home):
        from fw_context_mcp.housekeeping import remove_unusable_values

        text = '[llm]\nanalyze_vendor = "x"\n'
        root = _project(tmp_path, local=text)

        remove_unusable_values(root)

        assert (root / ".fw-context" / "local.toml.bak").read_text(encoding="utf-8") == text

    def test_the_project_id_stays_and_is_a_failure(self, tmp_path, home):
        from fw_context_mcp.housekeeping import remove_unusable_values

        root = _project(tmp_path, "[project]\nid = 5\nname = 7\n")

        report = remove_unusable_values(root)

        assert tomllib.loads((root / ".fw-context" / "config.toml").read_text(encoding="utf-8")) == {"project": {"id": 5}}
        assert [reason.split(".")[0] for _, reason in report.failures] == ["[project] id must be a string, not an integer"]

    def test_a_dry_run_changes_nothing(self, tmp_path, home):
        from fw_context_mcp.housekeeping import remove_unusable_values

        text = '[llm]\nanalyze_vendor = "x"\n'
        root = _project(tmp_path, text)

        report = remove_unusable_values(root, dry_run=True)

        assert (root / ".fw-context" / "config.toml").read_text(encoding="utf-8") == text
        assert len(report.removed_keys) == 1


class TestDoctor:
    def test_the_check_lists_each_value_and_names_the_fix(self, tmp_path, home):
        from fw_context_mcp.deps import run_full_check

        root = _project(tmp_path, '[llm]\nanalyze_vendor = "x"\n', local="[index]\ndb_dir = 5\n")

        [config] = [r for r in run_full_check(project_root=root) if r.name == "config"]

        assert (config.status, config.fix_cmd, config.critical) == ("error", "fw-context doctor --fix --only config", True)
        assert config.message.startswith("config values that fw-context cannot use: "), config.message
        assert "config.toml: [llm] analyze_vendor" in config.message and "local.toml: [index] db_dir" in config.message

    def test_a_file_that_is_not_toml_has_no_fix(self, tmp_path, home):
        from fw_context_mcp.deps import run_full_check

        root = _project(tmp_path, "[llm\n")

        [config] = [r for r in run_full_check(project_root=root) if r.name == "config"]

        assert config.status == "error" and config.fix_cmd is None

    def test_doctor_fix_removes_the_values_and_runs_the_skipped_checks(self, tmp_path, home, capsys):
        from fw_context_mcp.cli._doctor import cmd_doctor

        root = _project(tmp_path, f'[project]\nid = "{PID}"\n[llm]\nanalyze_vendor = "x"\n')

        cmd_doctor(argparse.Namespace(only="config,db-integrity,disk-space", project=str(root), fix=True, json=False))

        out = capsys.readouterr().out
        load(root)
        assert "analyze_vendor" not in (root / ".fw-context" / "config.toml").read_text(encoding="utf-8")
        assert "check config" not in out, "the checks that skipped the config ran after the fix: " + out


def test_the_update_check_keeps_its_default_for_a_value_of_the_wrong_type(home):
    """`check = "maybe"` read as true before, and as false after the change of the switch converter."""
    home.write_text('[updates]\ncheck = "maybe"\n', encoding="utf-8")

    assert settings.load_update_settings().check is settings.UpdatesConfig().check


class TestFixScope:
    """The fix of `config` removes values only when the operator asks for it."""

    def test_init_removes_no_value(self, tmp_path, home):
        from fw_context_mcp.cli._init_deps import _run_deps_auto_fix

        text = "[index]\ndb_dir = 5\n"
        root = _project(tmp_path, text)

        _, after = _run_deps_auto_fix(root)

        assert (root / ".fw-context" / "config.toml").read_text(encoding="utf-8") == text
        assert [r.status for r in after if r.name == "config"] == ["error"]

    def test_only_without_config_removes_no_value(self, tmp_path, home):
        """The row `config` of `--only db-integrity` names the error, and must not fix it."""
        from fw_context_mcp.cli._doctor import cmd_doctor

        text = "[index]\ndb_dir = 5\n"
        root = _project(tmp_path, text)

        code = cmd_doctor(argparse.Namespace(only="db-integrity", project=str(root), fix=True, json=False))

        assert (root / ".fw-context" / "config.toml").read_text(encoding="utf-8") == text
        assert code == 2

    def test_an_error_without_a_fix_command_gets_no_fix(self, tmp_path, home, monkeypatch):
        from fw_context_mcp.deps import DepCheckResult, _fixes, run_fixes

        calls = []
        monkeypatch.setitem(_fixes.FIXABLE, "config", lambda result, root: calls.append(result) or (True, ""))
        row = DepCheckResult(name="config", status="error", message="not valid TOML", critical=True)

        assert run_fixes([row], project_root=tmp_path) == [row]
        assert not calls


class TestRemovalLimits:
    def test_one_run_of_the_fixes_keeps_the_first_copy(self, tmp_path, home):
        """The fix of `obsolete-files` wrote its copy after the fix of `config`: the removed value was lost."""
        from fw_context_mcp.deps import run_fixes, run_full_check

        text = '[llm]\nanalyze_vendor = "x"\nallow_external_llm = true\n'
        root = _project(tmp_path, local=text)

        run_fixes(run_full_check(project_root=root, subset={"config", "obsolete-files"}), project_root=root)

        local = root / ".fw-context" / "local.toml"
        assert "analyze_vendor" not in local.read_text(encoding="utf-8")
        assert "allow_external_llm" not in local.read_text(encoding="utf-8")
        assert (local.parent / "local.toml.bak").read_text(encoding="utf-8") == text

    def test_the_global_config_gets_a_copy(self, tmp_path, home):
        """A value of a profile is nested (``[llm.profiles.p] timeout``): only that key goes, the profile stays."""
        from fw_context_mcp.housekeeping import remove_unusable_values

        text = PROFILE + 'timeout = "x"\n'
        home.write_text(text, encoding="utf-8")

        remove_unusable_values(None)

        assert home.with_name("config.toml.bak").read_text(encoding="utf-8") == text
        assert tomllib.loads(home.read_text(encoding="utf-8")) == {
            "llm": {"profiles": {"p": {"provider": "ollama", "model": "m"}}},
        }

    def test_a_table_that_tomlkit_cannot_remove_is_a_failure(self, tmp_path, home):
        """With a table between the tables of the array, tomlkit removed nothing, and the fix said "removed"."""
        from fw_context_mcp.housekeeping import remove_unusable_values

        text = '[[build.variants]]\nname = "a"\n\n[index]\nindex_refs = true\n\n[[build.variants]]\ndescription = "x"\n'
        root = _project(tmp_path, text)

        report = remove_unusable_values(root)

        assert (root / ".fw-context" / "config.toml").read_text(encoding="utf-8") == text
        assert not report.removed_keys
        assert [reason for _, reason in report.failures] == [
            "[[build.variants]] entry 2 must have a name (a string that is not empty). "
            "Correct it by hand: fw-context cannot remove all of these values from this file, thus it does not change the file",
        ]

    def test_a_file_without_write_permission_names_each_value(self, tmp_path, home):
        import os
        import stat

        from fw_context_mcp.deps import run_full_check

        root = _project(tmp_path, '[llm]\nanalyze_vendor = "x"\n')
        config = root / ".fw-context" / "config.toml"
        config.chmod(stat.S_IRUSR)
        if os.access(config, os.W_OK):
            pytest.skip("root writes a file without write permission")

        # Only the row "config": the checks of Ollama would ask the Ollama of the operator.
        [row] = [r for r in run_full_check(project_root=root, subset={"config"}) if r.name == "config"]

        assert "[llm] analyze_vendor must be true or false" in row.message and "no write permission" in row.message, row.message
        assert row.fix_cmd is None, "the fix cannot remove a value there"


def test_the_check_lists_each_value_also_with_a_wrong_project_id(tmp_path, home):
    """The row gave only the first problem of `load` ("and 1 more") when one value was the project ID."""
    from fw_context_mcp.deps import run_full_check

    root = _project(tmp_path, '[project]\nid = 5\n', local='[llm]\nanalyze_vendor = "x"\n')

    [config] = [r for r in run_full_check(project_root=root) if r.name == "config"]

    assert "local.toml: [llm] analyze_vendor must be true or false" in config.message, config.message
    assert "config.toml: [project] id must be a string" in config.message, config.message
    assert config.fix_cmd == "fw-context doctor --fix --only config", "the fix can remove the analyze_vendor value"


def test_a_part_of_the_fix_gives_no_command_that_does_nothing(tmp_path, home):
    """The row after a failed fix kept the command of the row before, and the next run removed nothing."""
    import os
    import stat

    from fw_context_mcp.deps import run_fixes, run_full_check

    home.write_text(PROFILE + 'timeout = "x"\n', encoding="utf-8")
    root = _project(tmp_path, local='[llm]\nreranker_model = 5\n')
    local = root / ".fw-context" / "local.toml"
    local.chmod(stat.S_IRUSR)
    if os.access(local, os.W_OK):
        pytest.skip("root writes a file without write permission")

    [row] = [r for r in run_fixes(run_full_check(project_root=root, subset={"config"}), project_root=root)]

    assert row.message.startswith("fix failed: "), row.message
    assert "timeout" not in home.read_text(encoding="utf-8"), "the global config is fixed"
    assert row.fix_cmd is None, row


class TestWarningLevel:
    """A value of a key of `_TUNING_KEYS`: a warning, and the tools keep working (decision of 2026-10-18)."""

    @pytest.mark.parametrize(("text", "message"), TUNING)
    def test_the_value_gives_a_warning_and_the_default(self, tmp_path, home, text, message):
        root = _project(tmp_path, text + "\n")

        cfg = load(root)

        [warning] = cfg.config_warnings
        assert warning.startswith(f"{root / '.fw-context' / 'config.toml'}: {message}"), warning
        section, key = message[1:].split("] ")[0], message.split("] ")[1].split(" ")[0]
        defaults = {"project": settings.ProjectMeta(), "index": settings.IndexConfig(),
                    "llm": settings.LLMConfig(), "build": settings.BuildConfig()}
        if section in defaults:
            assert getattr(getattr(cfg, section), key) == getattr(defaults[section], key)

    @pytest.mark.parametrize(("text", "message", "field"), PROFILE_TUNING)
    def test_a_profile_value_gives_a_warning_and_the_default(self, tmp_path, home, text, message, field):
        """A key of ``_PROFILE_TUNING_KEYS``: the profile still selects the same backend, thus no ConfigError."""
        home.write_text(PROFILE + text + "\n", encoding="utf-8")

        cfg = load(_project(tmp_path))

        assert cfg.config_warnings == [f"{home}: {message}"]
        assert (cfg.llm.profile, cfg.llm.model) == ("p", "m"), "the profile is still the backend"
        assert getattr(cfg.llm, field) == getattr(settings.LLMConfig(), field)

    def test_the_value_of_a_lower_file_applies(self, tmp_path, home):
        root = _project(tmp_path, "[llm]\nanalyze_vendor = true\n", local='[llm]\nanalyze_vendor = "x"\n')

        cfg = load(root)

        assert cfg.llm.analyze_vendor is True, "the value of config.toml, not the default (False)"
        assert [line.split(": ", 1)[0] for line in cfg.config_warnings] == [str(root / ".fw-context" / "local.toml")]

    def test_the_default_applies_without_a_lower_value(self, tmp_path, home):
        home.write_text(PROFILE + 'timeout = "x"\nstream = 3\n', encoding="utf-8")

        cfg = load(_project(tmp_path))

        assert (cfg.llm.timeout, cfg.llm.stream) == (settings.LLMConfig().timeout, settings.LLMConfig().stream)
        assert len(cfg.config_warnings) == 2

    def test_a_critical_value_still_stops(self, tmp_path, home):
        root = _project(tmp_path, '[llm]\nanalyze_vendor = "x"\nembed_model = 5\n')

        with pytest.raises(ConfigError, match=r"\[llm\] embed_model must be a string"):
            load(root)

    def test_the_status_gives_the_warnings(self, tmp_path, home):
        from fw_context_mcp.mcp.handlers.maintenance import get_build_info, get_project_status

        home.write_text(PROFILE + 'timeout = "x"\n', encoding="utf-8")
        root = _project(tmp_path, f'[project]\nid = "{PID}"\n[llm]\nanalyze_vendor = "x"\n')

        for state in (get_project_status(project_root=str(root)), get_build_info(project_root=str(root))):
            assert state["status"] == "no_index", state
            assert state["config_warnings"] == [
                f"{home}: [llm.profiles.p] timeout must be a number, not a string that holds no number",
                f"{root / '.fw-context' / 'config.toml'}: [llm] analyze_vendor must be true or false, not a string",
            ]

    def test_the_status_of_an_index_gives_the_warnings(self, tmp_path, home, toolchain):
        from fw_context_mcp.mcp.handlers.maintenance import get_project_status
        from tests.test_reindex_each_build import two_builds

        root, _ = two_builds.__wrapped__(tmp_path, toolchain)
        local = root / ".fw-context" / "local.toml"
        local.write_text(local.read_text(encoding="utf-8") + '[llm]\nanalyze_vendor = "x"\n', encoding="utf-8")

        state = get_project_status(project_root=str(root))

        assert "builds" in state and len(state["config_warnings"]) == 1, state

    def test_doctor_gives_a_row_that_is_not_critical(self, tmp_path, home):
        from fw_context_mcp.deps import exit_code, run_full_check

        root = _project(tmp_path, '[llm]\nanalyze_vendor = "x"\n')

        results = {r.name: r for r in run_full_check(project_root=root, subset={"config", "disk-space"})}

        config = results["config"]
        assert (config.status, config.critical, config.fix_cmd) == ("degraded", False, "fw-context doctor --fix --only config")
        assert config.message.startswith("config values that fw-context does not use (a lower file or the default applies): ")
        assert results["disk-space"].status != "skipped", "the config loads"
        assert exit_code([config]) == 1

    def test_doctor_fix_removes_the_warning(self, tmp_path, home):
        from fw_context_mcp.deps import run_fixes, run_full_check

        home.write_text(PROFILE + 'timeout = "x"\n', encoding="utf-8")
        root = _project(tmp_path, '[llm]\nanalyze_vendor = "x"\nembed_model = "m"\n')

        [config] = run_fixes(run_full_check(project_root=root, subset={"config"}), project_root=root)

        assert config.status == "ok", config
        cfg = load(root)
        assert cfg.config_warnings == []
        assert (cfg.llm.profile, cfg.llm.model, cfg.llm.embed_model) == ("p", "m", "m"), "the rest of each file stays"

    def test_each_command_logs_the_warning_one_time(self, tmp_path, home, caplog):
        """A debug line only: `fw-context index` ran for hours with the default of a switch, and said nothing."""
        import logging

        root = _project(tmp_path, '[llm]\nanalyze_symbols = "flase"\n')

        with caplog.at_level(logging.WARNING, logger="fw_context_mcp.config.settings"):
            load(root)
            (root / ".fw-context" / "config.toml").touch()  # a new mtime: no cached Config
            load(root)

        lines = [record.getMessage() for record in caplog.records if "analyze_symbols" in record.getMessage()]
        assert len(lines) == 1, lines
        assert "'fw-context doctor --fix --only config'" in lines[0]


def _all_keys() -> list[tuple[str, str, str]]:
    return [(section, key, conv) for section, fields in settings._CHECKED_SECTIONS for key, _, conv in fields]


#: A TOML value of the wrong type for each converter.
_WRONG_FOR = {
    "str": "5", "path": "5", "bool": "5", "list": "5", "dict": "5", "str_table": "5", "int": "[1]", "float": "[1]",
    "routing": "5",
}


@pytest.mark.parametrize(("section", "key", "conv"), [k for k in _all_keys() if k[:2] not in settings._TUNING_KEYS])
def test_each_key_outside_the_tuning_list_stops(tmp_path, home, section, key, conv):
    """A key that changes the data or where it goes must not move to the warning level without a decision."""
    root = _project(tmp_path, f"[{section}]\n{key} = {_WRONG_FOR[conv]}\n")

    with pytest.raises(ConfigError, match=rf"\[{section}\] {key} must be"):
        load(root)


@pytest.mark.parametrize(("section", "key", "conv"), [k for k in _all_keys() if k[:2] in settings._TUNING_KEYS])
def test_each_key_of_the_tuning_list_warns(tmp_path, home, section, key, conv):
    root = _project(tmp_path, f"[{section}]\n{key} = {_WRONG_FOR[conv]}\n")

    assert [line.split(": ", 1)[1].split(" must")[0] for line in load(root).config_warnings] == [f"[{section}] {key}"]


#: The values of a valid profile of each provider, as TOML.
_PROFILE_BASE = {
    "ollama": {"provider": '"ollama"', "model": '"m"'},
    "openai_compatible": {"provider": '"openai_compatible"', "model": '"m"', "url": '"http://localhost:9"'},
    "openrouter": {"provider": '"openrouter"', "model": '"m"'},
    "deepseek": {"provider": '"deepseek"', "model": '"m"'},
    "chatgpt": {"provider": '"chatgpt"', "model": '"m"'},
}


def _all_profile_keys() -> list[tuple[str, str, str]]:
    return [
        (provider, key, conv)
        for provider in settings._PROVIDERS
        for key, conv in {**settings._PROFILE_FIELDS, **settings._PROFILE_PROVIDER_FIELDS[provider]}.items()
    ]


def _profile_with(provider: str, key: str, value: str) -> str:
    """Return a global config with one profile ``p`` of *provider*, where *key* has the TOML *value*."""
    values = {**_PROFILE_BASE[provider], key: value}
    return "[llm.profiles.p]\n" + "".join(f"{name} = {text}\n" for name, text in values.items())


@pytest.mark.parametrize(
    ("provider", "key", "conv"), [k for k in _all_profile_keys() if k[1] not in settings._PROFILE_TUNING_KEYS],
)
def test_each_profile_key_outside_the_tuning_list_stops(tmp_path, home, provider, key, conv):
    """A profile key that selects the backend (provider, model, url, api_key_env) must not move to the warning level.

    A required key of the wrong type gives "needs <key>" first, and
    ``provider`` gives the list of the providers: each names the key.
    """
    home.write_text(_profile_with(provider, key, _WRONG_FOR[conv]), encoding="utf-8")

    with pytest.raises(ConfigError, match=rf"\[llm\.profiles\.p\] (needs )?{key}\b") as caught:
        load(_project(tmp_path))
    assert caught.value.path == home


@pytest.mark.parametrize(
    ("provider", "key", "conv"), [k for k in _all_profile_keys() if k[1] in settings._PROFILE_TUNING_KEYS],
)
def test_each_profile_key_of_the_tuning_list_warns(tmp_path, home, provider, key, conv):
    home.write_text(_profile_with(provider, key, _WRONG_FOR[conv]), encoding="utf-8")

    cfg = load(_project(tmp_path))

    assert [line.split(": ", 1)[1].split(" must")[0] for line in cfg.config_warnings] == [f"[llm.profiles.p] {key}"]
    assert cfg.llm.provider == provider


@pytest.mark.parametrize("layer", ["global", "committed", "local"])
@pytest.mark.parametrize("key", settings._MOVED_LLM_KEYS)
def test_each_old_backend_key_stops_and_names_its_new_place(tmp_path, home, key, layer):
    """An old ``[llm]`` backend key is a ConfigError in each file, and ``doctor --fix`` does not remove it.

    WHY not removable: the value is a setting of the user (the server, the
    model, the key of an API).  The migration moves it into a profile.
    """
    text = f'[llm]\n{key} = "x"\n'
    if layer == "global":
        home.write_text(text, encoding="utf-8")
    root = _project(tmp_path, text if layer == "committed" else "", local=text if layer == "local" else None)

    with pytest.raises(ConfigError) as caught:
        load(root)

    expected = {"global": home, "committed": root / ".fw-context" / "config.toml",
                "local": root / ".fw-context" / "local.toml"}[layer]
    assert caught.value.path == expected
    assert caught.value.problem.startswith(f"[llm] {key} is a key of an LLM profile now: move it to [llm.profiles.<name>]")
    assert not caught.value.removable


def test_a_section_updates_that_is_not_a_table_warns(home, tmp_path):
    home.write_text("updates = 3\n", encoding="utf-8")

    assert load(_project(tmp_path)).config_warnings == [f"{home}: 'updates' must be a table ([updates]), not an integer"]


def test_the_state_of_an_old_index_gives_the_warnings(tmp_path, home, toolchain):
    """`_outdated_state` returned before the notes of the project."""
    from fw_context_mcp.indexer.db import open_db
    from fw_context_mcp.mcp.handlers.maintenance import get_project_status
    from tests.test_old_index import DROPPED
    from tests.test_reindex_each_build import two_builds

    root, db_path = two_builds.__wrapped__(tmp_path, toolchain)
    conn = open_db(db_path, skip_integrity_check=True)
    try:
        for column in DROPPED:
            conn.execute(f"ALTER TABLE build_configs DROP COLUMN {column}")
        conn.commit()
    finally:
        conn.close()
    local = root / ".fw-context" / "local.toml"
    local.write_text(local.read_text(encoding="utf-8") + '[llm]\nanalyze_vendor = "x"\n', encoding="utf-8")

    state = get_project_status(project_root=str(root))

    assert state["status"] == "reindex_needed", state
    assert len(state["config_warnings"]) == 1, state


def test_a_config_row_without_a_fix_command_gets_no_fix(tmp_path, home, monkeypatch):
    """A file without write permission: the fix only said "fix failed"."""
    from fw_context_mcp.deps import DepCheckResult, _fixes, run_fixes

    calls = []
    monkeypatch.setitem(_fixes.FIXABLE, "config", lambda result, root: calls.append(result) or (True, ""))
    row = DepCheckResult(name="config", status="degraded", message="no write permission", critical=False)

    assert run_fixes([row], project_root=tmp_path) == [row]
    assert not calls


def test_the_tuning_list_is_the_list_of_the_decision():
    """A second copy of the decision of 2026-10-18, on purpose.

    The tests above read their cases from ``_TUNING_KEYS`` and
    ``_PROFILE_TUNING_KEYS``: a key that moves between the two levels moves
    with them.  This copy makes a move a change that a review sees.

    The LLM backend keys left ``[llm]`` for the profiles (2026-10-20).  Their
    tuning keys (the timeout, the context size, ...) keep the warning
    level there; ``model`` does not: in a profile it selects the backend.
    """
    assert settings._TUNING_KEYS == {
        ("project", "name"),
        ("index", "index_refs"), ("index", "index_embeddings"), ("index", "rerank_top_k"),
        ("index", "min_dense_count"), ("index", "max_symbol_body_lines"), ("index", "purge_max_missing_percent"),
        ("index", "jobs"),
        ("build", "timeout"), ("build", "clean"),
        ("llm", "enabled"), ("llm", "analyze_symbols"), ("llm", "analyze_vendor"), ("llm", "reranker_model"),
        ("cache_server", "token"), ("cache_server", "batch_size"), ("cache_server", "force"),
        ("updates", "check"),
    }
    # context (2026-10-22): the context of an API model whose list gives
    # none; a wrong type leaves it 0, and the analysis then names the fix.
    assert settings._PROFILE_TUNING_KEYS == {"timeout", "stream", "num_ctx", "keep_alive", "auto_pull", "max_concurrent",
                                             "context"}


@pytest.fixture(autouse=True)
def _no_cloud_model_list(monkeypatch):
    """No request to the Ollama of the operator: the rule of the Ollama profiles asks for the cloud models."""
    from fw_context_mcp.llm import _diag

    monkeypatch.setattr(_diag, "remote_hosts", lambda url: {})
