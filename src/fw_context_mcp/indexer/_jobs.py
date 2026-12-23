"""How many processes prepare the units of an index run at the same time.

``[index] jobs`` and ``fw-context index --jobs`` give the count.  0 is the
automatic count of this module, from the processor and the free memory at the
start of the run:

* One process for each physical core.  Measured on 12 cores with 24 threads:
  24 processes were not faster than 12.
* At least 20 % of the memory that is free at the start stays free, so that an
  index run does not push the programs of the user out of the memory.
* At least one process, also when the memory is short.
* One process for a run with a few units: the start of the processes takes
  longer than the units.

One process means the main process: it then does all the work itself.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

# The memory of one process.  Measured on four firmware projects (Arduino
# core for STM32 and ESP32, Mbed OS, Zephyr): 200 to 270 MiB at the peak.  The
# rest is a reserve for a unit with more C++ templates, and for the results
# that wait in the main process.
PROCESS_MIB = 512
# The part of the free memory that the processes can use.
_USABLE_PERCENT = 80
# The automatic count uses no processes below this count of units.  A process
# needs about 0.6 s until its first parse, and a unit of an incremental run
# takes 0.3 to 0.5 s (measured on the four projects).
_MIN_UNITS = 4
# Windows waits for 63 objects at most in one call, and ``connection.wait`` of
# the older Python versions gives the pipes of all processes to one call.
_WINDOWS_MAX_JOBS = 60


def count_jobs(requested: int, *, units: int) -> int:
    """Return the count of processes for a run that parses *units* units.

    *requested* is the value of the user, 0 for the automatic count.  The
    memory does not limit a value of the user.  More processes than units
    have no work.  1 means that the main process does all the work.
    """
    if units <= 1:
        return 1
    if sys.platform == "win32":
        units = min(units, _WINDOWS_MAX_JOBS)
    if requested > 0:
        return min(requested, units)
    if units < _MIN_UNITS:
        return 1
    cores = physical_cores()
    memory = available_memory_mib()
    if memory is None:
        log.info("the free memory of this machine is not known: 1 process parses the units (see --jobs)")
        return 1
    room = memory * _USABLE_PERCENT // 100 // PROCESS_MIB
    jobs = max(1, min(cores, room, units))
    if room < min(cores, units):
        log.info("%d MiB of free memory limit the run to %d process(es)", memory, jobs)
    return jobs


def available_memory_mib() -> int | None:
    """Return the memory that a program can get now, in MiB, or None when it is not known.

    On Linux, the limit of the control group counts too: in a container,
    ``MemAvailable`` is the one of the host.
    """
    from ..llm.hardware import _ram_available_mib

    if sys.platform == "darwin":
        return _mac_available_mib()
    available = _ram_available_mib()
    room = _control_group_room_mib()
    if available is None or room is None:
        return available
    return min(available, room)


def _control_group_room_mib(root: Path = Path("/sys/fs/cgroup")) -> int | None:
    """Return the memory that the control group of a container still allows, or None without a limit.

    A container sees its own group at the root of the file system.  The root
    group of a host has no ``memory.max``.  The file cache that no program
    reads now counts as free, as it does in ``MemAvailable``: after a build,
    it fills the rest of the group.
    """
    try:
        limit = (root / "memory.max").read_text(encoding="ascii").strip()
        used = (root / "memory.current").read_text(encoding="ascii").strip()
        statistics = (root / "memory.stat").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    if not limit.isdigit() or not used.isdigit():
        return None  # "max": no limit
    cache = next(
        (int(line.split()[1]) for line in statistics.splitlines() if line.startswith("inactive_file ")), 0,
    )
    return max(0, int(limit) - int(used) + cache) // (1024 * 1024)


def _mac_available_mib() -> int | None:
    """Return the free and the inactive pages of ``vm_stat``: the memory that macOS gives without a swap."""
    try:
        result = subprocess.run(
            ["/usr/bin/vm_stat"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _parse_vm_stat(result.stdout) if result.returncode == 0 else None


def _parse_vm_stat(text: str) -> int | None:
    """Return the free and the inactive memory of the output of ``vm_stat``, in MiB, or None."""
    header, _, rest = text.partition("\n")
    digits = "".join(character for character in header if character.isdigit())
    pages: dict[str, int] = {}
    for line in rest.splitlines():
        name, _, value = line.partition(":")
        value = value.strip().rstrip(".")
        if value.isdigit():
            pages[name.strip()] = int(value)
    if not digits or "Pages free" not in pages or "Pages inactive" not in pages:
        return None
    return (pages["Pages free"] + pages["Pages inactive"]) * int(digits) // (1024 * 1024)


def physical_cores() -> int:
    """Return the count of the physical cores that this process can use, at least 1.

    When the system does not tell the cores, the count of the logical
    processors serves: more processes than cores cost memory, and the limit
    of the memory applies to them too.
    """
    logical = _logical_processors()
    cores = None
    if sys.platform == "linux":
        cores = _linux_cores(os.sched_getaffinity(0))
    elif sys.platform == "darwin":
        cores = _mac_cores()
    elif sys.platform == "win32":
        cores = _windows_cores()
    return max(1, min(logical, cores) if cores else logical)


def _logical_processors() -> int:
    if sys.platform == "linux":
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


def _linux_cores(processors: set[int], root: Path = Path("/sys/devices/system/cpu")) -> int | None:
    """Return the count of the cores that *processors* belong to, or None when the system does not tell it."""
    cores = set()
    for number in processors:
        topology = root / f"cpu{number}" / "topology"
        try:
            cores.add(tuple(
                (topology / name).read_text(encoding="ascii").strip() for name in ("physical_package_id", "core_id")
            ))
        except (OSError, UnicodeDecodeError):
            return None
    return len(cores) or None


def _mac_cores() -> int | None:
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "hw.physicalcpu"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return int(value) if result.returncode == 0 and value.isdigit() else None


def _windows_cores() -> int | None:
    """Return the count of the processor cores (``GetLogicalProcessorInformationEx``), or None."""
    if sys.platform != "win32":
        return None
    import ctypes

    from .._win32 import kernel32

    relation_processor_core = 0
    size = ctypes.c_ulong(0)
    kernel32.GetLogicalProcessorInformationEx(relation_processor_core, None, ctypes.byref(size))
    if not size.value:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    if not kernel32.GetLogicalProcessorInformationEx(relation_processor_core, buffer, ctypes.byref(size)):
        return None
    # Each record starts with its relation and its size, two DWORDs.
    count = offset = 0
    while offset < size.value:
        record = int.from_bytes(buffer.raw[offset + 4:offset + 8], "little")
        if record <= 0:
            return None
        count += 1
        offset += record
    return count or None
