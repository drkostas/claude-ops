"""The check a program makes before it signals processes.

A tool that ends a process (a chat closer, a test runner cleaning up, a deploy script) is one wrong
number away from ending far more than it meant to. `kill(-1)` signals every process the caller may
signal, `kill(0)` the caller's whole process group, `kill(1)` the init process, and a list built
from a pattern that matched too much signals all of it. The check here refuses those shapes before
anything is sent:

- pid 1, pid 0 and pid -1;
- a negative pid (a process group) the caller did not start, where `own_groups` names the groups it
  did;
- more than `max_targets` targets (3 by default).

A pid that is not an integer is refused too. The check has no approval path. It gives the reason as
text, so a caller can show it, and `require` raises `Refused` with the same text.

    from claude_ops import killguard
    killguard.require(pids)                      # raises Refused
    killguard.kill(pids, signal.SIGTERM)         # checks, then signals

From a shell script: `python3 -m claude_ops.killguard 123 456` exits 0 when those targets may be
signalled and 2 with the reason when not; `--own-group N` (repeatable) names a group the caller
started, and `--max N` changes the number of targets allowed.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import signal as _signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping

MAX_TARGETS = 3


class Refused(Exception):
    """The targets are too wide to signal."""


def check(targets: Iterable[int], own_groups: Iterable[int] = (), max_targets: int = MAX_TARGETS) -> str | None:
    """Why these targets may not be signalled, or None. A negative target is a process group."""
    pids = list(targets)
    own = set(own_groups)
    for p in pids:
        if isinstance(p, bool) or not isinstance(p, int):
            return f"{p!r} is not a process id"
        if p == 1:
            return "pid 1 is the init process"
        if p == 0:
            return "pid 0 is the caller's whole process group"
        if p == -1:
            return "pid -1 is every process the caller may signal"
        if p < 0 and -p not in own:
            return f"{p} is a process group this caller did not start"
    if len(pids) > max_targets:
        return f"{len(pids)} targets is more than the {max_targets} one call may signal"
    return None


def require(targets: Iterable[int], own_groups: Iterable[int] = (), max_targets: int = MAX_TARGETS) -> None:
    why = check(targets, own_groups, max_targets)
    if why:
        raise Refused(why)


def kill(targets: Iterable[int], sig: int = _signal.SIGTERM, own_groups: Iterable[int] = (),
         max_targets: int = MAX_TARGETS, send: Callable[[int, int], None] | None = None) -> None:
    """Check `targets`, then send `sig` to each (a group with killpg). `send(pid, sig)` replaces the
    real call, for a caller that already has its own."""
    pids = list(targets)
    require(pids, own_groups, max_targets)
    for p in pids:
        if send is not None:
            send(p, sig)
        elif p < 0:
            os.killpg(-p, sig)
        else:
            os.kill(p, sig)


#: a process-table row: pid -> (parent pid, process group, command)
Table = dict


#: how long `ps` may take to list every process. On a machine at 25 times its load it took more than 5 s, and a job's
#: processes then read as none
PS_TIMEOUT_S = 20


def _libproc_tree() -> Table | None:
    """Every process as pid -> (ppid, pgid, "") from macOS's libproc, with no process started, or None
    when there is no libproc or it gives no list. A process that has ended and is not collected yet is
    in it, as `ps` lists one (the 1 passed to proc_pidinfo asks for those)."""
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    except OSError:
        return None
    pids = (ctypes.c_int * (max(lib.proc_listallpids(None, 0), 0) + 512))()   # room for ones that start meanwhile
    found = lib.proc_listallpids(pids, ctypes.sizeof(pids))
    info = (ctypes.c_uint32 * 16)()   # struct proc_bsdshortinfo: pid, ppid, pgid, ...
    size, tree = ctypes.sizeof(info), {}
    for pid in pids[:max(found, 0)]:
        if lib.proc_pidinfo(pid, 13, ctypes.c_uint64(1), info, size) == size:   # PROC_PIDT_SHORTBSDINFO
            tree[pid] = (info[1], info[2], "")
    return tree or None


def command(pid: int, table: Table | None = None) -> str:
    """The command line of one process: from its row of `table` when that holds one, else read for this
    process alone. Empty when it has ended or belongs to another user."""
    row = (table or {}).get(pid)
    if row and row[2]:
        return row[2]
    if sys.platform != "darwin":
        try:
            return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=PS_TIMEOUT_S, check=False).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    libc = ctypes.CDLL(None, use_errno=True)
    raw = ctypes.create_string_buffer(1 << 20)   # ARG_MAX, the most a command line and its environment take
    size = ctypes.c_size_t(len(raw))
    if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, raw, ctypes.byref(size), None, 0):   # KERN_PROCARGS2
        return ""
    # the number of arguments, the program's path, padding, then the arguments; the environment after them is not read
    held = raw.raw[:size.value]
    words = held[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")[:int.from_bytes(held[:4], sys.byteorder)]
    return b" ".join(words).decode(errors="replace")


def process_table(commands: bool = True) -> Table | None:
    """Every process as pid -> (ppid, pgid, command), or None when the processes cannot be listed.

    `commands=False` is for a caller that asks who started whom, or which group a process is in. The
    commands are then empty on macOS, where the list comes from libproc in about 2 milliseconds and no
    `ps` is started. A `ps` with the command lines took 100 on the same Mac, and more than 5 seconds on
    it at 40 times its load. `command(pid)` reads one command line."""
    if not commands:
        tree = _libproc_tree()
        if tree is not None:
            return tree
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,command="], capture_output=True, text=True,
                             timeout=PS_TIMEOUT_S, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table: Table = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3 and all(x.isdigit() for x in parts[:3]):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3] if len(parts) > 3 else "")
    return table


def ancestors(pid: int, table: Table) -> list[int]:
    """The parents of `pid`, nearest first."""
    chain: list[int] = []
    while pid in table and table[pid][0] > 1 and table[pid][0] not in chain:
        pid = table[pid][0]
        chain.append(pid)
    return chain


def _is_claude(command: str) -> bool:
    """Whether this process-table row's program is Claude Code itself, by the program it runs and
    never by its arguments, so naming --resume in a command line can make nothing a session."""
    first = command.split(None, 1)[0] if command.strip() else ""
    return bool(re.fullmatch(r"(?:.*/)?claude(?:-code)?", first))


def session_root(table: Table, start: int | None = None) -> int | None:
    """The Claude Code process that runs the caller: the nearest ancestor whose program is `claude`."""
    for pid in ancestors(os.getpid() if start is None else start, table):
        if _is_claude(command(pid, table)):
            return pid
    return None


def started_groups(table: Table, root: int | None = None) -> set[int]:
    """The process groups that hold a process descended from the session `root` (this caller's own
    Claude Code process by default): groups the session started, such as a background task.
    A group of the session's own process, which is also the terminal's, is not one of them."""
    root = session_root(table) if root is None else root
    if root is None:
        return set()
    groups = {g for pid, (_, g, _) in table.items() if root in ancestors(pid, table)}
    return {g for g in groups if g > 1 and g != table[root][1]}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    own: list[int] = []
    limit = MAX_TARGETS
    targets: list[object] = []
    i = 0
    try:
        while i < len(argv):
            a = argv[i]
            if a == "--own-group" and i + 1 < len(argv):
                own.append(int(argv[i + 1]))
                i += 2
            elif a == "--max" and i + 1 < len(argv):
                limit = int(argv[i + 1])
                i += 2
            elif a == "--":
                targets += argv[i + 1:]
                break
            else:
                targets.append(a)
                i += 1
        pids = [int(t) for t in targets]
    except ValueError:
        print("Blocked: a target that is not an integer process id", file=sys.stderr)
        return 2
    why = check(pids, own, limit)
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())


# --- groups started by `claude-ops detach` -------------------------------------------------------
# A command started with detach leads a session of its own and is re-parented to the init process,
# so it does not descend from the session that started it and started_groups cannot see it. detach
# writes the group it started to a small file for the session, and a caller that wants to signal the
# group later reads it back here. A recorded group counts only while the process that led it is the
# one detach started (same start time), so a pid the system reuses never inherits the allowance.

def state_dir() -> str:
    """The folder claude-ops keeps its state in (CLAUDE_OPS_STATE_DIR, else the XDG state folder)."""
    return (os.environ.get("CLAUDE_OPS_STATE_DIR")
            or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                            "claude-ops"))


def process_start(pid: int) -> str | None:
    """When the process with this pid started (as `ps` prints it), or None when there is none."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


#: how often the records are swept, at most, from the path that writes one. A sweep costs two ps
#: calls however many files there are, so once a day on a path that already reads the machine is
#: free in practice, and nothing else has to remember to call it.
SWEEP_EVERY_S = 86400.0

#: how long a record is kept after no live session would file under its name. A file that no
#: process can read again is only waste, and removing one can narrow an allowance, never widen it.
KEEP_DAYS = 7.0


def _conversation(root: int, env: Mapping[str, str] | None = None) -> str | None:
    """The conversation `root` was resumed into, read from THAT process's own command line.

    ⛔ Only the session's own root is asked, the nearest ancestor whose PROGRAM is claude, as
    session_root finds it. A process that merely names --resume in its arguments is not a Claude Code
    process and never becomes a root, so nothing can borrow another conversation's allowance by
    naming an id of its own. A FORK is left out by owned_conversations, because it carries its
    PARENT's id, and treating that as its own would let a fork and its parent stop each other's
    jobs."""
    from claude_ops.config import owned_conversations  # noqa: PLC0415
    return (owned_conversations([root], env=env) or {}).get(root)


def _conv_key(conversation: str) -> str:
    return "conv-" + re.sub(r"[^0-9A-Za-z-]+", "-", conversation)


def _proc_key(root: int, started: str) -> str:
    return re.sub(r"[^0-9A-Za-z]+", "-", f"{root}-{started}")


def _keys(root: int, start_of: Callable[[int], str | None],
          conv_of: Callable[[int], str | None] | None = None) -> list[str]:
    """The names this session's record may be filed under, the one it WRITES first.

    The conversation comes first because it is what survives a restart: keep_current ends the Claude
    Code process and starts the same conversation again, so the pid and the start time both change
    while the conversation does not, and a record filed under the process is never read again. The
    process key stays for a session whose command line names no conversation, which is a chat in its
    first life, and that key is correct for exactly that case."""
    out = []
    conversation = (conv_of or _conversation)(root)
    if conversation:
        out.append(_conv_key(conversation))
    started = start_of(root)
    if started is not None:
        out.append(_proc_key(root, started))
    return out


def _path(key: str) -> str:
    return os.path.join(state_dir(), "detached-groups", f"{key}.json")


def _session_file(root: int, start_of: Callable[[int], str | None],
                  conv_of: Callable[[int], str | None] | None = None) -> str | None:
    """Where this session RECORDS a group."""
    keys = _keys(root, start_of, conv_of)
    return _path(keys[0]) if keys else None


def _read(path: str) -> list[dict]:
    try:
        with open(path) as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("group"), int)] \
        if isinstance(rows, list) else []


def record_group(group: int, root: int | None = None, *, table: Table | None = None,
                 start_of: Callable[[int], str | None] | None = None,
                 conv_of: Callable[[int], str | None] | None = None) -> bool:
    """Remember that the session `root` (this caller's Claude Code process by default) started the
    process group `group`, whose leader is the process of that number. Returns whether it was
    recorded; it is not when there is no such session, and a failure to write is not an error."""
    start_of = start_of or process_start
    table = process_table(commands=False) if table is None else table
    root = (session_root(table) if table else None) if root is None else root
    led = start_of(group)
    path = _session_file(root, start_of, conv_of) if root is not None else None
    if path is None or led is None:
        return False
    rows = [r for r in _read(path) if r["group"] != group and start_of(r["group"]) == r.get("started")]
    rows.append({"group": group, "started": led})
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(rows, f)
        os.replace(tmp, path)
    except OSError:
        return False
    _maybe_sweep()
    return True


def recorded_groups(root: int | None = None, *, table: Table | None = None,
                    start_of: Callable[[int], str | None] | None = None,
                    conv_of: Callable[[int], str | None] | None = None) -> set[int]:
    """The groups detach started for the session `root` whose leader is still the process it
    started. A group whose leader has gone, or whose pid now belongs to another process, is not one."""
    start_of = start_of or process_start
    if root is None:
        table = process_table(commands=False) if table is None else table
        root = session_root(table) if table else None
    if root is None:
        return set()
    # every key, not only the one it writes: a chat gains a conversation key at its FIRST restart,
    # and whatever it recorded before that is still filed under the process that recorded it
    out: set[int] = set()
    for key in _keys(root, start_of, conv_of):
        for r in _read(_path(key)):
            if r["group"] > 1 and start_of(r["group"]) == r.get("started"):
                out.add(r["group"])
    return out


def sweep(*, table: Table | None = None, keep_days: float | None = None, now: float | None = None,
          start_of: Callable[[int], str | None] | None = None,
          env: Mapping[str, str] | None = None) -> int:
    """Remove the records that no live session would file under, once they are older than
    `keep_days`, and return how many were removed.

    Both conditions, never one alone. A live session's record is kept however old it is, because a
    chat resumed many times still reads the groups it started; and a gone session's record waits out
    the age, so a chat being restarted right now does not lose what it recorded a moment ago.

    ⛔ An unreadable process table or an unreadable set of conversations removes NOTHING. A ps
    that fails must never look like every session having gone, which would drop live chats' records
    and make them refuse to stop their own jobs. Removing a record can only narrow an allowance, so
    the safe direction when the machine cannot be read is to remove none."""
    from claude_ops.config import owned_conversations  # noqa: PLC0415
    keep_days = KEEP_DAYS if keep_days is None else keep_days
    now = time.time() if now is None else now
    table = process_table() if table is None else table
    if not table:
        return 0
    start_of = start_of or process_start
    claude = [pid for pid, row in table.items() if _is_claude(row[2])]
    conversations = owned_conversations(claude, env=env)
    if conversations is None:
        return 0
    live = {_conv_key(c) for c in conversations.values()}
    for pid in claude:
        started = start_of(pid)
        if started is not None:
            live.add(_proc_key(pid, started))
    folder = os.path.join(state_dir(), "detached-groups")
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not name.endswith(".json") or name[:-len(".json")] in live:
            continue
        path = os.path.join(folder, name)
        try:
            if now - os.stat(path).st_mtime < keep_days * 86400:
                continue
            os.remove(path)
        except OSError:
            continue
        removed += 1
    return removed


def _maybe_sweep(now: float | None = None, **kw) -> bool:
    """Sweep the records at most once every SWEEP_EVERY_S, and say whether this call swept.

    Called from the path that RECORDS a group, which is the one place that is already writing to
    this folder and already reading the machine, so the clean-up needs nothing of its own. The stamp
    is written BEFORE the sweep runs, so a sweep that fails is not retried on every record."""
    now = time.time() if now is None else now
    stamp = os.path.join(state_dir(), "detached-groups", ".swept")
    try:
        if now - os.stat(stamp).st_mtime < SWEEP_EVERY_S:
            return False
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "w"):
            pass
        os.utime(stamp, (now, now))
    except OSError:
        return False
    sweep(now=now, **kw)
    return True
