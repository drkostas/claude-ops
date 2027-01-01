"""The machine's processes, read from the macOS kernel with no program started.

`ps` is a program, so on a loaded machine it waits like every other one. On a Mac with 1,150 processes at 25 times
its load, a `ps` limited to 10 seconds held its caller for 35 and gave nothing, while `listing()` answers in about 2
milliseconds and the names and arguments of every process in 30 of processor time. A reader that takes such a silent
`ps` for "no processes" then reports that everything has ended.

- `listing()`: every process of every user, with its parent, group, owner and start.
- `one(pid)`: the row of one process, without reading the others.
- `arguments(pid)`: the words a process was started with, for a process of the same user.
- `snapshot()`: `listing()` with those words beside each row.
- `program(pid, row, words)`: what `ps -o comm=` prints for it.
- `path(pid)`: the file of the program it runs, for a process of any user.
- `processor_seconds(pid)`: the processor time it has used, for a process of the same user.
- `folder(pid)`: the folder it runs in, for a process of the same user.
- `terminals(pids)`: which of them have a controlling terminal, for a process of any user.
- `alive(pid)`: whether it runs. One that has ended and was not collected by its parent does not.
- `group_alive(pgid)`: whether a process of that group runs, for one whose leader may be gone.
- `starts()`: how many of the kernel's numbers for processes are used since the Mac started, of `STARTS_LIMIT`.

Each returns None when there is no answer, and never an empty one for "could not look". Off macOS every answer is
None, so a caller keeps its `ps` for there. `alive` and `group_alive` answer there too.
"""
from __future__ import annotations

import ctypes
import functools
import itertools
import os
import struct
import sys
from typing import NamedTuple

#: sizeof(struct kinfo_proc) and the places in it that are read here (sys/sysctl.h, sys/proc.h). `listing` checks them
#: on every read against the one row it knows, its own process.
ROW = 648
_STARTED, _STAT, _PID, _NAME, _OWNER, _PARENT, _TERMINAL = 0, 36, 40, 243, 420, 560, 572
_STOPPED, _ENDED = 4, 5  # SSTOP: a signal stopped it. SZOMB: it has ended, and its parent has not collected it
ARG_MAX = 1 << 20       # the most a command line and its environment take
DEFUNCT = "<defunct>"   # what ps prints for one that has ended
STARTS_LIMIT = 1 << 31  # the kernel counts them in a signed 32-bit number (p_idversion)


class Process(NamedTuple):
    ppid: int
    pgid: int
    uid: int
    started: float      # seconds since the epoch
    ended: bool         # waits for its parent to collect it
    name: str           # at most 16 characters, and for some programs their version: `program` gives the full one
    stopped: bool = False   # a signal stopped it, and it waits for another to go on (state T in ps)
    terminal: int | None = None   # the device number of its controlling terminal, None when it has none


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


@functools.lru_cache(maxsize=1)
def _libraries():
    """(libc, libproc, nanoseconds in one tick of the processor clock), or None where there is no such kernel."""
    if sys.platform != "darwin":
        return None
    try:
        libc, libproc = ctypes.CDLL(None, use_errno=True), ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    except OSError:
        return None
    base = _Timebase()
    libc.mach_timebase_info(ctypes.byref(base))
    return libc, libproc, base.numer / base.denom if base.denom else 1.0


def _parse(raw: bytes) -> dict[int, Process]:
    out = {}
    for at in range(0, len(raw) - ROW + 1, ROW):
        sec, usec = struct.unpack_from("<qi", raw, at + _STARTED)
        pid, = struct.unpack_from("<i", raw, at + _PID)
        uid, = struct.unpack_from("<I", raw, at + _OWNER)
        ppid, pgid = struct.unpack_from("<ii", raw, at + _PARENT)
        terminal, = struct.unpack_from("<i", raw, at + _TERMINAL)     # -1 for none
        name = raw[at + _NAME:at + _NAME + 17].partition(b"\0")[0].decode(errors="replace")
        out[pid] = Process(ppid, pgid, uid, sec + usec / 1e6, raw[at + _STAT] == _ENDED, name,
                           raw[at + _STAT] == _STOPPED, None if terminal == -1 else terminal)
    return dict(sorted(out.items()))


def listing() -> dict[int, Process] | None:
    """Every process by pid, in the order of their numbers, or None when the kernel gives no list."""
    libs = _libraries()
    if libs is None:
        return None
    mib = (ctypes.c_int * 4)(1, 14, 0, 0)       # CTL_KERN, KERN_PROC, KERN_PROC_ALL
    for _ in range(4):                          # more may start between the two calls, so there is room for some
        size = ctypes.c_size_t(0)
        if libs[0].sysctl(mib, 4, None, ctypes.byref(size), None, 0):
            return None
        room = ctypes.create_string_buffer(size.value + 64 * ROW)
        size = ctypes.c_size_t(len(room))
        if not libs[0].sysctl(mib, 4, room, ctypes.byref(size), None, 0):
            rows = _parse(ctypes.string_at(room, size.value))
            # this process runs, so a list without it, or with another parent, group or owner, is not one to believe
            me = rows.get(os.getpid())
            return rows if me is not None and me[:3] == (os.getppid(), os.getpgrp(), os.getuid()) else None
    return None


def one(pid: int) -> Process | None:
    """The row of `pid` as `listing` gives it, or None when there is no such process. Raises OSError when the kernel
    does not answer, because None would say that it does not run."""
    libs = _libraries()
    if libs is None:
        return None
    row = ctypes.create_string_buffer(ROW)
    size = ctypes.c_size_t(ROW)                 # CTL_KERN, KERN_PROC, KERN_PROC_PID
    if libs[0].sysctl((ctypes.c_int * 4)(1, 14, 1, pid), 4, row, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), f"the kernel did not say whether process {pid} runs")
    return _parse(row.raw).get(pid) if size.value == ROW else None


def terminals(pids) -> dict[int, bool] | None:
    """{pid: whether it has a controlling terminal} for those of `pids` that run. None when the kernel gives no
    answer, so an answer that leaves a pid out always means that it does not run."""
    if _libraries() is None:
        return None
    out = {}
    for pid in pids:
        try:
            row = one(pid)
        except OSError:
            return None
        if row is not None and not row.ended:
            out[pid] = row.terminal is not None
    return out


def alive(pid) -> bool | None:
    """Whether `pid` runs, another user's process included. None when it cannot be told.

    ⛔ A signal of 0 answers for a program that has ended too, as long as its parent has not collected it, and a parent
    that never does keeps it so for days. Whatever such a program held (a place in a queue, a lock) was then held by
    nobody. So the kernel is asked for its state as well. A process whose state cannot be read counts as running."""
    try:
        pid = int(pid)
        if pid <= 0:                            # 0 and below name groups of processes, and this one is in one of them
            return None
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except (OSError, ValueError, TypeError, OverflowError):
        return None
    return not _ended(pid)


def group_alive(pgid) -> bool | None:
    """Whether any process of the group `pgid` runs, its leader or one that outlived it. None when it cannot be told.
    A group keeps its number for as long as it has a member, so no other process takes that number meanwhile."""
    try:
        pgid = int(pgid)
        if pgid <= 1:
            return None
        rows = listing()
        if rows is not None:
            return any(r.pgid == pgid and not r.ended for r in rows.values())
        os.killpg(pgid, 0)                      # answers for a member that ended and was not collected, too
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return None
    return True


def _ended(pid: int) -> bool:
    """Whether `pid` has ended and waits for its parent to collect it. False when that cannot be read."""
    if _libraries() is not None:
        try:
            got = one(pid)
        except OSError:
            return False
        return got is not None and got.ended
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:                     # Linux: "1234 (a name) Z 1 ..."
            return f.read().rpartition(b")")[2].split()[:1] == [b"Z"]
    except OSError:
        return False


def _started_with(pid: int, room=None) -> tuple[int, list[bytes]] | None:
    """(how many words `pid` was started with, those words and then its variables), or None when it could not be read."""
    libs = _libraries()
    if libs is None:
        return None
    room = ctypes.create_string_buffer(ARG_MAX) if room is None else room
    size = ctypes.c_size_t(len(room))
    if libs[0].sysctl((ctypes.c_int * 3)(1, 49, pid), 3, room, ctypes.byref(size), None, 0):   # KERN_PROCARGS2
        return None
    # the number of words, the program's path, padding, the words, the variables, an empty one, then what the system adds
    held = ctypes.string_at(room, size.value)
    return int.from_bytes(held[:4], sys.byteorder), held[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")


def arguments(pid: int, room=None) -> list[str] | None:
    """The words `pid` was started with, the program first. None when it has ended, belongs to another user, or could
    not be read. `room` is a buffer of ARG_MAX bytes to use again, for a caller that asks for many."""
    count, held = _started_with(pid, room) or (0, [])
    return [w.decode(errors="replace") for w in held[:count]] or None


def variables(pid: int, room=None) -> list[str] | None:
    """The environment `pid` was started with, each as NAME=value. None as for `arguments`, and an empty list for a program
    whose environment the system hides, as macOS does for its own."""
    got = _started_with(pid, room)
    if got is None:
        return None
    return [w.decode(errors="replace") for w in itertools.takewhile(bool, got[1][got[0]:])]


def snapshot() -> dict[int, tuple[Process, list[str] | None]] | None:
    """{pid: (its row, the words it was started with)} for every process, or None when the kernel gives no list. The
    words are None for another user's process, for one that has ended, and for one caught while it starts another
    program or ends, which is asked a second time first. One of the user's own that ended during the reading is left
    out."""
    rows = listing()
    if rows is None:
        return None
    room, me, out, again = ctypes.create_string_buffer(ARG_MAX), os.getuid(), {}, []
    for pid, row in rows.items():
        words = None if row.ended or row.uid != me else arguments(pid, room)
        if words is None and row.uid == me and not row.ended:
            again.append(pid)
        out[pid] = (row, words)
    if again:
        now = listing() or rows
        for pid in again:
            if pid in now:
                out[pid] = (now[pid], None if now[pid].ended else arguments(pid, room))
            else:
                del out[pid]
    return out


def program(pid: int, row: Process, words: list[str] | None) -> str:
    """The program as `ps -o comm=` prints it: the first word it was started with, and for one of the user's own whose
    words could not be read its short name in parentheses. For another user's process it is the path of its file."""
    if row.ended:
        return DEFUNCT
    if words and words[0].strip():
        return words[0].strip()
    if row.uid == os.getuid():
        return f"({row.name})"
    return path(pid) or row.name


def path(pid: int) -> str | None:
    """The file of the program `pid` runs, for a process of any user, or None when it has ended or is not known."""
    libs = _libraries()
    if libs is None:
        return None
    room = ctypes.create_string_buffer(4096)
    got = libs[1].proc_pidpath(pid, room, len(room))
    return room.raw[:got].decode(errors="replace") if got > 0 else None


def starts() -> int | None:
    """How many of the kernel's numbers for processes are used since the Mac started, or None when it does not say.

    macOS gives every new process the next number (its pid version), and another one when that process then runs a
    program, so the start of one command takes more than one. Nothing but a restart sets the count back, and it has
    room for STARTS_LIMIT. Users of Macs that reached it have reported that programs which check who is calling, the
    unlock screen among them, stopped working until a restart. A Mac that runs tests all day can use hundreds a second.

    This is the highest number of a process that runs now, so it is behind the kernel's own count by what started and
    ended since that process began."""
    libs, rows = _libraries(), listing()
    if libs is None or rows is None:
        return None
    room, seen = ctypes.create_string_buffer(56), {}        # struct proc_uniqidentifierinfo, the version is at 32
    for pid in rows:
        if libs[1].proc_pidinfo(pid, 17, ctypes.c_uint64(0), room, len(room)) == len(room):
            seen[pid] = struct.unpack_from("<i", room.raw, 32)[0]
    # this process was given a number, so a reading without it is not one to believe
    return max(seen.values()) if seen.get(os.getpid(), 0) > 0 else None


def processor_seconds(pid: int) -> float | None:
    """The processor time `pid` has used so far, or None when it has ended or belongs to another user."""
    libs = _libraries()
    if libs is None:
        return None
    info = ctypes.create_string_buffer(96)      # struct proc_taskinfo: two sizes, then user and system ticks
    if libs[1].proc_pidinfo(pid, 4, ctypes.c_uint64(0), info, len(info)) != len(info):       # PROC_PIDTASKINFO
        return None
    return sum(struct.unpack_from("<QQ", info.raw, 16)) * libs[2] / 1e9


def folder(pid: int) -> str | None:
    """The folder `pid` runs in, as `lsof -d cwd` names it, so a folder removed since keeps its path. None when the
    process has ended or belongs to another user."""
    libs = _libraries()
    if libs is None:
        return None
    # struct proc_vnodepathinfo: the working folder and the root, each a description of 152 bytes and a path of 1024
    info = ctypes.create_string_buffer(2 * (152 + 1024))
    if libs[1].proc_pidinfo(pid, 9, ctypes.c_uint64(0), info, len(info)) != len(info):       # PROC_PIDVNODEPATHINFO
        return None
    return info.raw[152:152 + 1024].partition(b"\0")[0].decode(errors="replace") or None


def command_lines(pids) -> dict[int, str] | None:
    """{pid: command line} for those of `pids` that run. None when one of them runs and its words could not be read,
    another user's process among them, so an answer that leaves a pid out always means that it does not run."""
    room, out, unread = ctypes.create_string_buffer(ARG_MAX), {}, []
    for pid in pids:
        words = arguments(pid, room) or arguments(pid, room)
        if words is None:
            unread.append(pid)
        else:
            out[pid] = " ".join(words)
    if unread:
        rows = listing()
        if rows is None or any(p in rows and not rows[p].ended for p in unread):
            return None
    return out
