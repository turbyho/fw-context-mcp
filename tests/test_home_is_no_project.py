"""The home directory holds the global config, thus it is no project.

``~/.fw-context/config.toml`` is the global config.  In the home directory,
``load`` read it a second time as the config of a project and refused its
LLM profiles.  Each command that loads the config failed there, and the
error told the user to correct a valid file.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fw_context_mcp.cli import _llm
from fw_context_mcp.cli._init_variants import cmd_init_variants
from fw_context_mcp.config import settings
from fw_context_mcp.config.settings import ProjectNotInitializedError, derive_project_id, holds_global_config, load
from fw_context_mcp.deps._checks import check_config
from fw_context_mcp.mcp.handlers import maintenance

_GLOBAL = """\
[llm]
profile = "local"

[llm.profiles.local]
provider = "ollama"
url = "http://localhost:11434"
model = "a-model:7b"
"""


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """A home directory with a global config that has an LLM profile."""
    path = tmp_path / "home" / ".fw-context" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(_GLOBAL, encoding="utf-8")
    monkeypatch.setattr(settings, "_GLOBAL_CONFIG_PATH", path)
    settings._config_cache.clear()
    return path.parent.parent


def test_the_global_config_loads_in_the_home_directory(home: Path):
    cfg = load(home)

    assert (cfg.llm.profile, cfg.llm.model) == ("local", "a-model:7b")
    assert not cfg.project.id
    assert check_config(None, home).status == "ok"


def test_a_local_toml_of_the_home_directory_still_applies(home: Path):
    (home / ".fw-context" / "local.toml").write_text("[llm]\nenabled = false\n", encoding="utf-8")

    assert load(home).llm.enabled is False


def test_a_profile_in_the_config_of_a_project_is_still_an_error(home: Path, tmp_path: Path):
    project = tmp_path / "proj"
    (project / ".fw-context").mkdir(parents=True)
    (project / ".fw-context" / "config.toml").write_text(_GLOBAL, encoding="utf-8")

    assert not holds_global_config(project)
    with pytest.raises(settings.ConfigError, match="is in the global config only"):
        load(project)


def test_the_home_directory_is_known_before_the_global_config_exists(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "_GLOBAL_CONFIG_PATH", tmp_path / ".fw-context" / "config.toml")

    assert holds_global_config(tmp_path)
    assert not holds_global_config(tmp_path / "proj")


def test_the_status_of_the_home_directory_does_not_ask_for_init(home: Path):
    status = maintenance.get_project_status(project_root=str(home))

    assert status["status"] == "not_initialized"
    assert "is not a project" in status["index_message"]
    assert "fw-context init" not in status["index_message"]


def test_a_command_that_needs_a_project_tells_that_the_home_directory_is_none(home: Path):
    with pytest.raises(ProjectNotInitializedError, match="is not a project"):
        derive_project_id(home)


def test_an_id_in_the_global_config_makes_no_project_of_the_home_directory(home: Path):
    """An old release could write an ID there."""
    path = home / ".fw-context" / "config.toml"
    path.write_text(_GLOBAL + '\n[project]\nid = "0123456789abcdef"\n', encoding="utf-8")

    assert not load(home).project.id
    assert not settings.is_initialized_project(home)
    assert maintenance.get_project_status(project_root=str(home))["status"] == "not_initialized"


def test_configure_llm_does_not_ask_for_init_in_the_home_directory(home: Path):
    answer = maintenance.configure_llm(project_root=str(home), profile="local")

    assert answer["status"] == "error"
    assert "is not a project" in answer["message"]
    assert not (home / ".fw-context" / "local.toml").exists()


def test_the_llm_commands_take_the_home_directory_for_no_project(home: Path):
    """A choice "for this project" went into ``~/.fw-context/local.toml``, which no project reads."""
    root, cfg = _llm._project_and_config(argparse.Namespace(project=str(home)))

    assert root is None
    assert cfg.llm.profile == "local"


def test_init_variants_does_not_write_into_the_global_config(home: Path, capsys):
    """The builds of the global config apply to each project that has none."""
    code = cmd_init_variants(argparse.Namespace(project=str(home), variants_command="add", name="board"))

    assert code == 1
    assert "is not a project" in capsys.readouterr().err
    assert (home / ".fw-context" / "config.toml").read_text(encoding="utf-8") == _GLOBAL


def test_a_home_directory_that_is_a_link_is_known_before_the_first_use(tmp_path: Path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this account of Windows cannot make a link")
    monkeypatch.setattr(settings, "_GLOBAL_CONFIG_PATH", link / ".fw-context" / "config.toml")

    assert holds_global_config(real)


@pytest.mark.parametrize("config", [_GLOBAL, None], ids=["global config", "first use"])
def test_init_in_the_home_directory_stops_before_a_write(tmp_path: Path, config: str | None):
    """An ID in the global config applies to each project that has none."""
    directory = tmp_path / ".fw-context"
    if config is not None:
        directory.mkdir()
        (directory / "config.toml").write_text(config, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "fw_context_mcp.cli", "init", "--project", str(tmp_path), "--quick", "--skip-doctor"],
        env={**os.environ, "FW_CONTEXT_HOME": str(directory)}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )

    assert result.returncode == 1
    assert "is not a project" in result.stderr
    if config is None:
        assert not directory.exists()
    else:
        assert (directory / "config.toml").read_text(encoding="utf-8") == config
        assert [path.name for path in directory.iterdir()] == ["config.toml"]
