"""What Claude Code is installed with, and what a running chat is running.

A running chat keeps the binary, the settings, the MCP servers and the instructions it started
with. When Claude Code updates itself, or a CLAUDE.md changes, the open chats do not notice. These
functions read both sides: the installed version and a fingerprint of each thing a chat loads at
start, and for a process, the version it runs and when it started.

- A fingerprint, never a file time. `~/.claude.json` is rewritten by Claude Code itself many times
  an hour, so its modification time says nothing. Each source is a hash of the part that matters.
- What cannot be read is None, never a guess. A process whose binary lsof cannot see has no
  version, and a caller should leave it alone rather than call it out of date.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from . import proclist

HOME = Path.home()
CLAUDE_BIN = HOME / ".local/bin/claude"
SETTINGS = HOME / ".claude/settings.json"
CLAUDE_JSON = HOME / ".claude.json"
PLUGINS = HOME / ".claude/plugins/installed_plugins.json"
GLOBAL_MD = HOME / ".claude/CLAUDE.md"
#: the version in a Claude Code binary's path, in both layouts it installs: `versions/2.1.294` and
#: `versions/bundles/2.1.351@<hash>/claude.app/Contents/MacOS/claude`, the second from 2.1.347 on
VERSION = re.compile(r"/claude/versions/(?:bundles/)?(\d[^/@\s]*)(?:@[^/\s]*)?(?:/claude\.app/Contents/MacOS/claude)?$")
IMPORT = re.compile(r"^@(\S+)\s*$", re.M)


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def digest_json(path: os.PathLike | str, key: str | None = None) -> str | None:
    """A fingerprint of a JSON file (or of one key in it) that ignores key order and spacing.
    None when the file is missing or unreadable; the empty object when the key is absent."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if key is not None:
        data = data.get(key, {}) if isinstance(data, dict) else {}
    return fingerprint(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


#: the settings keys Claude Code applies to a running session when the file changes, so a change to
#: them needs no restart (its settings documentation, "When edits take effect": edits to
#: `permissions` and `hooks` reach the running session; `model`, `effortLevel` and `modelSettings`
#: are read once at start). Every other key still counts, because it is not known to be reloaded.
RELOADED_KEYS = ("hooks", "permissions")
#: the one key under `permissions` that a running session keeps from its start: removing it does not
#: lift the block until the session restarts
KEPT_FROM_START = {"permissions": ("blockReadsOutsideWorkingDirectories",)}


#: the settings keys whose whole effect is something Claude Code does as a session starts, such as
#: connecting Remote Control. A session already running has nothing to take from a change to them, so a
#: restart would only repeat what the next start does anyway. They are left out of restart_digest and
#: fingerprinted on their own by start_only_digest.
#: `skillListingMaxDescChars` is one of them too. Claude Code writes the list of skills at a start and again at
#: each compaction, and a session that runs reads the setting anew there (seen in 2.1.358, where the list of a
#: running session went from 34,395 to 14,595 characters at its next compaction). Until then it keeps the list it has.
START_ONLY_KEYS = ("remoteControlAtStartup", "skillListingMaxDescChars")


def settings_digest(path: os.PathLike | str = SETTINGS, leave_out: tuple[str, ...] = ()) -> str | None:
    """A fingerprint of a settings file without what a running session reloads by itself
    (RELOADED_KEYS, apart from KEPT_FROM_START) and without the keys in `leave_out`, so it changes only
    when a change needs a restart. None when the file is missing or unreadable."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        kept = {k: v for k, v in data.items() if k not in RELOADED_KEYS and k not in leave_out}
        for key, names in KEPT_FROM_START.items():
            part = data.get(key)
            if isinstance(part, dict):
                held = {n: part[n] for n in names if n in part}
                if held:
                    kept[key] = held
        data = kept
    return fingerprint(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


def restart_digest(path: os.PathLike | str = SETTINGS) -> str | None:
    """settings_digest without START_ONLY_KEYS: a change to it means a running session works differently
    once it restarts. None when the file is missing or unreadable."""
    return settings_digest(path, leave_out=START_ONLY_KEYS)


def start_only_digest(path: os.PathLike | str = SETTINGS) -> str | None:
    """A fingerprint of the START_ONLY_KEYS of a settings file alone: a change to it takes effect by itself
    at a session's next start (or compaction) and is no reason to restart one. None when the file is missing or unreadable."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    part = {k: data[k] for k in START_ONLY_KEYS if k in data} if isinstance(data, dict) else {}
    return fingerprint(json.dumps(part, sort_keys=True, separators=(",", ":")).encode())


#: what names the account Claude Code is signed in to; the rest of `oauthAccount` (the profile,
#: rate tiers, the time it was fetched) changes without a new login
#: (built from parts, because a pair of quoted names on one line reads as a login to secret scanners)
LOGIN_KEYS = tuple(f"{part}Uuid" for part in ("account", "organization"))


def login_digest(path: os.PathLike | str = CLAUDE_JSON) -> str | None:
    """A fingerprint of the account Claude Code is signed in to. A running chat keeps the login it
    started with, so a change after it started means it needs a restart. None when the file cannot
    be read or holds no login."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    account = data.get("oauthAccount") if isinstance(data, dict) else None
    if not isinstance(account, dict) or not account.get("accountUuid"):
        return None
    return fingerprint(json.dumps([account.get(k) for k in LOGIN_KEYS]).encode())


#: the key in Claude Code's user config that answers its "Resume this conversation?" question for good. Without
#: it, every `claude --resume` stops on that question (it warns that a resume uses part of the usage limit)
#: until a person answers, so a session restarted by a script waits there with no error.
RESUME_DIALOG_KEY = "resumeReturnDismissed"


def resume_dialog_dismissed(path: os.PathLike | str = CLAUDE_JSON) -> bool | None:
    """Whether Claude Code will resume a conversation without asking first: True when the user config holds
    RESUME_DIALOG_KEY as true, False when the file is readable and the key is missing or anything else. None
    when the file cannot be read, which says nothing either way."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get(RESUME_DIALOG_KEY) is True


def _canonical(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def mcp_server_shapes(path: os.PathLike | str = CLAUDE_JSON, key: str = "mcpServers") -> dict[str, dict] | None:
    """What a change to each MCP server's definition can mean to a running session:
    {name: {"digest", "without_p", "module"}}. `digest` covers the whole definition, `without_p` the
    same definition with Python's -P flag left out, and `module` is the top package a
    `python -m <package.module>` server runs, or None. Only fingerprints and a package name are
    returned, never the arguments or the environment, which can hold tokens. None when the file
    cannot be read."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    servers = data.get(key, {}) if isinstance(data, dict) else {}
    out: dict[str, dict] = {}
    for name, spec in (servers if isinstance(servers, dict) else {}).items():
        if not isinstance(spec, dict):
            continue
        args = [str(a) for a in spec.get("args") or []]
        module = None
        if "-m" in args and args.index("-m") + 1 < len(args):
            module = args[args.index("-m") + 1].split(".")[0] or None
        bare = {**spec, "args": [a for a in args if a != "-P"]} if "args" in spec else spec
        out[name] = {"digest": fingerprint(_canonical(spec)), "without_p": fingerprint(_canonical(bare)),
                     "module": module}
    return out


def mcp_change_affects(then: dict | None, now: dict | None, folder: os.PathLike | str | None) -> str | None:
    """Why a change of one MCP server's definition, from `then` to `now` (two entries of
    mcp_server_shapes), changes something for a session working in `folder`, or None when it does
    not. A session keeps the servers it started with until it restarts.

    - A server that did not exist when the session started was never loaded by it: None.
    - A server removed since: the session still runs it, which is a change.
    - A change that only adds or removes -P matters only when the folder holds the server's top
      package, because -P only stops Python putting the working folder first on its import path, so
      a folder without that package imports the same code either way."""
    if not then:
        return None
    if not now:
        return "a server it runs was removed"
    if then.get("digest") == now.get("digest"):
        return None
    module = now.get("module") or then.get("module")
    if then.get("without_p") == now.get("without_p"):
        if module and folder and Path(folder, module).is_dir():
            return f"-P changed, and its folder holds {module}, which the server imports"
        return None
    return "a server it runs is defined differently"


def digest_files(paths: list[Path]) -> str | None:
    """One fingerprint over the files that exist, names included; None when none exists."""
    h = hashlib.sha256()
    seen = False
    for p in paths:
        try:
            data = Path(p).read_bytes()
        except OSError:
            continue
        seen = True
        h.update(str(p).encode() + b"\0" + data + b"\0")
    return h.hexdigest()[:16] if seen else None


def instruction_files(path: os.PathLike | str = GLOBAL_MD) -> list[Path]:
    """A CLAUDE.md and the files it includes with a line `@file`, one level deep, relative to the
    CLAUDE.md's own folder (`@tools.md` in ~/.claude/CLAUDE.md is ~/.claude/tools.md)."""
    path = Path(path)
    try:
        text = path.read_text()
    except OSError:
        return [path]
    out = [path]
    for name in IMPORT.findall(text):
        p = Path(os.path.expanduser(name))
        out.append(p if p.is_absolute() else path.parent / p)
    return out


def project_claude_mds(cwd: os.PathLike | str, global_md: os.PathLike | str = GLOBAL_MD) -> list[Path]:
    """Every CLAUDE.md a chat in `cwd` loads: in its folder and in each folder above it (the global
    one is not counted here)."""
    out = []
    p = Path(cwd)
    for d in (p, *p.parents):
        f = d / "CLAUDE.md"
        if f != Path(global_md) and f.is_file():
            out.append(f)
    return out


def version_of_binary(path: str | None) -> str | None:
    """`2.1.294` from `~/.local/share/claude/versions/2.1.294`, and `2.1.351` from
    `~/.local/share/claude/versions/bundles/2.1.351@<hash>/claude.app/Contents/MacOS/claude`, or None."""
    m = VERSION.search(path or "")
    return m.group(1) if m else None


# The fields `processes_read` asks ps for, written once so the reader and the parser cannot drift
# apart. `comm` stays last because it is the only one that can contain a space.
PS_FIELDS = "pid=,ppid=,lstart=,time=,comm="
# A cumulative processor time as ps prints it: `12:34.56`, `1:02:03`, or `2-03:04:05` with days.
CPU_TIME = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)(?:\.(\d+))?$")


def cpu_seconds(word: str) -> float | None:
    """Seconds from a processor time as ps prints it, or None when the word is not one.

    None means "this is not a processor time", never "no processor time was used": a process that has
    used none prints `0:00.00`, which is 0.0. A caller that treats None as zero would read a parse it
    could not make as a process that has done no work, which is the opposite of what it knows."""
    m = CPU_TIME.match(word)
    if not m:
        return None
    days, hours, minutes, seconds, frac = m.groups()
    total = int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    return total + float(f"0.{frac}") if frac else float(total)


def worked_since(before: float | None, after: float | None) -> bool | None:
    """Whether a process has used any processor time between two readings of its `cpu` seconds, or
    None when that cannot be told (either reading is missing).

    This is what separates a STUCK process from a merely SLOW one, and the two need opposite
    treatment: end the stuck one, leave the slow one alone. How long something has been running
    cannot tell them apart, because a process starved of processor time looks exactly like a process
    that has stopped doing anything. A process at the back of the queue on a loaded machine, or one
    running at the lowest priority on purpose, can take hours over work that normally takes minutes,
    and every second of that is real work that ending it would throw away.

    So a warning that judges something by how long it has taken reads this as well, and stays quiet
    while the answer is True. It costs nothing, because the processor time comes from the same ps
    call that already reads the elapsed time.

    Advancing AT ALL is the test, rather than advancing by some chosen amount, because a hung process
    uses exactly none and a working one uses some, however slowly. The one case this cannot settle is
    a process using less processor time than ps can show between two readings, which is why readings
    far enough apart to hold real work are the caller's part of this: a process at two per cent of one
    processor still shows more than a second of work a minute, which ps prints.

    None is not False. A caller that cannot tell has not learnt that the process is stuck, so it
    reports what it measured and says the rest is unknown rather than warning as if it knew.

    NEVER ASK THIS OF A PROCESS THAT ONLY SUPERVISES OTHERS, which is the one way to turn this
    reading into the opposite mistake. A process that starts children and waits for them does its
    work in THEIR processor time and uses almost none of its own, so this answers False for a
    supervisor that is perfectly healthy. Measured while writing this: a build that had been running
    for two hours and forty-seven minutes, and had written a new line to its log four minutes
    earlier, had used three hundredths of a second of processor time. A caller that read that as
    stuck would end work that was fine.

    So the caller decides which reading applies before asking. For a process doing its own work, its
    own processor time. For one supervising others, either the total over its whole process tree,
    which `parse_ps`'s ppid makes reachable without another reading, or the progress of whatever it
    produces, such as a log still gaining lines. The second is often the better instrument anyway,
    because it measures the result rather than the effort."""
    if before is None or after is None:
        return None
    return after > before


def parse_ps(text: str) -> dict[int, dict]:
    """`ps -A -o <PS_FIELDS>` into {pid: {ppid, started, cpu, comm}}. lstart is five words
    (`Thu Oct  9 12:00:00 2026`), in local time, and `cpu` is processor seconds.

    The word after lstart is read as the processor time when it is one and as the start of `comm`
    when it is not, so text from a ps without the `time` field still parses, with `cpu` None. That is
    one rule rather than a choice between two formats, which is why it needs no flag: whether a word
    is a processor time is a property of the word."""
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 8:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
            started = dt.datetime.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y").astimezone()
        except ValueError:
            continue
        cpu = cpu_seconds(parts[7])
        comm = " ".join(parts[8:]) if cpu is not None else " ".join(parts[7:])
        out[pid] = {"ppid": ppid, "started": started, "cpu": cpu, "comm": comm.strip()}
    return out


def _run(argv: list[str], env: Mapping[str, str] | None) -> str | None:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def processes(*, env: Mapping[str, str] | None = None) -> dict[int, dict]:
    """Every process: {pid: {ppid, started, cpu, comm}}, where `cpu` is the processor seconds it has used
    so far, None for another user's process on macOS. Empty when the processes could not be read; a
    caller that concludes anything from a pid being absent uses `processes_read`."""
    return processes_read(env=env) or {}


def processes_read(*, env: Mapping[str, str] | None = None) -> dict[int, dict] | None:
    """Every process, as `processes`, or None when they could not be read.

    On macOS they come from the kernel (`proclist`) and no program is started, so a loaded machine
    answers too. Elsewhere, and when the kernel gives no list, one `ps` with `env` is asked, and it can
    fail or pass its time limit.

    An unread table and a table without some pid are different answers. A check that asks whether a
    process is still running, or whether a caller descends from it, reads "absent" from an empty
    table, so when the processes cannot be read it has to say it cannot tell rather than no."""
    table = _from_kernel()
    if table is not None:
        return table
    out = _run(["/bin/ps", "-A", "-o", PS_FIELDS], env)
    return None if out is None else parse_ps(out)


def _from_kernel() -> dict[int, dict] | None:
    """`processes_read` with no program started, or None when the kernel gives no list."""
    table = proclist.snapshot()
    if table is None:
        return None
    return {pid: _row(pid, row, words) for pid, (row, words) in table.items()}


def _row(pid: int, row: proclist.Process, words: list[str] | None) -> dict:
    return {"ppid": row.ppid, "started": dt.datetime.fromtimestamp(int(row.started)).astimezone(),
            "cpu": proclist.processor_seconds(pid), "comm": proclist.program(pid, row, words)}


class _Asked(Mapping):
    """The table of `processes_read`, read as far as it is asked for. A lookup reads that one process and keeps it, so
    two questions about one process get one answer. Going through the table, or counting it, reads all of it once.
    `unread` is true once the whole table was wanted and could not be read (`unread` below)."""

    def __init__(self, env: Mapping[str, str] | None) -> None:
        self._env, self._rows, self._whole, self.unread = env, {}, False, False

    def __getitem__(self, pid) -> dict:
        if not self._whole and pid not in self._rows:
            try:
                row = proclist.one(pid) if isinstance(pid, int) and pid >= 0 else None
                self._rows[pid] = row and _row(pid, row, None if row.ended else proclist.arguments(pid))
            except OSError:                     # no answer for this one is not the answer that it does not run
                self._all()
        got = self._rows.get(pid)
        if got is None:
            raise KeyError(pid)
        return got

    def _all(self) -> dict:
        if not self._whole:
            table = processes_read(env=self._env)
            # when nobody could read the whole, what was read one by one still holds, such as a caller's own process
            self._rows = {p: r for p, r in self._rows.items() if r} if table is None else table
            self._whole, self.unread = True, table is None
        return self._rows

    def __iter__(self):
        return iter(self._all())

    def __len__(self) -> int:
        return len(self._all())

    def __bool__(self) -> bool:
        return True                             # it holds this process, and to count the others would read them all


def processes_asked(*, env: Mapping[str, str] | None = None) -> Mapping[int, dict]:
    """`processes` for a caller that mostly looks up a few processes, such as one of them and its parents.

    The whole table holds the command line of every process, and on a Mac with 1,700 of them at 20 times its load
    that took from 4 to 16 seconds, where one process takes less than a millisecond. So each is read when it is asked
    for, and the whole table only for a caller that goes through it. The kernel is believed when it knows this
    process. Otherwise, and off macOS, the answer is `processes`."""
    try:
        me = proclist.one(os.getpid())
    except OSError:
        me = None
    if me is not None and me[:3] == (os.getppid(), os.getpgrp(), os.getuid()):
        return _Asked(env)
    return processes(env=env)


def unread(table: Mapping[int, dict]) -> bool:
    """Whether a table from `processes` or `processes_asked` could not be read, so that a process it does not hold may
    still run. Ask after the look-ups, because `processes_asked` reads only when it is asked for something."""
    return table.unread if isinstance(table, _Asked) else not table


def terminals(pids, *, env: Mapping[str, str] | None = None) -> dict[int, bool] | None:
    """{pid: whether it has a controlling terminal} for those of `pids` that run, or None when that could not be read.

    A process with none, such as one that a script, a scheduler or a service started, runs in no terminal window and
    no tmux pane. On macOS the kernel is asked (`proclist.terminals`) and no program is started. Elsewhere one `ps`
    with `env` is asked."""
    wanted = sorted(set(pids))
    if not wanted:
        return {}
    known = proclist.terminals(wanted)
    if known is not None:
        return known
    try:
        r = subprocess.run(["/bin/ps", "-o", "pid=,tty=", "-p", ",".join(map(str, wanted))],
                           capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # ps exits 1 with nothing said when none of them runs
    if r.returncode != 0 and (r.returncode != 1 or r.stdout.strip() or r.stderr.strip()):
        return None
    # "?" is no terminal on Linux, "??" on macOS
    return {int(w[0]): w[1] not in ("?", "??", "-") for w in map(str.split, r.stdout.splitlines()) if len(w) == 2}


#: the conversation a `claude --resume <id>` process was started for: only a session id, never a title
_RESUME_ID = re.compile(r"(?:^|\s)--resume(?:=|\s+)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\s|$)")


def resume_ids(pids, *, env: Mapping[str, str] | None = None) -> dict[int, str] | None:
    """{pid: session id} for the given processes that were started as `claude --resume <session id>`, in
    one ps call. A process started fresh, or resumed by title, is left out. None when ps could not be
    read, which is not the same answer as "none of them was resumed".

    It says which conversation the process was STARTED for. Claude Code can later fork a running
    conversation into a new session id inside the same process, and the command line keeps the old
    one, so a caller that knows of a newer claim on the process should prefer that claim."""
    lines = _command_lines(pids, env=env)
    if lines is None:
        return None
    return {pid: m.group(1) for pid, args in lines.items() if (m := _RESUME_ID.search(args))}


#: a session forked from another carries its PARENT's conversation on its command line, as
#: `claude --resume <id> --fork-session`, so that id names a conversation it does not own
_FORKED = re.compile(r"(?:^|\s)--fork-session(?:[=\s]|$)")


def owned_conversations(pids, *, env=None) -> dict[int, str] | None:
    """{pid: the conversation this process OWNS} for the given processes, in one ps call. None when
    ps could not be read, which is not the same answer as "none of them owns one".

    ⛔ A FORK IS LEFT OUT, which is the whole difference from `resume_ids`. A session started as
    `claude --resume <id> --fork-session` carries its parent's id, so a caller that treated that id
    as the fork's own would give a fork and its parent one identity, and anything keyed on it would
    be shared between two sessions that are not the same. Use this wherever the id stands for WHOSE
    something is, and `resume_ids` only when the question really is which conversation a process was
    started for."""
    lines = _command_lines(pids, env=env)
    if lines is None:
        return None
    return {pid: m.group(1) for pid, args in lines.items()
            if (m := _RESUME_ID.search(args)) and not _FORKED.search(args)}


def _command_lines(pids, *, env=None) -> dict[int, str] | None:
    """{pid: command line} for the given processes, from the kernel on macOS and else in one ps call. None
    when they could not be read, which is not the same answer as "none of them runs"."""
    wanted = sorted({int(p) for p in pids})
    if not wanted:
        return {}
    lines = proclist.command_lines(wanted)
    if lines is not None:
        return lines
    argv = ["/bin/ps", "-o", "pid=,args=", "-p", ",".join(map(str, wanted))]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # ps exits 1 with no output at all when none of the pids runs: that is an answer, not a failure
    if r.returncode == 1 and not r.stdout.strip() and not r.stderr.strip():
        return {}
    if r.returncode != 0:
        return None
    out = {}
    for line in r.stdout.splitlines():
        head, _, args = line.strip().partition(" ")
        if head.isdigit():
            out[int(head)] = args
    return out


def descendants(pid: int, procs: dict[int, dict]) -> set[int]:
    """Every process started under `pid`, at any depth (`procs` is `processes()`). Used to find what
    a chat made: a window belongs to a chat when the process that owns it descends from the chat's
    claude process (a Playwright browser, an app a command started)."""
    kids: dict[int, list[int]] = {}
    for p, v in procs.items():
        kids.setdefault(v.get("ppid"), []).append(p)
    out: set[int] = set()
    todo = list(kids.get(pid, []))
    while todo:
        p = todo.pop()
        if p in out:
            continue
        out.add(p)
        todo.extend(kids.get(p, []))
    return out


def is_claude(proc: dict | None) -> bool:
    return bool(proc) and Path(proc["comm"]).name == "claude"


def running_version(pid: int, *, env: Mapping[str, str] | None = None) -> str | None:
    """The version a claude process runs: the binary it was started from. The kernel says which one, and lsof is
    started only where it does not, for example off macOS or for a binary that was deleted since. One lsof takes a
    second or more on a loaded machine, so a caller that asks about every open session waited a minute for them."""
    binary = proclist.path(pid)
    if binary is not None:
        return version_of_binary(binary)
    out = _run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "txt", "-Fn"], env) or ""
    for line in out.splitlines():
        v = version_of_binary(line[1:] if line.startswith("n") else line)
        if v:
            return v
    return None


def installed_version(binary: os.PathLike | str = CLAUDE_BIN) -> str | None:
    """The version `claude` starts now: where the launcher symlink points."""
    try:
        return version_of_binary(os.path.realpath(binary))
    except OSError:
        return None


def snapshot() -> dict[str, str | None]:
    """The installed version and a fingerprint of each thing a new chat loads at start."""
    return {
        "claude_version": installed_version(),
        "settings_digest": settings_digest(SETTINGS),
        "mcp_servers_digest": digest_json(CLAUDE_JSON, "mcpServers"),
        "login_digest": login_digest(CLAUDE_JSON),
        "plugins_digest": digest_json(PLUGINS),
        "instructions_digest": digest_files(instruction_files(GLOBAL_MD)),
    }


# ---------------------------------------------------------------- writing the configuration

class ConfigChanged(RuntimeError):
    """The file kept changing under each try, and nothing was written."""


def update_json(path: os.PathLike | str, change: Callable[[dict], "dict | None"], *,
                backup: os.PathLike | str | None = None, tries: int = 3) -> dict:
    """Rewrite a JSON object file that other programs also rewrite, without losing their writes.
    `change` gets a copy of the parsed object and returns the object to write, or None to leave the
    file as it is. Returns {"changed", "backup", "mtime_ns"}.

    ⚠️ RUNNING CLAUDE CODE PROCESSES REWRITE `~/.claude.json` EVERY MINUTE OR TWO. So the file is read
    whole, `change` builds the new object from what was read, the result is written to a temporary
    file beside it, and only while the file still holds the bytes that were read is the temporary
    file renamed over it (one atomic step, keeping the original's mode). A file that changed in
    between is read again and `change` called again, `tries` times, then ConfigChanged is raised with
    nothing written. An object `change` leaves equal is not written at all.

    `backup`, when given, receives the exact bytes the write replaced, with the file's mode. A
    missing file, or one that is not a JSON object, raises ValueError."""
    path = Path(path)
    backed_up = None
    for _ in range(max(1, tries)):
        try:
            raw = path.read_bytes()
        except OSError as e:
            raise ValueError(f"{path} cannot be read: {e.strerror or type(e).__name__}") from None
        try:
            data = json.loads(raw)
        except ValueError:
            raise ValueError(f"{path} is not JSON") from None
        if not isinstance(data, dict):
            raise ValueError(f"{path} does not hold a JSON object")
        new = change(copy.deepcopy(data))
        if new is None or new == data:
            return {"changed": False, "backup": backed_up, "mtime_ns": path.stat().st_mtime_ns}
        text = json.dumps(new, indent=2) + ("\n" if raw.endswith(b"\n") else "")
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, path.stat().st_mode & 0o7777)
            if path.read_bytes() != raw:
                os.unlink(tmp)
                continue            # another program wrote meanwhile: start from what it wrote
            if backup is not None:  # the bytes this write replaces, exactly
                Path(backup).write_bytes(raw)
                os.chmod(backup, path.stat().st_mode & 0o7777)
                backed_up = str(backup)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return {"changed": True, "backup": backed_up, "mtime_ns": path.stat().st_mtime_ns}
    raise ConfigChanged(f"{path} changed under each of {tries} tries; nothing was written")
