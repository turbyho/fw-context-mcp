"""The count of the processes of an index run (``indexer/_jobs.py``)."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from fw_context_mcp.indexer import _jobs


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch):
    """Set the cores and the free memory of the machine."""

    def set_to(cores: int, memory_mib: int | None) -> None:
        monkeypatch.setattr(_jobs, "physical_cores", lambda: cores)
        monkeypatch.setattr(_jobs, "available_memory_mib", lambda: memory_mib)

    return set_to


@pytest.mark.parametrize(("memory_mib", "expected"), [
    (64_000, 12),  # the cores are the limit
    (4_000, 6),  # 80 % of 4000 MiB, for processes of 512 MiB
    (1_279, 1),  # 1023 MiB hold one process
    (1_280, 2),
    (100, 1),  # no room for a process: one works all the same
    (0, 1),
])
def test_a_fifth_of_the_free_memory_stays_free(machine, memory_mib: int, expected: int):
    machine(12, memory_mib)
    assert _jobs.count_jobs(0, units=500) == expected


def test_the_processes_never_take_more_than_the_part_for_them(machine):
    for memory in range(0, 20_000, 37):
        machine(64, memory)
        jobs = _jobs.count_jobs(0, units=500)
        assert jobs == 1 or jobs * _jobs.PROCESS_MIB <= memory * 0.8


def test_an_unknown_memory_gives_one_process(machine, caplog: pytest.LogCaptureFixture):
    machine(12, None)
    with caplog.at_level(logging.INFO):
        assert _jobs.count_jobs(0, units=500) == 1
    assert "not known" in caplog.text


def test_the_count_of_the_user_wins_over_the_memory(machine):
    machine(2, 100)
    assert _jobs.count_jobs(8, units=500) == 8
    assert _jobs.count_jobs(1, units=500) == 1


@pytest.mark.parametrize(("requested", "units", "expected"), [
    (0, 0, 1), (0, 1, 1), (0, 3, 1), (0, 4, 4), (8, 1, 1), (8, 3, 3), (-2, 500, 12),
])
def test_a_process_without_a_unit_does_not_start(machine, requested: int, units: int, expected: int):
    machine(12, 64_000)
    assert _jobs.count_jobs(requested, units=units) == expected


def test_windows_waits_for_a_limited_count_of_pipes(machine, monkeypatch: pytest.MonkeyPatch):
    machine(128, 1_000_000)
    monkeypatch.setattr(sys, "platform", "win32")
    assert _jobs.count_jobs(0, units=500) == _jobs.count_jobs(100, units=500) == 60


def test_the_threads_of_one_core_count_one_time(tmp_path: Path):
    """Two packages use the same core numbers."""
    for processor, (package, core) in enumerate([(0, 0), (0, 0), (0, 1), (0, 1), (1, 0), (1, 0)]):
        topology = tmp_path / f"cpu{processor}" / "topology"
        topology.mkdir(parents=True)
        (topology / "physical_package_id").write_text(f"{package}\n", encoding="ascii")
        (topology / "core_id").write_text(f"{core}\n", encoding="ascii")
    assert _jobs._linux_cores({0, 1, 2, 3, 4, 5}, tmp_path) == 3
    assert _jobs._linux_cores({0, 1}, tmp_path) == 1, "the process may use only these processors"
    assert _jobs._linux_cores({0, 9}, tmp_path) is None


@pytest.mark.parametrize(("limit", "used", "cache", "expected"), [
    ("2147483648", "1073741824", 0, 1024), ("1073741824", "2147483648", 0, 0), ("max", "1073741824", 0, None),
    ("2147483648", "2147483648", 536870912, 512),
])
def test_the_limit_of_a_container_counts(tmp_path: Path, limit: str, used: str, cache: int, expected: int | None):
    (tmp_path / "memory.stat").write_text(f"anon 1\ninactive_file {cache}\n", encoding="ascii")
    (tmp_path / "memory.max").write_text(f"{limit}\n", encoding="ascii")
    (tmp_path / "memory.current").write_text(f"{used}\n", encoding="ascii")
    assert _jobs._control_group_room_mib(tmp_path) == expected


def test_a_host_has_no_limit_of_a_container(tmp_path: Path):
    assert _jobs._control_group_room_mib(tmp_path) is None


VM_STAT = """\
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               12800.
Pages active:                            400000.
Pages inactive:                           51200.
Pages speculative:                         1000.
"""


def test_the_free_memory_of_a_mac():
    assert _jobs._parse_vm_stat(VM_STAT) == 1000
    assert _jobs._parse_vm_stat("") is None
    assert _jobs._parse_vm_stat("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n") is None


def test_this_machine_gives_an_answer():
    import os

    assert 1 <= _jobs.physical_cores() <= (os.cpu_count() or 1)
    memory = _jobs.available_memory_mib()
    assert memory is not None and memory > 0, f"no free memory on {sys.platform}"
