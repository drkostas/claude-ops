"""footprint — a process's memory footprint, the figure top shows as MEM, read with proc_pid_rusage.

phys_footprint counts compressed pages, as top's MEM does, and reading it for one process takes
about a microsecond, so a cap can watch a process tree every few seconds without asking `top`.

Only this user's processes: proc_pid_rusage refuses another user's process, so footprint_gb says
None for it, never a guess. `every_gb` asks `top`, which may read them all, for a caller that looks for a
large process of any user, and `every_size` says beside it how much of each is compressed. macOS only.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import re
import subprocess
from typing import Callable, Mapping, NamedTuple

from . import proclist


class _RusageInfoV2(ctypes.Structure):
    """libproc's rusage_info_v2 (sys/resource.h): a uuid, then 64-bit counters in this order."""
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
        "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
        "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time",
        "ri_child_pkg_idle_wkups", "ri_child_interrupt_wkups", "ri_child_pageins",
        "ri_child_elapsed_abstime", "ri_diskio_bytesread", "ri_diskio_byteswritten")]


_libproc = None


def _usage(pid: int) -> _RusageInfoV2 | None:
    """proc_pid_rusage's counters for one process, or None for a process that is gone or another user's,
    and on a system that has no libproc."""
    global _libproc
    if _libproc is None:
        try:
            _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        except OSError:          # not macOS: there is no proc_pid_rusage to ask
            _libproc = False
    if _libproc is False:
        return None
    info = _RusageInfoV2()
    if _libproc.proc_pid_rusage(int(pid), 2, ctypes.byref(info)) != 0:     # RUSAGE_INFO_V2
        return None
    return info


def footprint_gb(pid: int) -> float | None:
    """A process's memory footprint in GB, the figure top shows as MEM (phys_footprint, which counts
    compressed pages), from proc_pid_rusage in about a microsecond. None for a process that is gone
    or another user's."""
    info = _usage(pid)
    return None if info is None else info.ri_phys_footprint / 1024 ** 3


def resident_gb(pid: int) -> float | None:
    """How much of a process is in memory now, in GB (resident_size, the figure ps shows as RSS). Pages
    the system swapped out or compressed are not in it, so a process whose resident size falls far below
    its footprint is mostly waiting on swap. None for a process that is gone or another user's."""
    info = _usage(pid)
    return None if info is None else info.ri_resident_size / 1024 ** 3


_TOP_ROW = re.compile(r"^\s*(\d+)\s+([\d.]+)([BKMGT])[+-]?(?:\s+([\d.]+)([BKMGT])[+-]?)?\s*$", re.M)
_UNITS = {"B": 1 / 1024 ** 3, "K": 1 / 1024 ** 2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}


class Size(NamedTuple):
    """What one process holds, in GB: its footprint, and the part of it that macOS has compressed or swapped out."""
    footprint: float
    packed: float | None


def parse_sizes(text: str) -> dict[int, Size]:
    """{pid: Size} from what `top -l 1 -stats pid,mem,cmprs` prints, in the order it lists them. `packed` is None when
    the text has no such column."""
    return {int(pid): Size(float(n) * _UNITS[unit], float(packed) * _UNITS[of] if packed else None)
            for pid, n, unit, packed, of in _TOP_ROW.findall(text)}


def parse_top(text: str) -> dict[int, float]:
    """{pid: footprint in GB} from the same text, in the order it lists them."""
    return {pid: size.footprint for pid, size in parse_sizes(text).items()}


def every_size(*, timeout: float = 60, env: Mapping[str, str] | None = None) -> dict[int, Size] | None:
    """{pid: Size} for every process of every user, the largest footprint first, from one run of `top`. None when
    `top` cannot run, fails or does not finish in `timeout` seconds, never an empty answer for "could not look".

    `top` reads all processes whether it prints one or all of them, half a second on a quiet Mac and up to half a
    minute at many times its load, so a caller with several questions asks once."""
    try:
        r = subprocess.run(["/usr/bin/top", "-l", "1", "-o", "mem", "-stats", "pid,mem,cmprs"], capture_output=True,
                           text=True, timeout=timeout, env=dict(env) if env is not None else None)
    except (OSError, subprocess.SubprocessError):
        return None
    return (parse_sizes(r.stdout) or None) if r.returncode == 0 else None


def every_gb(*, timeout: float = 60, env: Mapping[str, str] | None = None) -> dict[int, float] | None:
    """{pid: footprint in GB}, `every_size` for a caller that asks about nothing else."""
    sizes = every_size(timeout=timeout, env=env)
    return None if sizes is None else {pid: size.footprint for pid, size in sizes.items()}


def packed_by_nobody_gb(sizes: Mapping[int, Size], pages: int, page_bytes: int = 16384) -> float | None:
    """How much compressed memory belongs to no process, in GB: the `pages` macOS holds compressed, less what `sizes`
    says every process has there. None when `sizes` holds no compressed sizes.

    Memory that no process owns any more stays compressed until the program that shared it lets go, and no list of
    programs shows it. A page that several processes share counts once for each of them, so a healthy Mac answers a
    few GB below zero. Read `pages` (`kernel_memory.read_compressor`) close to the moment `sizes` was read."""
    held = [size.packed for size in sizes.values() if size.packed is not None]
    return pages * page_bytes / 1024 ** 3 - sum(held) if held else None


#: where the programs of macOS itself lie. /usr/bin and /bin are left out: those are tools somebody starts.
OF_MACOS = ("/System/", "/usr/libexec/", "/usr/sbin/", "/sbin/")
#: programs of macOS whose size is somebody else's, because they hold a virtual machine's memory
HOLDS_A_GUEST = ("/com.apple.Virtualization.VirtualMachine",)


def largest_of_macos(sizes: Mapping[int, float], path: Callable[[int], str | None] = proclist.path,
                     ) -> tuple[int, str, float] | None:
    """(pid, file, GB) of the largest program that belongs to macOS itself, from `every_gb`'s answer, or None when
    `sizes` holds none.

    Almost all of them stay under 100 MB, so one that holds gigabytes is a fault, and it does not show beside a
    browser or a terminal that is larger still."""
    for pid, gb in sorted(sizes.items(), key=lambda s: (-s[1], s[0])):
        file = path(pid)
        if file and file.startswith(OF_MACOS) and not file.endswith(HOLDS_A_GUEST):
            return pid, file, gb
    return None


def total_gb(pids) -> float:
    """The footprints of these processes added up, in GB; a process that is gone counts nothing."""
    return sum(gb for pid in pids if (gb := footprint_gb(pid)) is not None)


def total_resident_gb(pids) -> float:
    """The resident sizes of these processes added up, in GB; a process that is gone counts nothing."""
    return sum(gb for pid in pids if (gb := resident_gb(pid)) is not None)
