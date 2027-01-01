"""Bring an open Claude Code chat up to date: is it safe to touch, and how to restart it in place.

An open chat keeps the Claude Code version, settings and instructions it started with. Bringing it
up to date means typing into it or restarting it, and both are only safe when it is idle and
nobody is typing into it. These are the checks and the mechanics, learned on a machine with a
dozen chats open at once.

- Never while the chat is working. A restart in the middle of a turn throws the turn away, and a
  background command the chat started dies with its process. `idle()` decides from what a chat
  already produces: the transcript, the process's children (a command or background task is a
  shell under `claude`), and, when the caller has one, the time its last turn ended.
- Never over a half-written message. A chat at its prompt reads as idle while a person types into
  it, and a paste would join their draft and send both. `may_be_typing` and `empty_prompt` check.
- Never /exit. A pasted /exit can open Claude Code's own exit dialog and leave a choice on screen
  that belongs to the person. `restart_iterm`, `restart_tmux` and `restart_into_tmux` send SIGTERM;
  the conversation is on disk already.
- Never a new window. A tmux chat restarts inside its own pane, and a chat moves from an iTerm2 tab
  into tmux inside that same tab.
- The permission mode does not survive a resume. It is read from the footer before the restart
  and passed back with --permission-mode.
"""
from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple

from . import chat as _chat
from . import config as _config
from . import frame as _frame
from . import inject as _inject
from . import kept_rules
from . import waiting as _waiting

SHELLS = {"zsh", "bash", "sh", "fish"}
#: after its last turn ended, a chat must have been quiet this long before it is touched
QUIET_S = 30
#: a chat with no recorded end of turn must be quiet this long
QUIET_UNHOOKED_S = 600
#: someone may be typing when the terminal is in front and they touched the Mac this recently
TYPING_WINDOW_S = 120
#: a background agent whose file was written this recently is still working
AGENT_QUIET_S = 120
#: a workflow with no final state whose journal was written this recently is still running
WORKFLOW_QUIET_S = 1800
from . import paths as _paths
from . import proclist
from .paths import PROJECTS  # noqa: E402
from .transcript import lines_from_end as _lines_from_end  # noqa: E402


def shell_children(pid: int, procs: dict[int, dict]) -> list[int]:
    """The shells a claude process has started: a command or a background task it is running."""
    return [p for p, v in procs.items()
            if v["ppid"] == pid and Path(v["comm"]).name.lstrip("-") in SHELLS]


#: what may run after a wait loop for the shell to be only a wait: commands that read and print
READ_ONLY = frozenset({"tail", "cat", "head", "grep", "echo", "printf", "ls", "wc", "date", "sort",
                       "uniq", "cut", "sed", "awk", "jq", "[", "test", "true", "false"})
#: `gh` subcommands that only read: a report after a wait often asks GitHub for a pull request's state
GH_READS = frozenset({("pr", "view"), ("pr", "checks"), ("pr", "list"), ("pr", "status"),
                      ("run", "view"), ("run", "list"), ("issue", "view"), ("issue", "list")})
#: shell words that open or close a loop or a branch; what follows them on the line is a command
_KEYWORDS = frozenset({"if", "do", "done", "then", "else", "fi", "{", "}"})
#: a shell variable set to a value, alone on its command: `L=$(ls -t x | head -1)`
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_EVAL = re.compile(r"\beval '(?P<cmd>.*)' < /dev/null", re.S)
_LOOP = re.compile(r"^\s*(?:until|while)\s+.+?;\s*do\s+sleep\s+[\d.]+\s*;\s*done\b(?P<after>.*)$", re.S)
_PROXY = re.compile(r"^rtk\s+proxy\s+(?:bash|sh|zsh)\s+-c\s+(?P<inner>.*)$", re.S)


def is_waiter(command: str) -> bool:
    """Pure. Whether a background shell only waits: a loop whose body is `sleep N` (``until <test>;
    do sleep 60; done``), followed by nothing or only commands that read and print (READ_ONLY,
    also inside ``rtk proxy bash -c '...'``), with no redirection that writes. Claude Code wraps
    each command as ``eval '<command>' < /dev/null`` in a shell; the wrapper is looked through.

    Such a shell loses nothing when its chat restarts: the next instance is told which background
    commands did not finish and starts again the ones it still needs. A wait followed by a command
    that acts (``... done && deploy``) is not a waiter, and neither is any other command."""
    m = _EVAL.search(command or "")
    inner = (m.group("cmd") if m else (command or "")).replace("'\"'\"'", "'")
    loop = _LOOP.match(inner)
    if not loop:
        return False
    return _only_reads(loop.group("after"))


def _only_reads(text: str) -> bool:
    """Every command in `text` (split by shell rules, so a quoted `|` stays inside its argument) is
    one that reads and prints, `rtk proxy bash -c '<commands>'` is looked into, and nothing writes
    a file with `>`. A `for NAME in ...` loop, its `do`/`done`, and `if`'s `then`/`else`/`fi` are
    shell words around commands, and the commands inside them are checked. Every `$( ... )` is
    checked too, wherever it stands (an `echo "$(rm x)"` is not only an echo), and a backtick is
    refused."""
    if "`" in text:
        return False
    for inner in _substitutions(text):
        if inner is None or not _only_reads(inner):
            return False
    for inner in _substitutions(text):
        # checked above; a `|` or `;` inside one must not split the command around it
        text = text.replace(f"$({inner})", "SUBSTITUTION", 1)
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return False                    # unbalanced quotes: not a shape we can vouch for
    commands, cur = [], []
    for t in tokens:
        if t and set(t) <= set(";&|"):
            commands.append(cur)
            cur = []
        else:
            cur.append(t)
    commands.append(cur)
    for cmd in commands:
        while cmd and (cmd[0] in _KEYWORDS or _ASSIGN.match(cmd[0])):
            cmd = cmd[1:]               # an assignment's value is a substitution, checked above
        while cmd and cmd[-1] == "}":
            cmd = cmd[:-1]
        if not cmd:
            continue
        if cmd[0] == "for":
            if len(cmd) < 3 or cmd[2] != "in" or not re.fullmatch(r"[A-Za-z_]\w*", cmd[1]):
                return False            # not the plain `for NAME in WORDS` shape
            continue
        for i, t in enumerate(cmd):
            if t and set(t) <= set("<>&") and ">" in t and (cmd[i + 1:i + 2] != ["/dev/null"]):
                return False            # a redirection that writes a file (not /dev/null)
        if cmd[:2] == ["rtk", "proxy"] and len(cmd) >= 5 and cmd[3] == "-c":
            if not _only_reads(cmd[4]):
                return False
            continue
        if cmd[0] == "gh" and tuple(cmd[1:3]) in GH_READS:
            continue
        if cmd[0] not in READ_ONLY:
            return False
    return True


def _substitutions(text: str) -> list[str | None]:
    """The contents of each `$( ... )` in `text`, outermost first, or None for one left open."""
    out: list[str | None] = []
    i = 0
    while True:
        start = text.find("$(", i)
        if start < 0:
            return out
        depth, j = 1, start + 2
        while j < len(text) and depth:
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
            j += 1
        if depth:
            out.append(None)
            return out
        out.append(text[start + 2:j - 1])
        i = j


def waiting_shells(shells: list[int], procs: dict[int, dict], commands: Mapping[int, str]) -> list[int]:
    """The shells among `shells` that are only waiting right now: a waiter (`is_waiter`) whose
    children are all `sleep`, so it is between two looks and not running what follows the loop."""
    out = []
    for s in shells:
        kids = [v for v in procs.values() if v["ppid"] == s]
        if is_waiter(commands.get(s, "")) and kids and all(Path(k["comm"]).name == "sleep" for k in kids):
            out.append(s)
    return out


#: how Claude Code starts a helper of its own (it runs git this way): a shell that runs the program and ends it
#: when Claude Code's end of its standard input closes. A command the chat runs is `<shell> -c source <snapshot>
#: ... eval '<command>'`, never this, so this shape is never a command the chat started
CLAUDE_CODE_HELPER = ('/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & stopper=$!; '
                      'wait $watcher; kill $stopper ')


def own_helpers(shells: list[int], commands: Mapping[int, str]) -> list[int]:
    """The shells among `shells` that Claude Code started for itself (`CLAUDE_CODE_HELPER`), not the chat.

    Claude Code keeps one under every chat (a git it runs), so counting it as the chat's command made every
    chat with one look as if it were running a command, and named it as a background command the chat had
    forgotten. A shell whose command line is unknown is not one of these."""
    return [s for s in shells if commands.get(s, "").startswith(CLAUDE_CODE_HELPER)]


def command_lines(pids: list[int], *, run=subprocess.run,
                  env: Mapping[str, str] | None = None) -> dict[int, str]:
    """{pid: its full command line} for the given processes, from the kernel on macOS (`proclist`, no
    program started) and else from one `ps`. `env` is the environment ps runs with, for callers that build
    their child environment themselves, and a caller that gives its own `run` always gets the ps.

    A pid missing from the answer is unknown, and every caller reads it that way (`.get(pid)`). So
    when ps cannot be read at all (it could not start, or a loaded machine kept it past its limit),
    the answer is empty, every pid unknown, rather than an exception that ends the caller's whole
    pass over all its other readings."""
    if not pids:
        return {}
    lines = proclist.command_lines(pids) if run is subprocess.run else None
    if lines is not None:
        return {pid: line.strip() for pid, line in lines.items()}
    try:
        r = run(["/bin/ps", "-o", "pid=,command=", "-p", ",".join(str(p) for p in pids)],
                capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for line in (getattr(r, "stdout", "") or "").splitlines():
        head, _, rest = line.strip().partition(" ")
        if head.isdigit():
            out[int(head)] = rest.strip()
    return out


def shown_command(line: str, limit: int = 120) -> str:
    """What a chat's shell runs, from its full command line, shortened to `limit` characters.
    Claude Code wraps each command as `zsh -c source <snapshot> ... && eval '<command>' < /dev/null
    && pwd -P >| <file>`, so the command is the quoted text after `eval`."""
    at = line.find("eval '")
    if at >= 0:
        rest = line[at + 6:]
        end = rest.rfind("' < /dev/null")
        line = (rest[:end] if end >= 0 else rest).replace("'\"'\"'", "'")
    line = " ".join(line.split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def forgotten_shells(pid: int, procs: dict[int, dict], screen: str | None, now: dt.datetime, *,
                     older_than_s: float = 3600,
                     commands: Mapping[int, str] | None = None) -> list[dict]:
    """The commands a chat left running in the background and is not waiting for: Claude's empty
    prompt is on its screen, and a shell under it (not one that only waits, `waiting_shells`) has
    run for `older_than_s` or more. Each is {"pid", "age_s", "command"}, oldest first.

    Such a shell keeps `idle` saying "it is running a command" for as long as it runs, and a
    general request to finish background work did not get one stopped: the chat cannot tell which
    of its tasks is meant. Naming the process and its command lets it stop that one."""
    if not empty_prompt(screen)[0]:
        return []
    shells = shell_children(pid, procs)
    if commands is None:
        commands = command_lines(shells)
    out = []
    helpers = own_helpers(shells, commands)
    for s in shells:
        # a shell whose command line could not be read is not known to be forgotten: it may be Claude
        # Code's own helper (own_helpers can only tell from the line), and one that exited between the
        # listing and ps is gone anyway
        if s not in commands:
            continue
        if s in helpers or s in waiting_shells(shells, procs, commands):
            continue
        started = procs[s].get("started")
        if started is None:
            continue
        age = (now - started).total_seconds()
        if age >= older_than_s:
            out.append({"pid": s, "age_s": int(age), "command": shown_command(commands.get(s, ""))})
    return sorted(out, key=lambda f: -f["age_s"])


def docker_clients(pid: int, procs: dict[int, dict]) -> list[int]:
    """The `docker` client processes under a chat's process, at any depth (`procs` is
    `config.processes()`): the MCP servers a chat runs as `docker run -i --rm <image>`."""
    return sorted(p for p in _config.descendants(pid, procs) if (procs.get(p) or {}).get("comm") == "docker")


def end_chat_process(pid: int, procs: dict[int, dict] | None = None,
                     kill: Callable[[int, int], None] | None = None) -> list[int]:
    """SIGTERM a chat's process, and first the docker clients under it. A docker client that gets
    SIGTERM passes it to its container, which exits and is removed by its own --rm; a client that
    dies with its parent leaves the container running, and nine such containers were found holding
    memory for months. Returns the client pids that were signalled. Raises what os.kill raises for
    the chat's own pid (ProcessLookupError when it is gone)."""
    k = kill if kill is not None else os.kill          # read at the call, so a test's os.kill is the one used
    try:
        table = procs if procs is not None else _config.processes()
    except (OSError, subprocess.SubprocessError):
        table = {}
    clients = docker_clients(pid, table)
    for c in clients:
        try:
            k(c, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    k(pid, signal.SIGTERM)
    return clients


def stop_shell(pid: int, procs: dict[int, dict], *, started: dt.datetime, parent: int | None = None,
               grace_s: float = 5.0, kill: Callable[[int, int], None] = os.kill,
               sleep: Callable[[float], None] = time.sleep,
               refresh: Callable[[], dict[int, dict]] | None = None) -> tuple[bool, str]:
    """Stop one background shell a session left running (`forgotten_shells`), with every process
    under it, only while `pid` still names that same process: its start time must be `started`, and
    its parent `parent` when given (the session's process). A pid that another program took since is
    never touched. SIGTERM goes to the processes under it first, then to the shell; what still runs
    after `grace_s` gets SIGKILL. `procs` is `config.processes()`, and `refresh` reads it again
    (the same by default). Returns (the shell is gone, what was done)."""
    p = procs.get(pid)
    if p is None:
        return True, f"pid {pid} had already ended; nothing was stopped"
    if p.get("started") != started:
        return False, (f"pid {pid} is now another process (started {p.get('started')}, not {started}); "
                       "nothing was stopped")
    if parent is not None and p.get("ppid") != parent:
        return False, f"pid {pid} is no longer under process {parent}; nothing was stopped"
    under = _config.descendants(pid, procs)
    victims = sorted(under) + [pid]
    for v in victims:
        try:
            kill(v, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    sleep(grace_s)
    now = (refresh or _config.processes)()
    left = [v for v in victims if v in now and now[v].get("started") == (procs.get(v) or {}).get("started")]
    for v in left:
        try:
            kill(v, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    forced = f", {len(left)} of them only with SIGKILL" if left else ""
    return True, f"stopped pid {pid} and {len(under)} process(es) under it{forced}"


def _took(d: dt.timedelta) -> str:
    m = max(0, int(d.total_seconds() // 60))
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def idle(pid: int, procs: dict[int, dict], transcript_at: dt.datetime | None,
         turn_ended_at: dt.datetime | None, now: dt.datetime,
         prompt_on_screen: bool | None = None, *, quiet_s: float = QUIET_S,
         quiet_unhooked_s: float = QUIET_UNHOOKED_S,
         commands: Mapping[int, str] | None = None, background_ok: bool = False) -> tuple[bool, str]:
    """(is the chat idle, why). Every "no" says what it is waiting for.

    `procs` is `config.processes()`, `transcript_at` is `last_activity(...)`, `turn_ended_at`
    is when a Stop hook last fired for it (None when the caller has no such hook), and
    `prompt_on_screen` whether Claude's empty prompt is on its screen (`empty_prompt`), None when
    the caller did not look. `commands` holds the full command line of the chat's shells
    (`command_lines`); with it, a shell that only waits (`waiting_shells`) does not count as a
    running command, because a restart loses nothing of it.

    `background_ok` is for a caller that only types a slash command at the prompt, which stops
    nothing: a shell then holds the chat only while its turn runs. A command the turn started in
    the foreground exists only until the turn ends, and one started in the background outlives
    the turn's recorded end, so with a recorded end and the quiet after it, the shells left are
    background ones. With no recorded end they still hold it, since nothing tells the two apart."""
    shells = shell_children(pid, procs)
    if commands is not None:
        skip = set(waiting_shells(shells, procs, commands)) | set(own_helpers(shells, commands))
        shells = [s for s in shells if s not in skip]
    if shells and background_ok and turn_ended_at is not None and transcript_at is not None \
            and turn_ended_at >= transcript_at - dt.timedelta(seconds=5) \
            and (now - transcript_at).total_seconds() >= quiet_s:
        return True, f"its turn ended, and only commands it left running in the background run ({len(shells)})"
    if shells:
        oldest = min(shells, key=lambda p: procs[p].get("started") or now)
        started = procs[oldest].get("started")
        if started is None:
            return False, "it is running a command"
        return False, f"it is running a command (pid {oldest}, for {_took(now - started)})"
    if transcript_at is None:
        return False, "its transcript was not found, so whether it is working is unknown"
    quiet = (now - transcript_at).total_seconds()
    if turn_ended_at is None:
        # no end of turn to go by: only a long silence, and the prompt when it is visible
        if quiet < quiet_unhooked_s:
            return False, f"it has no finished turn on record and wrote {int(quiet)}s ago"
        if prompt_on_screen is False:
            return False, "Claude's prompt is not on its screen"
        return True, f"quiet for {int(quiet_unhooked_s // 60)} minutes with no command running"
    if turn_ended_at < transcript_at - dt.timedelta(seconds=5):
        # ⚠ A TURN THAT ENDS IN AN API ERROR FIRES NO STOP HOOK (portal-local-gguf, 2026-10-11).
        # Its writes are newer than the last recorded end of turn, so without this the chat read as
        # working for ever. The same rule as a chat with no end on record: a long silence, and
        # Claude's empty prompt on its screen. Unknown screen stays "working".
        if quiet >= quiet_unhooked_s and prompt_on_screen is True:
            return True, (f"its last turn ended without a recorded end (an error), it has been "
                          f"quiet {int(quiet // 60)} minutes and its prompt is empty")
        return False, "it has written since its last turn ended, so it is working"
    if quiet < quiet_s:
        return False, f"its turn ended {int(quiet)}s ago"
    return True, "its turn ended and nothing is running"


def may_be_typing(seconds_since_input: float | None, front_app: str | None, *,
                  terminal: str = "iTerm2", window_s: float = TYPING_WINDOW_S) -> bool:
    """Someone may be typing into a chat: the terminal is in front and the Mac was touched in the
    last two minutes. Unknown means they may be. A phone (Remote Control) keeps its draft on the
    phone, so this is about the Mac's own keyboard."""
    if seconds_since_input is None or front_app is None:
        return True
    return front_app == terminal and seconds_since_input < window_s


#: the footer Claude Code shows for each permission mode, and the --permission-mode that brings it back
MODES = (("bypass permissions on", "bypassPermissions"), ("accept edits on", "acceptEdits"),
         ("plan mode on", "plan"), ("auto mode on", "auto"), ("don't ask on", "dontAsk"))


def permission_mode(screen: str | None) -> str | None:
    """The permission mode the chat is in, from its footer; None when it shows none (the default).
    A resume does not keep a mode switched inside the session, so read it before restarting."""
    low = (screen or "").lower()
    for footer, mode in MODES:
        if footer in low:
            return mode
    return None


#: the flags a restart carries over, and whether each takes a value. Nothing else is kept.
#: Not the rest of the command line: `ps` prints arguments without their quoting, so a chat
#: started with a first prompt reads back as loose words, and the first of them would reach the
#: resumed chat as a new message.
KEEP_FLAGS = {"--allow-dangerously-skip-permissions": False, "--dangerously-skip-permissions": False,
              "-n": True, "--name": True, "--remote-control": True, "--model": True,
              "--add-dir": True, "--effort": True, "--settings": True,
              "--strict-mcp-config": False, "--mcp-config": True,
              kept_rules.FILE_FLAG: True, kept_rules.SHARE_FLAG: False}
#: the two flags that give a chat its own MCP servers: only the servers in one file
MCP_FLAGS = ("--strict-mcp-config", "--mcp-config")


def remote_control_of(path: Path | None) -> bool:
    """Whether the conversation had Remote Control on: its newest `bridge_status` record says
    "/remote-control is active".

    ⛔ A RESTART DROPPED REMOTE CONTROL THAT WAS SWITCHED ON INSIDE THE CHAT (2026-10-11). A chat
    started without --remote-control and given /remote-control later came back from a restart
    without it, because the resume only repeats the start flags, and it dropped out of the session list in the Claude app.
    Claude Code writes the state into the transcript, so the restart reads it there."""
    if path is None:
        return False
    try:
        # newest first: a long transcript is not read whole for its last record of this kind
        for line in _lines_from_end(Path(path)):
            if '"bridge_status"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("type") == "system" and d.get("subtype") == "bridge_status":
                return "is active" in str(d.get("content") or "")
    except OSError:
        return False
    return False


#: the states `remote_control_state` reads from a transcript's own system records
REMOTE_CONTROL_STATES = ("active", "off", "disconnected", "unavailable")
#: how far back a transcript is read for its newest Remote Control record; a session whose newest
#: record is older than that reads as unknown rather than costing a read of the whole file
REMOTE_CONTROL_SCAN = 64 << 20
#: what `remote_control_state` answers when it was given `since_byte` and nothing after it says otherwise
UNCHANGED = "unchanged"


def line_end(path: Path) -> int | None:
    """The offset just after the file's last complete line, 0 when it has none, None when the file cannot be
    read. It marks where a read of the file ended: everything written later starts at or after it."""
    try:
        with open(path, "rb") as f:
            end = f.seek(0, os.SEEK_END)
            while end > 0:
                start = max(0, end - (1 << 16))
                f.seek(start)
                found = f.read(end - start).rfind(b"\n")
                if found >= 0:
                    return start + found + 1
                end = start
    except OSError:
        return None
    return 0


def _starts_a_line(path: Path, offset: int) -> bool:
    """Whether `offset` is still where a line starts in this file, which a mark from `line_end` is until the
    file is written anew."""
    if offset == 0:
        return True
    with open(path, "rb") as f:
        if offset > f.seek(0, os.SEEK_END):
            return False
        f.seek(offset - 1)
        return f.read(1) == b"\n"


def remote_control_state(path: Path | None, limit: int = REMOTE_CONTROL_SCAN,
                         since_byte: int | None = None) -> str | None:
    """What the conversation's newest system record says about Remote Control: "active" (the bridge
    started), "off" (switched off in the session), "disconnected" (lost, which happens when the
    login stops working), "unavailable" (/remote-control was refused because the session runs
    without a claude.ai account, for example on a local model), or None when the last `limit` bytes
    hold no such record.

    Only system records count. Claude Code writes each change as one: a `bridge_status` record when
    the bridge starts or is switched off, an `informational` record when it is lost, and the answer
    to /remote-control as a `local_command` record. The same words also appear in the text of a
    conversation that discusses them and in the output of a command that searched for them, and a
    reader that counted those would read a session's own grep as its state.

    A caller that reads the state again and again gives `since_byte`, the `line_end` of the file at a
    read of this same running session whose answer it kept. Only what was written after it is then read,
    and `UNCHANGED` ("unchanged") says that nothing there changes the answer. Without it, a long session
    answers None once more than `limit` bytes follow its last such record, although nothing changed, and
    every read costs all of them. A mark that no longer fits the file (it was written anew) is read as if
    none were given. When more than `limit` bytes follow the mark and the last `limit` of them hold no
    record, the answer is None. The mark is a byte and not a time because the records of a transcript do
    not always stand in the order of their times."""
    if path is None:
        return None
    try:
        nothing, edges = None, {"limit": limit}
        if since_byte is not None and _starts_a_line(Path(path), since_byte):
            if os.path.getsize(path) - since_byte <= limit:
                # from the newline before the mark, so the first line after it is read whole
                nothing, edges = UNCHANGED, {"floor_at": max(0, since_byte - 1)}
        for line in _lines_from_end(Path(path), **edges):
            if "emote" not in line or '"system"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") != "system":
                continue
            content = str(d.get("content") or "")
            if "/remote-control is active" in content:
                return "active"
            if "Remote Control disconnected" in content:
                return "disconnected"
            if "requires a claude.ai subscription" in content:
                return "unavailable"
            if d.get("subtype") == "bridge_status" and "off" in content.lower():
                return "off"
    except OSError:
        return None
    return nothing


def model_of(path: Path | None) -> tuple[str | None, str | None]:
    """The model and the effort level the conversation's newest turn ran on, each None when the
    transcript does not say.

    A restart repeats the flags the chat was started with, so a model or effort chosen inside the
    chat (`/model`, `/effort`) was lost and the chat came back on the default. Claude Code writes
    both on every assistant record, so the restart reads the newest one. The model is
    `requestedModel`, the exact value the chat asked for (a context suffix such as "[1m]"
    included), or `message.model` from versions that do not write it. Turns of a subagent
    (`isSidechain`) and synthetic messages are skipped. A model chosen after the chat's last answer
    is not in the transcript yet, so it is not seen."""
    if path is None:
        return None, None
    try:
        for line in _lines_from_end(Path(path)):
            if '"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") != "assistant" or d.get("isSidechain"):
                continue
            model = d.get("requestedModel") or (d.get("message") or {}).get("model")
            if not model or model.startswith("<"):
                continue
            return model, d.get("effort") or None
    except OSError:
        pass
    return None, None


#: what /model prints when it put the session on another model, as the first words of a command's own output. The name
#: that follows stands in backticks, in older versions in bold
_MODEL_SAID = re.compile(r"^<local-command-stdout>\s*Set model to (.+?)(?: and saved| for this session| \(| with |</local-|$)", re.S)
_STYLED = re.compile(r"\x1b\[[0-9;]*m|`")
#: how many answers older than `since` in a row end `model_now`'s reading, as records do not always stand in time order
_OLDER_IN_A_ROW = 200


class ModelNow(NamedTuple):
    """`model_now`'s answer. `model` is the model the session is on, from its newest answer or a `/model` after it.
    `typed` is what the newest `/model` put it on, in Claude Code's words ("Sonnet 5.6"), and `typed_at` when. Each is
    None when the transcript does not say. `accounts.same_model` compares either with a model's id."""
    model: str | None = None
    typed: str | None = None
    typed_at: dt.datetime | None = None


def model_now(path: Path | None, since: dt.datetime | None = None) -> ModelNow:
    """The model a session is on now, and the newest `/model` that set one.

    `model_of` reads the last answer alone, so right after a switch it still names the model before it, and a program
    that switches sessions by it would switch the same one again at every look. `typed_at` tells a model that was
    chosen in the session from one its start gave it. `since`, such as the start of the session's process, leaves out what
    is older, since a restart can start the session on another model. A subagent's records (`isSidechain`) are skipped."""
    if path is None:
        return ModelNow()
    model, older = None, 0
    try:
        for line in _lines_from_end(Path(path)):
            if '"assistant"' not in line and "Set model to" not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            try:
                at = dt.datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00"))
            except ValueError:
                at = None
            if since is not None:
                if at is None:
                    continue
                if at < since:
                    older += 1
                    if older >= _OLDER_IN_A_ROW:
                        break
                    continue
                older = 0
            if d.get("isSidechain"):
                continue
            message = d.get("message") or {}
            if d.get("type") == "assistant" and model is None:
                name = d.get("requestedModel") or message.get("model")
                model = name if name and not name.startswith("<") else None
            elif d.get("type") == "user" and isinstance(message.get("content"), str):
                said = _MODEL_SAID.match(_STYLED.sub("", message["content"]))
                if said:
                    return ModelNow(model or said.group(1).strip(), said.group(1).strip(), at)
    except OSError:
        pass
    return ModelNow(model)


#: what /effort prints when it set a level, as the first words of a command's own output
_EFFORT_SAID = re.compile(r"^<local-command-stdout>\s*Set effort level to (\w+)")


class EffortNow(NamedTuple):
    """`effort_now`'s answer. `effort` is the level the session is on, from its newest answer or an `/effort` after it.
    `was` is the level of the answers before those that share it. `typed` is what the newest `/effort` between two turns
    set, and `typed_at` when. Each is None when the transcript does not say, and of `was` and `typed` only the nearer
    one is read."""
    effort: str | None = None
    was: str | None = None
    typed: str | None = None
    typed_at: dt.datetime | None = None


def effort_now(path: Path | None, since: dt.datetime | None = None) -> EffortNow:
    """The effort level a session is on now, and the last change of it.

    An `/effort` typed in the middle of a turn leaves no line in the transcript and counts from the next turn on, so
    there only a change between two answers (`was`) shows it. Reading stops at the first change it finds going back, or
    at `since`. A subagent's records are skipped, since it can run at a level of its own."""
    if path is None:
        return EffortNow()
    effort, older = None, 0
    try:
        for line in _lines_from_end(Path(path)):
            if '"assistant"' not in line and "Set effort level to" not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain"):
                continue
            try:
                at = dt.datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00"))
            except ValueError:
                at = None
            if since is not None:
                if at is None:
                    continue
                if at < since:
                    older += 1
                    if older >= _OLDER_IN_A_ROW:
                        break
                    continue
                older = 0
            content = (d.get("message") or {}).get("content")
            if d.get("type") == "assistant" and d.get("effort"):
                if effort is None:
                    effort = d["effort"]
                elif d["effort"] != effort:
                    return EffortNow(effort, d["effort"])
            elif d.get("type") == "user" and isinstance(content, str):
                said = _EFFORT_SAID.match(_STYLED.sub("", content))
                if said:
                    return EffortNow(effort or said.group(1).lower(), None, said.group(1).lower(), at)
    except OSError:
        pass
    return EffortNow(effort)


#: what the /effort command prints when it turns ultracode on or off
_ULTRACODE_SAID = re.compile(r"\bUltracode (on|off)\b")


def ultracode_of(path: Path | None) -> bool | None:
    """Whether ultracode was on, as the conversation last said: True or False from its newest record
    of it, None when it never said.

    Ultracode (standing workflow orchestration, at any effort level) lasts for the session only:
    `/effort ultracode on`, or the toggle in the /effort picker, turns it on, and a resumed chat came
    back with it off. Claude Code marks it in the transcript with an `ultra_effort_enter` attachment
    on each turn it is on and `ultra_effort_exit` when it goes off, and /effort prints "Ultracode on"
    or "Ultracode off" when it changes, before the next turn. A subagent's records (`isSidechain`)
    are skipped."""
    if path is None:
        return None
    try:
        for line in _lines_from_end(Path(path)):
            if "ultra_effort_" not in line and "Ultracode o" not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain"):
                continue
            a = d.get("attachment")
            if isinstance(a, dict) and a.get("type") in ("ultra_effort_enter", "ultra_effort_exit"):
                return a["type"] == "ultra_effort_enter"
            content = (d.get("message") or {}).get("content") if d.get("type") == "user" else None
            if isinstance(content, str) and "<local-command-stdout>" in content:
                said = _ULTRACODE_SAID.search(content)
                if said:
                    return said.group(1) == "on"
    except OSError:
        pass
    return None


def title_of(path: Path | None) -> str | None:
    """The chat's own title (`/rename` or `-n`): its newest `custom-title` record, read from the end,
    so a long transcript is not read whole (one of 1.8 GB took two seconds)."""
    if path is None:
        return None
    try:
        for line in _lines_from_end(Path(path)):
            if '"custom-title"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("customTitle"):
                return d["customTitle"]
    except OSError:
        return None
    return None


def background_agent(chat_id: str, now: float | None = None, projects: Path = PROJECTS,
                     quiet_s: float = AGENT_QUIET_S,
                     workflow_quiet_s: float = WORKFLOW_QUIET_S) -> str | None:
    """The name of a background agent or workflow this chat started that is still working, or None.

    ⛔ A BACKGROUND AGENT IS NOT A SHELL. It runs inside the chat's own Claude process and writes to
    <transcript folder>/<chat id>/subagents/, not to the chat's transcript, so a chat whose turn had
    ended read as idle while its agent worked, and a restart would have ended the agent with the
    process. A subagent file written in the last `quiet_s` counts as working, at any depth.

    ⛔ AND A WORKFLOW'S AGENTS ARE ONE FOLDER DEEPER. They write to
    subagents/workflows/<run>/agent-*.jsonl beside the run's journal.jsonl, and only the top folder
    was read, so a chat running a thirty-agent workflow read as idle and a restart ended the whole
    run. A workflow also waits between phases with no agent writing, so a run counts as running
    while its journal was written in the last `workflow_quiet_s` and the run has no final state
    file (<chat id>/workflows/<run>.json, written when it completes, fails or is killed)."""
    t = transcript_of(chat_id, projects)
    if t is None:
        return None
    now = time.time() if now is None else now
    base = t.parent / chat_id
    sub = base / "subagents"
    for f in sorted(sub.rglob("*.jsonl")):
        if f.name == "journal.jsonl":          # a workflow's own log, read below
            continue
        try:
            if now - f.stat().st_mtime < quiet_s:
                return str(f.relative_to(sub).with_suffix(""))
        except OSError:
            continue
    for journal in sorted((sub / "workflows").glob("*/journal.jsonl")):
        run = journal.parent.name
        if (base / "workflows" / f"{run}.json").exists():
            continue
        try:
            if now - journal.stat().st_mtime < workflow_quiet_s:
                return f"workflow {run}"
        except OSError:
            continue
    return None


def resume_line(args: str | None, chat_id: str, mode: str | None = None,
                remote_control: str | bool | None = None, model: str | None = None,
                effort: str | None = None, name: str | None = None,
                mcp_config: str | bool | None = None, mcp_strict: bool = True,
                ultracode: bool | None = None) -> str:
    """The command that reopens this conversation with the flags it was started with.

    `args` is the process's command line (`ps -o args=`), and `mode` the permission mode it was
    in (from `permission_mode`). `remote_control` keeps Remote Control on for a chat that had it
    without the flag (`remote_control_of`): a name, or True for an unnamed one. `model` and
    `effort` are what the chat last ran on (`model_of`), and they win over the start flags, so a
    choice made inside the chat survives the restart. A chat started with `--settings` keeps the
    model its settings file names. `name` is the chat's name now: a chat renamed after it started
    still carries its old `-n` in its command line, and a restart must not undo the rename.

    A chat started with its own MCP servers (`--strict-mcp-config --mcp-config <file>`) keeps them.
    `mcp_config` changes that: a file gives the chat only the servers in it from this restart on, and
    False starts it again with every MCP server its configuration names. With `mcp_strict=False` a
    file gives the chat its servers beside the configured ones, and `--strict-mcp-config` goes.

    `ultracode` is whether ultracode was on (`ultracode_of`): True starts it with ultracode on again,
    False without, and None keeps what its command line said. A chat with a settings file of its own
    keeps that file and is not given ultracode, since a second settings flag would replace it. A chat
    that keeps its instructions in the system prompt (`kept_rules`) keeps that, and has a file for each. When
    its copy is gone, the line comes back without it, and the chat reads the files again."""
    argv = (args or "").split()
    out = ["claude"]
    if argv and Path(argv[0]).name == "claude":
        i = 1
        while i < len(argv):
            a = argv[i]
            if a in KEEP_FLAGS:
                if KEEP_FLAGS[a]:
                    if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                        out += [a, argv[i + 1]]
                        i += 2
                        continue
                elif a not in out:
                    out.append(a)
            i += 1
    def put(flag: str, value: str) -> None:
        if flag in out:
            out[out.index(flag) + 1] = value
        else:
            out.extend([flag, value])

    # the ultracode settings an earlier restart passed are decided again below, never kept as a file
    had_ultracode = False
    if "--settings" in out and out.index("--settings") + 1 < len(out) \
            and out[out.index("--settings") + 1] == _chat.ULTRACODE_SETTINGS:
        k = out.index("--settings")
        del out[k:k + 2]
        had_ultracode = True

    # a chat with its instructions in the system prompt has a settings file for that alone, which names no model
    kept = kept_rules.FILE_FLAG in out and "--settings" in out and kept_rules.ours(out[out.index("--settings") + 1])
    # without its files it would not start at all, so it reads its instructions as every other chat does
    if kept and not all(Path(out[out.index(f) + 1]).is_file() for f in (kept_rules.FILE_FLAG, "--settings")):
        # what is known of it goes with it: it no longer has a copy, and it may have had ultracode on
        try:
            kept_rules.forget(Path(out[out.index(kept_rules.FILE_FLAG) + 1]).parent, chat_id)
        except OSError:
            pass        # the session is closed by now, and a mark that stays is a smaller harm than one that never opens again
        had_ultracode = kept_rules.has_ultracode(out[out.index("--settings") + 1])
        for f, words in ((kept_rules.FILE_FLAG, 2), ("--settings", 2), (kept_rules.SHARE_FLAG, 1)):
            if f in out:
                k = out.index(f)
                del out[k:k + words]
        kept = False
    if kept and ultracode is not None:
        k = out.index("--settings") + 1
        out[k] = kept_rules.with_ultracode(out[k], ultracode)

    if name:
        if "--name" in out:
            out[out.index("--name") + 1] = name
        else:
            put("-n", name)
        if "--remote-control" in out and out.index("--remote-control") + 1 < len(out) \
                and not out[out.index("--remote-control") + 1].startswith("-"):
            out[out.index("--remote-control") + 1] = name
    if model and (kept or "--settings" not in out):
        put("--model", model)
    if effort and (kept or "--settings" not in out):
        put("--effort", effort)
    if remote_control and "--remote-control" not in out:
        name = remote_control if isinstance(remote_control, str) else next(
            (out[k + 1] for k, a in enumerate(out[:-1]) if a in ("-n", "--name")), None)
        out += ["--remote-control"] + ([name] if name else [])
    if mcp_config is False:
        if "--mcp-config" in out:
            k = out.index("--mcp-config")
            del out[k:k + 2]
        if "--strict-mcp-config" in out:
            out.remove("--strict-mcp-config")
    elif isinstance(mcp_config, str):
        if mcp_strict and "--strict-mcp-config" not in out:
            out.append("--strict-mcp-config")
        elif not mcp_strict and "--strict-mcp-config" in out:
            out.remove("--strict-mcp-config")
        put("--mcp-config", mcp_config)
    if (had_ultracode if ultracode is None else ultracode) and "--settings" not in out:
        out += ["--settings", _chat.ULTRACODE_SETTINGS]
    tail = ["--permission-mode", mode] if mode else []
    return shlex.join(out + tail + ["--resume", chat_id])


#: words on screen that mean Claude is asking something, so a paste and Enter would answer it
DIALOG = ("enter to confirm", "esc to cancel", "esc to discard", "do you want", "enter to review",
          "trust this folder", "press enter", "(y/n)", "enter to select", "esc to close")


ASKING = "Claude is asking something on its screen"
#: a dialog's choice under its cursor ("❯ 1. Yes"), which is not the input line
OPTION = _frame.OPTION
TYPED = "something is typed in its input line"
#: and when the screen itself could not be read, so nothing about it is known
UNREAD = "its screen could not be read"
#: the notice of a turn the usage limit stopped, which goes on by itself when the limit resets
CONTINUES = "continuing automatically"
LIMITED = "its usage limit stopped its turn, and the turn goes on by itself when the limit resets"

#: a colour or attribute code (SGR) and an OSC 8 hyperlink, as a styled tmux capture writes them
_SGR = re.compile(r"\x1b\[([0-9;:]*)m")
_OSC8 = re.compile(r"\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)")


def _dim_after(params: str, dim: bool) -> bool:
    """Whether text is dim after one SGR code. 2 turns dim on, 22 and a reset turn it off, and the
    arguments of an extended colour (38;5;n, 38;2;r;g;b) are skipped, so a 2 inside one is a colour."""
    codes = re.split(r"[;:]", params) if params else ["0"]
    i = 0
    while i < len(codes):
        c = codes[i] or "0"
        if c in ("38", "48", "58"):
            i += 3 if codes[i + 1:i + 2] == ["5"] else 5 if codes[i + 1:i + 2] == ["2"] else 1
            continue
        if c == "0":
            dim = False
        elif c == "2":
            dim = True
        elif c == "22":
            dim = False
        i += 1
    return dim


def plain_screen(styled: str) -> str:
    """A styled capture as plain text, without the next prompt Claude Code suggests.

    After a turn Claude Code may show a suggested next prompt in its empty input line, drawn dim,
    which Tab accepts. Nobody typed it, and a check for a half-written message must not see it, or
    a chat with a suggestion on screen reads as one somebody is typing into. Dim text is dropped on
    the input line only (the line that starts with ❯); everywhere else the text stays, so a dim
    hint such as "Esc to cancel" still names a dialog. Attributes carry from line to line, as the
    capture writes them only where they change."""
    out, dim = [], False
    for line in _OSC8.sub("", styled).split("\n"):
        cells, pos = [], 0                     # (character, drawn dim)
        for m in _SGR.finditer(line):
            cells += [(ch, dim) for ch in line[pos:m.start()]]
            dim, pos = _dim_after(m.group(1), dim), m.end()
        cells += [(ch, dim) for ch in line[pos:]]
        text = "".join(ch for ch, _ in cells)
        if text.lstrip().startswith("❯"):
            mark = text.index("❯")             # the glyph and what precedes it always stay
            text = "".join(ch for i, (ch, d) in enumerate(cells) if i <= mark or not d)
        out.append(text)
    return "\n".join(out)


#: the frame around the input line is read in one place, `frame`, and kept here under its old names
RULE_CHARS = _frame.RULE_CHARS
_rule_line = _frame.rule_line
_top_rule = _frame.top_rule
_input_box = _frame.input_line


def _why_no_box(lines: list[str]) -> str:
    """Why no input box was found, described by the kind of each line rather than by its text.

    A refusal that quoted the screen would put a session's own words into whatever reads it, so
    this names only shapes and counts. It still tells the next reader which rule was missing,
    which is the difference between a session that is busy and one whose frame this reader cannot
    follow.

    The status area is counted by position, as the lines below the last rule, because the glyphs
    drawn there are not a reliable mark of it: a screen listing background tasks draws them with a
    circle that also begins Claude's own messages higher up, and draws no box-drawing branch at
    all.
    """
    at = [i for i, ln in enumerate(lines)
          if ln.strip().startswith("\u276f") and not OPTION.match(ln.strip())]
    options = sum(1 for ln in lines if OPTION.match(ln.strip()))
    rules = [i for i, ln in enumerate(lines) if _rule_line(ln)]
    status = len(lines) - rules[-1] - 1 if rules else None
    if not at:
        what = f"no input line on {len(lines)} lines"
        if options:
            what += f", {options} option line(s)"
    else:
        i = at[-1]
        above = i and _top_rule(lines[i - 1])
        below = i + 1 < len(lines) and _rule_line(lines[i + 1])
        frame = ("a rule above and none below" if above else
                 "a rule below and none above" if below else "no rule on either side")
        what = f"an input line {len(lines) - i} line(s) from the bottom with {frame}"
    if status:
        what += f", {status} line(s) below the last rule"
    elif not rules:
        what += ", no rule anywhere"
    return f"Claude's input box is not on its screen ({what})"


def empty_prompt(screen: str | None) -> tuple[bool, str]:
    """Is Claude showing its empty input line, with nothing asked on screen?

    A paste and Enter answer whatever is on screen: a permission question, an exit dialog or the
    trust prompt takes the Enter as a choice, and a half-typed message would be sent with the
    paste joined to it."""
    if not screen:
        return False, UNREAD
    lines = [ln.rstrip() for ln in screen.splitlines() if ln.strip()]
    box = _input_box(lines)
    tail = lines[-15:]
    # A dialog's words count only while it is live. A live dialog takes the place of the input line,
    # so an input line below the words means they are text above it: the echo Claude Code leaves of
    # a question that was answered or cancelled ("⎿ · Where do you want to start?"), or its own
    # prose ("Do you want me to ship it?"). Read as a question, such a line held the session until
    # it scrolled away.
    inputs = [box] if box is not None else []
    # A turn the account's usage limit stopped goes on by itself when the limit resets, and says so
    # under the input line ("Continuing automatically at 1:30am · esc to cancel"). That is no
    # question, and the session is not idle either: a restart or a typed message would drop the
    # turn it is about to continue. Only the line under the input line counts; the same words above
    # it are the stopped turn's own message, which stays on screen after it continued.
    below = lines[box + 1:] if box is not None else []
    waits = next((ln for ln in below if CONTINUES in ln.lower()), None)
    if waits is not None:
        return False, f"{LIMITED} ({' '.join(waits.split())})"
    # Only the screen above the box can hold a live dialog, because a dialog takes the input
    # line's place: if a box was found, the dialog is gone. Below the box's lower rule is the
    # status area, where a background task's own label is free text and can carry a dialog's
    # words ("waiting for the user to press enter") without anything being asked.
    scanned = lines[:box] if box is not None else lines
    asked = [i for i, ln in enumerate(scanned)
             if any(d in ln.lower() for d in DIALOG) and CONTINUES not in ln.lower()]
    if asked and box is None:
        return False, ASKING
    if box is None:
        return False, _why_no_box(lines)
    if lines[box].strip() != "❯":
        return False, TYPED
    if paste_open(screen):
        return False, PASTE_OPEN
    return True, "its input line is empty"


#: what Claude Code writes under its input box while a long paste is in the input line
PASTE_HINT = "paste again to expand"
#: empty_prompt's reason for a paste whose end marker has not arrived
PASTE_OPEN = "a paste is still open in its input line"


def paste_open(screen: str | None) -> bool:
    """Is Claude Code still reading a paste whose end marker never arrived?

    The input line then reads empty, while the hint under the box ("paste again to expand") says a
    paste is there. Every key that follows is read as part of the paste, so an Enter becomes a newline
    in it and nothing is sent, and a second paste or a typed command joins the first. One end marker
    (`inject.press(..., "PasteEnd")`) closes it. The same hint under a stand-in ("[Pasted text #1 +16
    lines]") is a paste that ended and waits for its Enter, which `held_paste` reads."""
    if not screen:
        return False
    lines = [ln.rstrip() for ln in screen.splitlines() if ln.strip()][-8:]
    at = [i for i, ln in enumerate(lines) if ln.strip().startswith("❯") and not OPTION.match(ln.strip())]
    if not at or lines[at[-1]].strip() != "❯":
        return False
    return any(PASTE_HINT in ln for ln in lines[at[-1] + 1:])


#: the stand-in Claude Code shows in its input line for a long paste it has not sent yet: the
#: paste's number in the session, then how many lines it adds ("[Pasted text #24 +20 lines]"), or the
#: number alone for a long paste of one line ("[Pasted text #3]"), as Claude Code writes them
PASTED = re.compile(r"^\[Pasted text #\d+(?: \+(\d+) lines)?\]$")


def held_paste(screen: str | None) -> int | None:
    """The size, in the lines its stand-in names, of a paste Claude Code holds unsent in its input
    line (0 when it names none), when that stand-in is all the line holds; None for an empty line, typed words (with or
    without a stand-in among them), a dialog, or no screen.

    A program that pastes into a session and then presses Enter can lose the Enter, for example
    while the session is compacting. The paste then stays in the input line as its stand-in, and
    empty_prompt reads that as a half-typed message, so every later paste waits behind it for ever.
    The sender that made the paste can compare this size with its own text's and press Enter
    once. Nothing else should: a stand-in can just as well be a paste a person is still writing."""
    if not screen:
        return None
    prompts = [ln.strip() for ln in screen.splitlines()[-8:]
               if ln.strip().startswith("❯") and not OPTION.match(ln.strip())]
    if not prompts:
        return None
    m = PASTED.match(prompts[-1][1:].strip())
    return int(m.group(1) or 0) if m else None


#: one stand-in anywhere in a line, for held_pastes
PASTED_ONE = re.compile(r"\[Pasted text #\d+(?: \+(\d+) lines)?\]")


def held_pastes(screen: str | None) -> list[int] | None:
    """The sizes, in order, of every paste Claude Code holds unsent in its input line, when those
    stand-ins (with only spaces between them) are all the line holds; None otherwise, as for
    held_paste. A line too long for the pane goes on in the screen lines below it, up to the
    input box's lower edge, and those count too.

    Several pastes that each lost their Enter sit side by side ("[Pasted text #7 +5 lines][Pasted
    text #8 +19 lines]"), and held_paste, which reads one, sees none of them. A sender compares
    these sizes with the texts it pasted, in the same order, before it presses Enter."""
    if not screen:
        return None
    lines = screen.splitlines()[-8:]
    at = [i for i, ln in enumerate(lines)
          if ln.strip().startswith("❯") and not OPTION.match(ln.strip())]
    if not at:
        return None
    held = [lines[at[-1]].strip()[1:]]
    for ln in lines[at[-1] + 1:]:
        if not ln.strip() or ln.strip().startswith("─"):
            break
        held.append(ln)
    text = " ".join(held)
    sizes = [int(m.group(1) or 0) for m in PASTED_ONE.finditer(text)]
    if not sizes or PASTED_ONE.sub("", text).replace("\xa0", " ").strip():
        return None
    return sizes


#: what a session's screen says when it lost its login, or its Remote Control with it: how such
#: a line starts, after the bullet Claude Code draws. The same words further in a line are a
#: conversation about the outage, or a command that searched for them, and do not count
SIGNED_OUT = ("Login expired", "Login reached its time limit", "Remote Control disconnected",
              "Unknown command: /remote-control", "/remote-control requires a claude.ai subscription")
#: what it says when Remote Control is on again
RC_ACTIVE = ("/remote-control is active",)
#: the menu a session opens when it is sent /remote-control while its Remote Control is already on:
#: the session's link, then "Disconnect this session", "Show QR code" and "Continue". Its Escape
#: continues, which closes the menu and leaves Remote Control on
RC_MENU = ("Disconnect this session", "esc to continue")
#: the hints the menu's last line has carried. Newer Claude Code versions write "Esc to close" where
#: older ones wrote "Esc to continue", and a reader that knew only the old words left the menu open,
#: so the session took no message until a person pressed Escape
RC_MENU_HINTS = (RC_MENU[1], "esc to close")


#: the menu's last line, read loosely: "Esc to" and one word, whatever the word. Claude Code has renamed
#: it once already ("continue", then "close"), and a reader that knew only the old word left the menu open.
#: "Esc to interrupt" is excluded, since that is a running turn's hint and never this menu's
RC_MENU_HINT = re.compile(r"\besc to (?!interrupt\b)[a-z]+")
#: a line drawn only of the box rule that frames the input line
#: a line drawn only of the box rule that frames the input line
_RULE = re.compile(r"^[\u2500-\u257f]{3,}$")


def rc_menu(screen: str | None) -> bool:
    """Whether a session's screen shows that menu, still open: an "Esc to ..." hint as the last line
    (any word but "interrupt", see `RC_MENU_HINT`) and its "Disconnect this session" choice among
    the lines above it, with no input box drawn between the two. The menu takes the input line's
    place, so a box rule below the words means they are text in the conversation above the input
    line, not the menu. The menu stays until a key closes it, and while it is open the session
    takes no message. A supervisor that sends /remote-control and waits for a new link waits in
    vain, because the link the menu shows is the one the session already had. Close it with
    `inject.press(target, "Escape")`."""
    lines = [ln.strip() for ln in (screen or "").splitlines() if ln.strip()]
    if not lines or not RC_MENU_HINT.search(lines[-1].lower()):
        return False
    window = lines[-8:-1]
    at = [i for i, ln in enumerate(window) if RC_MENU[0] in ln]
    return bool(at) and not any(_RULE.match(ln) for ln in window[at[-1] + 1:])


#: the menu Claude Code shows when a session started under one account is sent a message while another
#: account is signed in. Its first choice, with the cursor on it, is "Exit Claude Code"
ACCOUNT_MENU = "this session belongs to another account"
#: the choice that copies the conversation to the account signed in now and goes on with it
COPY_CHOICE = re.compile(r"^Copy to (\S+) and continue$")
#: the screen that asks again after that choice. Its cursor starts on "Go Back"
COPY_CONFIRM = re.compile(r"^Copy this session to (\S+)\?$")
#: the choice on that screen that goes on with the copy
COPY_GO = "Continue"
#: the last line of both screens, read loosely, as "enter to confirm" with any word after
_CONFIRM_HINT = re.compile(r"^enter to confirm\b")


def _choices(raw: list[str], start: int) -> tuple[list[str], int | None, int]:
    """(the choices listed below line `start`, which one the cursor is on, the line after them).

    A choice is the line the cursor ("❯") stands on, or a line indented two more than the cursor's
    own indent, which is where Claude Code puts the others. A line at the menu's own indent is its
    text (a heading, an explanation that wraps), so it is never read as a choice."""
    marks = [i for i in range(start, len(raw)) if raw[i].lstrip().startswith("❯")]
    if not marks:
        return [], None, start
    indent = len(raw[marks[0]]) - len(raw[marks[0]].lstrip())
    choices, cursor, i = [], None, start
    for i in range(start, len(raw)):
        ln = raw[i]
        lead = len(ln) - len(ln.lstrip())
        text = ln.strip()
        if _CONFIRM_HINT.match(text.lower()):
            break
        if text.startswith("❯") and lead == indent:
            cursor = len(choices)
            choices.append(text[1:].strip())
        elif lead == indent + 2 and text:
            choices.append(text)
    return choices, cursor, i


def live_session(pid: int | str | None, *, folder: Path | None = None) -> str | None:
    """The conversation id a running Claude Code process holds now, from the file Claude Code keeps for
    that process (`paths.SESSIONS`/<pid>.json), or None when there is no such file or it names none.

    A conversation copied to another account (`answer_account_menu`) goes on under a new id in the
    same process, so an id taken before the copy names a transcript nothing writes any more. This file
    is Claude Code's own statement of which conversation the process is on, and it changes with the
    copy. It is read only, never written, and a process that has ended can leave its file behind, so a
    caller checks the process is alive when that matters."""
    if pid in (None, ""):
        return None
    from .paths import SESSIONS   # noqa: PLC0415
    try:
        data = json.loads(((folder or SESSIONS) / f"{int(pid)}.json").read_text())
    except (OSError, ValueError, TypeError):
        return None
    sid = data.get("sessionId") if isinstance(data, dict) else None
    return sid if isinstance(sid, str) and sid else None


def _alive(pid: int) -> bool:
    return proclist.alive(pid) is True


def turns(*, folder: Path | None = None, alive=_alive) -> list[dict]:
    """Every running Claude Code process's own reading of its turn, from the file Claude Code keeps
    for it (`paths.SESSIONS`/<pid>.json): {pid, name, status}, where `status` is Claude Code's word,
    "idle" at its prompt and "busy" or "shell" while a turn or a command runs. A file whose process
    has ended is left out. A file that cannot be read, of a process still running, is kept with
    status None, since what it is doing is then unknown."""
    out = []
    for f in sorted((folder or _paths.SESSIONS).glob("*.json")):
        if not f.stem.isdigit() or not alive(int(f.stem)):
            continue
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            data = None
        data = data if isinstance(data, dict) else {}
        status = data.get("status")
        out.append({"pid": int(f.stem), "name": data.get("name"),
                    "status": status if isinstance(status, str) and status else None})
    return out


#: command-line flags of a claude process that is not a session and never runs a turn (the browser
#: extension's message host)
NOT_A_SESSION = ("--chrome-native-host",)


def running_claude(*, env: Mapping[str, str] | None = None) -> dict[int, str] | None:
    """Every running process whose program is claude, as {pid: its command line}, or None when the
    process list cannot be read. On macOS the list comes from the kernel (`proclist`), and elsewhere from
    one `ps`."""
    rows = proclist.snapshot()
    if rows is not None:
        named = {pid: (proclist.program(pid, row, words), words) for pid, (row, words) in rows.items()}
        return {pid: " ".join(words or [program]) for pid, (program, words) in named.items()
                if Path(program).name == "claude"}
    try:
        r = subprocess.run(["/bin/ps", "-axo", "pid=,comm=,args="], capture_output=True, text=True,
                           env=env, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    out = {}
    for line in r.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and Path(parts[1]).name == "claude":
            out[int(parts[0])] = parts[2] if len(parts) > 2 else parts[1]
    return out


def _named(args: str) -> str | None:
    """The name a claude command line gives its session (-n or --name), or None."""
    words = args.split()
    for i, w in enumerate(words[:-1]):
        if w in ("-n", "--name"):
            return words[i + 1]
    return None


def quiet(*, folder: Path | None = None, alive=_alive, running=running_claude) -> tuple[bool, str]:
    """(no running Claude Code process is in a turn, why). Quiet only when every running process says
    "idle"; any other word, or none, is a turn that may be running, and the answer names it.

    A running claude process with no file of its own (an older Claude Code, a file not written yet) has
    no reading at all, so it counts as not idle too, unless its command line says it is not a session
    (NOT_A_SESSION). When the process list cannot be read, nothing is quiet."""
    found = turns(folder=folder, alive=alive)
    procs = running()
    if procs is None:
        return False, "the running claude processes could not be listed"
    filed = {t["pid"] for t in found}
    unfiled = [{"pid": pid, "name": _named(args), "status": "no session file"} for pid, args in sorted(procs.items())
               if pid not in filed and not any(flag in args.split() for flag in NOT_A_SESSION)]
    found = found + unfiled
    working = [t for t in found if t["status"] != "idle"]
    if working:
        said = ", ".join(f"{t['name'] or 'pid ' + str(t['pid'])} ({t['status'] or 'unknown'})" for t in working)
        return False, f"{len(working)} of {len(found)} Claude Code sessions are not idle: {said}"
    return True, f"all {len(found)} Claude Code sessions are idle"


def account_menu(screen: str | None) -> dict | None:
    """The account dialog on a session's screen, or None when there is none.

    Two screens are read. The menu ("This session belongs to another account") comes when a session
    begun under one account is sent a message after another account signed in, and nothing is sent
    until it is answered. Its choices are "Exit Claude Code" (with the cursor on it), "Change login",
    "Copy to <account> and continue", and on some versions a "Continue, and don't ask again" line.
    Choosing the copy brings a second screen ("Copy this session to <account>?") whose cursor starts
    on "Go Back".

    The answer is a dict: `screen` ("menu" or "confirm"), `choices` (their text, top to bottom),
    `cursor` (the index the cursor is on, None when none was seen), `go` (the index of the choice
    that goes on with the copy, None when the screen has none) and `to` (the account named).

    A dialog counts only while it is live, the same rule as `dialog`: an input box drawn below its
    words means they are the conversation's text, not a question."""
    raw = [ln for ln in (screen or "").splitlines() if ln.strip()]
    if not raw:
        return None
    tail = len(raw) - 20
    heads = [i for i in range(max(0, tail), len(raw))
             if raw[i].strip().lower() == ACCOUNT_MENU or COPY_CONFIRM.match(raw[i].strip())]
    if not heads:
        return None
    head = heads[-1]
    box = _frame.input_line([ln.strip() for ln in raw])
    if box is not None and box > head:
        return None
    choices, cursor, end = _choices(raw, head + 1)
    if not choices or end >= len(raw) or not _CONFIRM_HINT.match(raw[end].strip().lower()):
        return None
    confirm = COPY_CONFIRM.match(raw[head].strip())
    if confirm:
        go = next((i for i, c in enumerate(choices) if c == COPY_GO), None)
        return {"screen": "confirm", "choices": choices, "cursor": cursor, "go": go, "to": confirm.group(1)}
    copy = [(i, COPY_CHOICE.match(c)) for i, c in enumerate(choices)]
    copy = [(i, m) for i, m in copy if m]
    return {"screen": "menu", "choices": choices, "cursor": cursor,
            "go": copy[0][0] if copy else None, "to": copy[0][1].group(1) if copy else None}


def account_keys(screen: str | None) -> list[str] | None:
    """The keys that move the account dialog's cursor to the choice that copies the conversation and
    goes on, then confirm it. None when no account dialog is on screen, its cursor was not seen, or it
    offers no such choice. Pure: nothing is pressed."""
    menu = account_menu(screen)
    if not menu or menu["cursor"] is None or menu["go"] is None:
        return None
    step = menu["go"] - menu["cursor"]
    return (["Down"] * step if step > 0 else ["Up"] * -step) + ["Enter"]


def answer_account_menu(target: str, *, transport: str = "tmux", env: Mapping[str, str] | None = None,
                        screen: Callable[[], str | None] | None = None,
                        press: Callable[[str], tuple[bool, str]] | None = None,
                        sleep: Callable[[float], None] = time.sleep, tries: int = 20,
                        gap: float = 0.3) -> tuple[bool, str]:
    """Answer Claude Code's account dialog in a tmux session by copying the conversation to the
    account signed in now and going on with it: (done, what happened, or why not).

    The menu's cursor starts on "Exit Claude Code" and the confirm screen's on "Go Back", so a bare
    Enter on either ends the session or undoes the choice. Each screen is therefore answered the
    same careful way. The cursor is moved with Up or Down, the screen is read again until the cursor
    stands on the copy choice, and only then is Enter pressed. A cursor that does not get there in
    `tries` reads gets no Enter at all. After the confirm screen the session's input box has to come
    back for the answer to count. In iTerm2 no key is pressed, because `inject.press` reaches tmux
    sessions only, and the dialog is named instead."""
    if transport != "tmux":
        return False, "its account menu is open in iTerm2, where no key is pressed"
    screen = screen or (lambda: screen_of(transport, target, env=env))
    press = press or (lambda key: _inject.press(target, key, transport=transport, env=env))
    to = None
    for stage in range(3):
        seen = screen()
        menu = account_menu(seen)
        if menu is None:
            if stage and seen is not None and _frame.input_line([ln.strip() for ln in seen.splitlines()
                                                                  if ln.strip()]) is not None:
                return True, f"copied the conversation to {to} and went on"
            if stage:
                return False, "the account menu closed, but the input box did not come back"
            return False, "no account menu on its screen"
        to = menu["to"] or to
        keys = account_keys(seen)
        if keys is None:
            return False, (f"its {menu['screen']} screen offers no choice that copies the conversation"
                           if menu["go"] is None else f"the cursor on its {menu['screen']} screen was not seen")
        for key in keys[:-1]:
            ok, why = press(key)
            if not ok:
                return False, f"{key} did not reach it ({why})"
        for _ in range(tries):
            if account_keys(seen) == ["Enter"]:
                break
            sleep(gap)
            seen = screen()
        else:
            return False, f"the cursor did not reach the copy choice on its {menu['screen']} screen"
        ok, why = press("Enter")
        if not ok:
            return False, f"Enter did not reach it ({why})"
        for _ in range(tries):
            sleep(gap)
            after = account_menu(screen())
            if after is None or after["screen"] != menu["screen"]:
                break
        else:
            return False, f"its {menu['screen']} screen stayed after Enter"
    return False, "the account menu came back after it was answered"


#: the rating question Claude Code shows above the input line now and then. It does not take the place of
#: the input line, but while it shows, a digit typed first is read as a rating
SURVEY = "how is claude doing this session"
#: the dialogs `dialog` names, each by words its own lines carry, in the order they are tried: the
#: Remote Control menu first, then the folder trust prompt, the exit dialog that offers unsent
#: feedback, a permission question, and a list to pick from (a question asked of the user)
DIALOG_NAMES = (("account_menu", (ACCOUNT_MENU, "copy this session to")),
                ("trust_folder", ("trust this folder",)),
                ("exit_feedback", ("enter to review", "esc to discard")),
                ("permission", ("do you want",)),
                ("question", ("enter to select", "esc to cancel")))


def dialog(screen: str | None) -> str | None:
    """The dialog a session's screen holds open, by name, or None when it holds none.

    A dialog holds a session when its words are on screen and no input line sits below them, the
    rule `empty_prompt` reads as ASKING. That is how a session waiting on a dialog differs from one
    busy with a turn: a running turn keeps its input line under the spinner, and a dialog takes its
    place. The rating question (`SURVEY`) is the one exception, since it sits above the input line,
    and it is named while it shows. Names are "remote_control_menu", "account_menu" (the menu of
    `account_menu` or its confirm screen), "trust_folder", "exit_feedback", "permission", "question" and
    "survey". A dialog none of them matches is "other: " and its last
    line, so a new one is still seen and can be told apart. Reading presses nothing."""
    if not screen:
        return None
    lines = [ln.strip() for ln in screen.splitlines() if ln.strip()]
    box = _input_box(lines)
    tail = lines[-15:]
    if empty_prompt(screen)[1] == ASKING:
        if rc_menu(screen):
            return "remote_control_menu"
        low = [ln.lower() for ln in tail]
        for name, words in DIALOG_NAMES:
            if any(w in ln for ln in low for w in words):
                return name
        return "other: " + tail[-1][:80]
    above = lines[:box] if box is not None else []
    if any(SURVEY in ln.lower() for ln in above[-6:]):
        return "survey"
    return None
#: what precedes the words on such a line: spaces and the bullets and rules Claude Code draws
_LEAD = re.compile(r"^[\s\u2300-\u23ff\u2500-\u27bf]+")
#: seconds without a keyboard, mouse or trackpad event before nobody is taken to be at this computer
AWAY_S = 600


def signed_out(screen: str | None) -> str | None:
    """The line on a session's screen saying it lost its login or its Remote Control, when that is
    the newest such word on it; None when it says nothing of the kind, or a later line says Remote
    Control is active again. A session in this state cannot be reached from a phone, and one that
    lost its login cannot do anything asked of it until it is restarted with a working login. The
    words count as the start of a line, after Claude Code's bullet: a conversation that mentions
    them, or a command that searched for them, is not a session that lost its login. Such a session
    stays open at its prompt and answers every message with the same line, so from outside it looks
    like a running chat while nothing it is sent is worked on."""
    for line in reversed((screen or "").splitlines()):
        text = _LEAD.sub("", line)
        if text.startswith(RC_ACTIVE):
            return None
        if text.startswith(SIGNED_OUT):
            return " ".join(line.split())
    return None


#: among SIGNED_OUT, the lines that say the login itself stopped working. Remote Control can be lost
#: while the login still works (the signed-in account changed on the machine, a network drop), and
#: such a session still works on what it is sent
LOGIN_LOST = ("Login expired", "Login reached its time limit", "OAuth token unavailable")
#: of those, the words that start the line a session answers every message with once its login is
#: gone (newer Claude Code versions say "Login reached its time limit · Please run /login")
LOGIN_ENDED = LOGIN_LOST[:2]


def login_lost(screen: str | None) -> str | None:
    """The line on a session's screen saying its login stopped working, when that is the newest such
    word on it: "Login expired · Please run /login", which such a session answers to every message,
    or a Remote Control loss that names the token ("OAuth token unavailable"). None when the screen
    says nothing of the kind, when its Remote Control dropped for another reason, or when a later
    line says Remote Control is active again, which needs a working login. Everything sent to a
    session in this state is refused, so a supervisor holds its messages and says so instead of
    counting them delivered."""
    for line in reversed((screen or "").splitlines()):
        text = _LEAD.sub("", line)
        if text.startswith(RC_ACTIVE):
            return None
        if text.startswith(SIGNED_OUT) and (text.startswith(LOGIN_ENDED) or LOGIN_LOST[-1] in text):
            return " ".join(line.split())
    return None


def question_unreachable(screen: str | None, seconds_since_input: float | None, *,
                         away_s: float = AWAY_S) -> bool:
    """A question on a session's screen that nobody can answer: its screen says it lost its login
    or its Remote Control (`signed_out`), so no phone reaches it, a question is open on it
    (`empty_prompt` says it is asking), and nobody has used this computer for `away_s`. A signed-out
    screen with no question open is not one. Waiting for an answer then waits for ever, and only a restart into the same
    conversation brings Remote Control back. Unknown input time means somebody may be there.

    A restart through the open dialog loses what was asked. Claude Code writes a tool call to the
    transcript only once the call has returned, so while the dialog is open its questions, and the
    reply above them, are on the screen only. Close the dialog first (one Esc returns the call, and
    the questions are then in the transcript), keep the questions where a person can answer them,
    and restart after that."""
    if seconds_since_input is None or seconds_since_input < away_s:
        return False
    if signed_out(screen) is None:
        return False
    # a signed-out screen with no question open has nothing to lose or to move, so it is not one
    return empty_prompt(screen)[1] == ASKING


#: what a session's screen says while it compacts: a spinner glyph, these words, the seconds so far
COMPACTING = re.compile(r"^\W*Compacting conversation\b")
#: the reason `ready` gives for a session that is compacting
COMPACTS = "it is compacting its conversation"


def compacting(screen: str | None) -> bool:
    """Whether a session is compacting now. Its input line stays empty and its transcript stays quiet
    for the minutes a compaction takes (nothing is written until the end, and the row it writes then
    does not count as activity), so everything else reads as idle. A restart at that moment loses the
    summary and what was paid for it. Only the lines just above the input line count: the same words
    further up are a conversation about compacting."""
    lines = [ln.strip() for ln in (screen or "").splitlines() if ln.strip()]
    inputs = [i for i, ln in enumerate(lines) if ln.startswith("❯") and not OPTION.match(ln)]
    if not inputs:
        return False
    return any(COMPACTING.match(ln) for ln in lines[max(0, inputs[-1] - 5):inputs[-1]])


def ready(pid: int, procs: dict[int, dict], chat_id: str, screen: str | None,
          turn_ended_at: dt.datetime | None, now: dt.datetime, *,
          projects: Path = PROJECTS, commands: Mapping[int, str] | None = None,
          question_blocks: bool = True, background_ok: bool = False) -> tuple[bool, str]:
    """(may this chat be restarted or typed into now, why). Everything a chat produces is read:
    what is on its screen, its transcript and process (`idle`), and its background agents.

    `background_ok` answers for a slash command typed at the prompt (`/remote-control` after a
    login change), which stops nothing: commands and agents the chat left running in the
    background do not hold it then (`idle`), and a restart, which ends them, never passes it.

    A question on its screen is named first. While Claude waits for an answer the turn has not
    ended, and `idle` alone said "it is working" for a chat that had waited hours for the person.
    Restarting it would lose the question, so it waits either way,
    but the reason has to say who it is waiting for. The one exception is `question_blocks=False`,
    for a question the caller found nobody can answer (`question_unreachable`) and has already
    closed and kept elsewhere, since an open dialog is not in the transcript."""
    if compacting(screen):
        return False, COMPACTS
    prompt = empty_prompt(screen)
    if not prompt[0] and prompt[1].startswith(LIMITED):
        return prompt
    if not prompt[0] and prompt[1] == ASKING:
        if question_blocks:
            return False, "Claude is asking a question on its screen and waits for an answer"
        # a question nobody can answer (`question_unreachable`) does not hold it: the rest is read
        # as for an empty prompt, and the reason says what is left behind
        prompt = (True, "a question is on its screen that nobody can answer")
    if commands is None:
        commands = command_lines(shell_children(pid, procs))
    ok, why = idle(pid, procs, last_activity(transcript_of(chat_id, projects)), turn_ended_at,
                   now, prompt_on_screen=prompt[0], commands=commands, background_ok=background_ok)
    if not ok:
        return ok, why
    agent = None if background_ok else background_agent(chat_id, now.timestamp(), projects)
    if agent:
        return False, f"a background agent it started is still working ({agent})"
    return prompt


# The screen decides whether a chat is idle, so it must be the screen of the session whose id
# matched: `(get ...)` holds ids, where the bare collections hold positions (see inject.py).
ITERM_SCREEN = """on run argv
  tell application "iTerm2"
    repeat with w in (get windows)
      -- a window iTerm2 keeps after it closed has tabs that cannot be read: skip it, never fail
      try
        repeat with t in (get tabs of w)
          repeat with s in (get sessions of t)
            if (id of s as text) is (item 1 of argv) then return contents of s
          end repeat
        end repeat
      end try
    end repeat
  end tell
  return ""
end run"""


def screen_of(kind: str, handle: str, *, env: Mapping[str, str] | None = None) -> str | None:
    """The text on a chat's screen: a tmux session by name, or an iTerm2 session by id."""
    if kind == "tmux":
        return plain_screen(_chat.pane_text(handle, styled=True, env=env)) or None
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", ITERM_SCREEN, handle], capture_output=True,
                           text=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and r.stdout.strip() else None


def last_start(path: Path | None) -> str | None:
    """When the chat's newest instance started: the timestamp of the last SessionStart hook record
    Claude Code wrote into the transcript, or None. Read at the start of a new instance, before its
    own record is written, it is when the instance that just ended started."""
    if path is None:
        return None
    found = None
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b"SessionStart" not in raw or b'"attachment"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                a = rec.get("attachment") or {}
                if str(a.get("hookEvent") or a.get("hookName") or "").startswith("SessionStart"):
                    found = rec.get("timestamp") or found
    except OSError:
        return None
    return found


#: how a background command's own result begins, with its id, and how a stop's result begins
STARTED = "Command running in background with ID: "
STOPPED = "Successfully stopped task: "
_ID = re.compile(r"[A-Za-z0-9]+")


def _results(rec: dict) -> list[tuple[str, str]]:
    """Pure. (tool_use_id, text) of each tool result in one transcript record."""
    out = []
    for c in (rec.get("message") or {}).get("content") or []:
        if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id"):
            body = c.get("content")
            if isinstance(body, list):
                body = " ".join(str(b.get("text", "")) for b in body if isinstance(b, dict))
            out.append((c["tool_use_id"], str(body or "")))
    return out


def _after(said: str, opening: str) -> str | None:
    """Pure. The id right after `opening` when `said` begins with it, or None."""
    if not said.startswith(opening):
        return None
    m = _ID.match(said[len(opening):])
    return m.group(0) if m else None


def background_id(told: dict, text: str) -> str | None:
    """Pure. The id a background command's own tool result gives it (`backgroundTaskId`, or its
    first words), or None. Text that only mentions the words, such as a search's output, is not one."""
    return str(told["backgroundTaskId"]) if told.get("backgroundTaskId") else _after(text.lstrip(), STARTED)


def stopped_id(told: dict, text: str) -> str | None:
    """Pure. The background id a stop tool's result says it stopped, or None. Only a result whose own
    message begins "Successfully stopped task" counts, so a failed stop, or another tool's output that
    quotes those words, stops nothing."""
    said = told.get("message")
    if said is None and text.lstrip().startswith("{"):
        try:
            said = (json.loads(text) or {}).get("message")
        except (ValueError, AttributeError):
            said = None
    said = str(text if said is None else said).lstrip()
    named = _after(said, STOPPED)
    if named is None:
        return None
    return str(told.get("task_id") or named)


def unfinished_background(path: Path | None, since: str | None = None) -> list[dict]:
    """Background shell commands a chat started that never finished: a `run_in_background` tool
    call with no task notification after it, and not stopped by the chat (a stop tool's result
    "Successfully stopped task: <id>" naming the id its own result gave). Each is {"tool_use_id",
    "command", "description", "at"}, oldest first, or [] when the transcript cannot be read.

    A command the chat stopped gets no task notification, so without the stop it would be listed
    as unfinished at every later restart. Both ids are read from tool results only (the structured
    `backgroundTaskId` and `task_id`, or their words), never from text a person or a chat pasted.

    When a chat is stopped (a restart, a crash), its background commands stop with it, and the
    resumed chat is told only that "a background shell command didn't finish", without the
    command. `since` (an ISO time, as the transcript writes it) keeps only commands started from
    then on: pass when the instance that just ended started, or older stops come back each time.
    Read this when a conversation is resumed, before Claude Code writes those notices,
    and hand the commands back to it so it can start again what it still needs. Lines are read
    with a cheap substring test first, so a transcript of hundreds of megabytes takes seconds."""
    if path is None:
        return []
    started: dict[str, dict] = {}
    seen: set[str] = set()
    background: dict[str, str] = {}     # background id -> the tool_use_id that started it
    stopped: set[str] = set()
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b'"tool_result"' in raw and (b"backgroundTaskId" in raw or STARTED.encode() in raw
                                                or STOPPED.encode() in raw):
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    told = rec.get("toolUseResult") if isinstance(rec.get("toolUseResult"), dict) else {}
                    for use_id, text in _results(rec):
                        bg = background_id(told, text)
                        if bg:
                            background[bg] = use_id
                        ended = stopped_id(told, text)
                        if ended:
                            stopped.add(ended)
                if b"run_in_background" in raw and b'"tool_use"' in raw:
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    for c in (rec.get("message") or {}).get("content") or []:
                        inp = c.get("input") or {} if isinstance(c, dict) else {}
                        if c.get("type") == "tool_use" and inp.get("run_in_background") and c.get("id"):
                            started[c["id"]] = {"tool_use_id": c["id"], "command": str(inp.get("command", "")),
                                                "description": str(inp.get("description", "")),
                                                "at": rec.get("timestamp")}
                elif b"<task-notification>" in raw:
                    seen.update(m.decode() for m in re.findall(rb"<tool-use-id>([^<]+)</tool-use-id>", raw))
    except OSError:
        return []
    seen.update(background[b] for b in stopped if b in background)
    return [t for k, t in started.items()
            if k not in seen and (since is None or (t["at"] or "") >= since)]


def files_seen(path: Path | None, since: str | None = None) -> dict[Path, str]:
    """When the conversation last had each file's whole content: it wrote the file (Write, Edit,
    MultiEdit) or read all of it (a Read that started at the first line and reached the last). It is
    {resolved path: the time of that tool's result, as the transcript writes it}, keeping results
    from `since` on, or {} when the transcript cannot be read.

    Claude Code refuses to change a file the conversation has not read, or one that changed since it
    was read, so after a successful write the conversation's copy is the file. A failed call leaves
    only an error text, and an edit the person changed before accepting it (`userModified`) leaves
    a file the conversation has not seen, so neither counts.

    Use it before telling a chat that a file it loads has changed: a chat that changed the file
    itself already knows. Compare each file's modification time with its time here, and a file
    modified later than that was changed by someone else."""
    if path is None:
        return {}
    seen: dict[Path, str] = {}
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b'"toolUseResult"' not in raw or b'"filePath"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                at = rec.get("timestamp")
                if not isinstance(at, str) or (since is not None and at < since):
                    continue
                name = _whole_file(rec.get("toolUseResult"))
                if name:
                    try:
                        seen[Path(name).resolve()] = at
                    except (OSError, RuntimeError):
                        continue
    except OSError:
        return {}
    return seen


def tools_held(path: Path | None) -> dict[str, dict]:
    """The deferred tool definitions the conversation holds now: {tool name: {"description": its
    text, "args": the names of its arguments}} for each tool it loaded since its last compaction, as
    its newest load recorded it. {} when the transcript cannot be read or holds none.

    Claude Code loads a deferred tool (an MCP tool found through its tool search) once and writes
    the definition it got into the transcript. A resumed conversation keeps using those recorded
    definitions until it is compacted, so restarting a chat does not give it an argument the server
    gained since: the model never sees it, and the call goes out without it. A compaction clears the
    loaded tools, and the next load reads the server again.

    Compare these with the server's live tool list before telling a resumed chat that its tools
    are current, and name the arguments it cannot pass yet."""
    if path is None:
        return {}
    held: dict[str, dict] = {}
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b'"deferred_tools_record"' not in raw and b'"compact_boundary"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("type") == "system" and rec.get("subtype") == "compact_boundary":
                    held = {}
                    continue
                a = rec.get("attachment")
                if rec.get("type") != "attachment" or not isinstance(a, dict) \
                        or a.get("type") != "deferred_tools_record":
                    continue
                for e in a.get("entries") or []:
                    if not isinstance(e, dict) or not e.get("name"):
                        continue
                    schema = e.get("input_schema") if isinstance(e.get("input_schema"), dict) else {}
                    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
                    held[e["name"]] = {"description": str(e.get("description") or ""), "args": set(props)}
    except OSError:
        return {}
    return held


#: how far back `prompt_size` reads a transcript. Its newest response is always well inside that, and
#: a compaction older than that reads as none known
PROMPT_SCAN = 64 << 20


def _prompt_of(use: dict) -> int:
    """A response's prompt, by its usage: what it read from cache, wrote to cache and was sent fresh."""
    return sum(int(use.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def prompt_size(path: Path | None, limit: int = PROMPT_SCAN) -> dict | None:
    """How big a conversation's prompt is, from its transcript's end. None when nothing could be read.

    {"tokens": the newest response's prompt, or None when a compaction came after it or no response
    is in reach, "at": that response's time, "boundary": the newest compaction as {"at", "trigger",
    "pre", "post", "seconds"} or None, "after_boundary": the prompt of the first response after that
    compaction, or None until it has answered}.

    A status line keeps showing the old size after a compaction and shows 0 after a restart, so a
    caller that acts on the size reads it here: a compacted conversation has no known size until it
    next answers, and a second compaction at that moment would pay for nothing. `post` leaves out the
    standing instructions and tools, so it is much smaller than the next prompt. `after_boundary` is
    the next prompt. An answer written after the compaction with a time before it was kept from before
    it and is left out. A subagent's responses are left out."""
    if path is None:
        return None
    out: dict = {"tokens": None, "at": None, "boundary": None, "after_boundary": None}
    answers: list = []                # (timestamp, prompt size) of each response, newest first
    try:
        for line in _lines_from_end(Path(path), limit=limit):
            if '"compact_boundary"' not in line and '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                meta = d.get("compactMetadata") if isinstance(d.get("compactMetadata"), dict) else {}
                ms = meta.get("durationMs")
                out["boundary"] = {"at": d.get("timestamp"), "trigger": meta.get("trigger"), "pre": meta.get("preTokens"),
                                   "post": meta.get("postTokens"), "seconds": None if ms is None else round(ms / 1000, 1)}
                kept = [a for a in answers if _written_after(a[0], d.get("timestamp"))]
                out.update(tokens=kept[0][1] if kept else None, at=kept[0][0] if kept else None,
                           after_boundary=kept[-1][1] if kept else None)
                return out
            m = d.get("message") if d.get("type") == "assistant" else None
            use = m.get("usage") if isinstance(m, dict) else None
            if not isinstance(use, dict) or d.get("isSidechain"):
                continue
            size = _prompt_of(use)
            if not size:                  # the client's own stand-in for a response, which no call paid for
                continue
            answers.append((d.get("timestamp"), size))
    except OSError:
        return None
    if answers:
        out.update(tokens=answers[0][1], at=answers[0][0])
    return out


def _written_after(at: str | None, boundary_at: str | None) -> bool:
    """Whether a response stamped `at` counts as written after a compaction at `boundary_at`. A time
    that cannot be read, on either side, counts as after."""
    try:
        t, boundary = _utc(at), _utc(boundary_at)
    except (AttributeError, OverflowError):      # a time that is no text, or one outside the calendar
        return True
    return t is None or boundary is None or t >= boundary


#: how much of a transcript's end `tools_called` reads at most; a call older than that is not found
TOOLS_CALLED_SCAN = 16 << 20


def _utc(at: dt.datetime | str | None) -> dt.datetime | None:
    """An aware UTC time from a datetime (a naive one is taken as UTC) or a transcript's ISO time."""
    if at is None or at == "":
        return None
    if isinstance(at, str):
        try:
            at = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return None
    return at.replace(tzinfo=dt.timezone.utc) if at.tzinfo is None else at.astimezone(dt.timezone.utc)


def tools_called(path: Path | None, since: dt.datetime | str | None = None, *, prefix: str = "",
                 limit: int = TOOLS_CALLED_SCAN) -> set[str] | None:
    """The names of the tools the conversation called at or after `since` (a datetime, or a
    transcript's ISO time; None for any time) that start with `prefix` (one MCP server's tools share
    "mcp__<server>__"), read from the newest record back. Reading stops at the first record older than
    `since`, or once the last `limit` bytes are read. None when the transcript cannot be read.

    A chat keeps the tools its MCP servers had when they started: each server is started once with
    the chat, and a resumed conversation also keeps the tool definitions it loaded until it is
    compacted (`tools_held`). So when a server's tools change, the chats that call a changed tool
    run old code, and a supervisor can restart those first and leave the others for later. A tool
    whose name only appears in a call's text (a shell command that mentions it) was not called."""
    if path is None:
        return None
    floor = _utc(since)
    found: set[str] = set()
    try:
        for line in _lines_from_end(Path(path), limit=limit):
            if '"timestamp"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            at = _utc(rec.get("timestamp"))
            if floor is not None and at is not None and at < floor:
                break
            if rec.get("type") != "assistant" or '"tool_use"' not in line:
                continue
            content = (rec.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                name = block.get("name") if isinstance(block, dict) and block.get("type") == "tool_use" else None
                if isinstance(name, str) and name.startswith(prefix):
                    found.add(name)
    except OSError:
        return None
    return found


def _decorated(node: ast.AST, decorator: str) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == decorator
        for d in node.decorator_list)


def tool_digests(source: str, decorator: str = "tool", *, code_only: bool = False) -> dict[str, str]:
    """A digest of each function in a Python module's text that is decorated `@<object>.<decorator>()`
    (an MCP server's tools, as FastMCP declares them), by function name, and under "" a digest of the
    rest of the module, the code every tool shares. Comments and layout do not count: each digest is
    taken over the syntax tree, so two readings differ only for a tool whose code, arguments or
    description changed, and a changed "" means every tool may behave differently. {} for text that
    is not Python.

    `code_only` leaves every docstring out (the module's, each tool's, which is its description, and
    each helper's), so two readings differ only where the code or the arguments changed. A client
    that already loaded a tool keeps the description it loaded, so a new description alone gives a
    restarted session nothing it can run; this is the reading for deciding whether new code waits."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    if code_only:
        tree = _without_docstrings(tree)
    out: dict[str, str] = {}

    def digest(node: ast.AST) -> str:
        return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()[:16]

    for node in ast.walk(tree):
        if _decorated(node, decorator):
            out[node.name] = digest(node)

    class _Shared(ast.NodeTransformer):
        def visit_FunctionDef(self, node):
            return None if _decorated(node, decorator) else self.generic_visit(node)   # gone, not a stub

        visit_AsyncFunctionDef = visit_FunctionDef

    out[""] = digest(_Shared().visit(tree))
    return out

def _without_docstrings(tree: ast.Module) -> ast.Module:
    """`tree` with the docstring of the module, of each class and of each function taken out. A body
    that held only its docstring keeps a `pass`, so the tree stays a valid module."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                node.body = body[1:] or [ast.Pass()]
    return tree


def _whole_file(result) -> str | None:
    """The path a tool result shows the whole content of, or None (a range, an image, an error)."""
    if not isinstance(result, dict) or result.get("userModified"):
        return None
    f = result.get("file")
    if isinstance(f, dict):
        n, total = f.get("numLines"), f.get("totalLines")
        whole = (result.get("type") == "text" and f.get("startLine", 1) == 1
                 and isinstance(n, int) and isinstance(total, int) and n >= total)
        return f.get("filePath") if whole else None
    if "structuredPatch" in result or "edits" in result or result.get("type") in ("create", "update"):
        return result.get("filePath")
    return None


#: error kinds of an "API Error:" stop that waiting and asking again will not cure
NOT_TRANSIENT = {"invalid_request", "authentication_failed", "billing_error"}


def _text_of(d: dict) -> str:
    c = (d.get("message") or {}).get("content")
    if isinstance(c, list):
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return c if isinstance(c, str) else ""


def newest_api_error(path: Path | None, scan: int = 2000) -> dict | None:
    """The API error a conversation's turn ended on, of any kind, or None.

    Claude Code ends a turn the API refused with an assistant record marked `isApiErrorMessage`, and
    the session then waits at its prompt as if it had finished. This answers {"uuid", "at", "error",
    "text"} when that record is the conversation's newest message (nothing typed or queued after it,
    and a subagent's record does not count). `error` is Claude Code's kind ("server_error",
    "rate_limit", "authentication_failed", ...) and `status` the HTTP status when it recorded one. At
    most `scan` lines are read from the end."""
    if path is None:
        return None
    try:
        for n, line in enumerate(_lines_from_end(Path(path))):
            if n >= scan:
                return None
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") not in ACTIVITY or d.get("isSidechain"):
                continue
            if d.get("type") != "assistant" or not d.get("isApiErrorMessage"):
                return None
            return {"uuid": d.get("uuid"), "at": d.get("timestamp"), "error": d.get("error"),
                    "text": _text_of(d).strip(), "status": d.get("apiErrorStatus")}
    except OSError:
        return None
    return None


def gateway_refused(err: dict | None) -> bool:
    """Whether an API error is a 403 from something in front of the API rather than from the API.

    Claude Code files every 403 under authentication_failed and starts its text with "Please run
    /login", also when the refusal came from a proxy or a dropped connection ("API Error: 403
    Attention Required! | Cloudflare", "API Error: 403 The socket connection was closed
    unexpectedly"). The login still works and the refusal passes by itself. The API's own refusals
    carry a JSON body ("API Error: 403 {"type":"error",...}"), and those are not this."""
    if not err or err.get("status") != 403:
        return False
    _, sep, body = str(err.get("text") or "").partition("API Error: 403")
    return bool(sep) and not body.strip().startswith("{")


def stopped_on_api_error(path: Path | None, scan: int = 2000) -> dict | None:
    """The transient API error a conversation stopped on, or None.

    When the connection to the API drops mid-turn ("API Error: Connection lost mid-response"), the
    session waits at its prompt as if it had finished (newest_api_error). This answers that error
    when it is transient: the text starts with "API Error:" and the kind is not one of NOT_TRANSIENT,
    or it is a 403 from in front of the API (gateway_refused).
    A usage limit ("You've hit your session limit"), a prompt that is too long, billing or an expired
    login are not, since asking again cannot help."""
    err = newest_api_error(path, scan)
    if gateway_refused(err):
        return err
    if not err or not err["text"].startswith("API Error:") or err["error"] in NOT_TRANSIENT:
        return None
    return err


def stopped_on_login_error(path: Path | None, scan: int = 2000, *,
                           since: dt.datetime | None = None) -> dict | None:
    """The login error a conversation stopped on ("Login expired · Please run /login"), or None.

    A session whose login expired or was revoked ends every turn this way and answers nothing until
    it is signed in again, and a running session does not read a login put back after it signed
    itself out: it needs a restart. Answers newest_api_error's record when its kind is
    authentication_failed, except a 403 from in front of the API (gateway_refused), which passes by
    itself. login_lost reads the same from a screen; this needs no terminal.

    A restart resumes the same conversation, so its old login error stays in the transcript for ever
    when nothing newer was said. `since` (a timezone-aware time, such as when the session's process
    started) makes an error recorded before it no answer: the session has read the login afresh
    since. An error whose time cannot be read counts, because it cannot be shown to be old.

    None too when a system record after the error says Remote Control is active again: the bridge
    starts only on a working login, so the session was signed in again (a restart, or /remote-control
    after the login was put back) and only has had no new turn since. Such a session takes messages,
    and reading it as signed out holds them and raises a lost login nobody can clear."""
    err = newest_api_error(path, scan)
    if not err or err["error"] != "authentication_failed" or gateway_refused(err):
        return None
    if since is not None:
        try:
            at = dt.datetime.fromisoformat(str(err.get("at")).replace("Z", "+00:00"))
        except ValueError:
            at = None
        if at is not None and at.tzinfo is not None and at < since:
            return None
    return None if _rc_active_after(path, err.get("uuid"), scan) else err


def _rc_active_after(path: Path | None, uuid: str | None, scan: int) -> bool:
    """Whether a system record newer than the record `uuid` says Remote Control is active. False when
    `uuid` is empty: without it the error's place in the transcript is unknown, and an active record
    from before the error must not clear it."""
    if not uuid:
        return False
    try:
        for n, line in enumerate(_lines_from_end(Path(path))):
            if n >= scan:
                return False
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("uuid") == uuid:
                return False
            if d.get("type") == "system" and str(d.get("content") or "").startswith(RC_ACTIVE):
                return True
    except OSError:
        return False
    return False


def continue_after_error(err: dict | None, answered: str | None, told: int, *,
                         recent: float = 3600, forgotten: float = 86400,
                         max_per_hour: int = 3) -> tuple[str, str]:
    """Pure. Whether to tell a session stopped on a transient API error to continue:
    ("tell", why), ("stuck", why) when telling it again would not help and a person should look, or
    ("nothing", why). `err` is stopped_on_api_error's answer with an `age` in seconds added;
    `answered` is the error uuid it was last told to continue after; `told` how many times it was
    told in the last hour. An error older than `recent` is stuck (the work may have moved on), one
    older than `forgotten` is nothing (left that way on purpose), and each error is answered once."""
    if not err:
        return "nothing", "its last turn did not stop on a transient API error"
    age = float(err["age"])
    if age > forgotten:
        return "nothing", "it stopped on an API error over a day ago and was left that way"
    if age > recent:
        return "stuck", f"it stopped on an API error {int(age // 60)} minutes ago"
    if answered == err.get("uuid"):
        return "nothing", "it was already told to continue after this error"
    if told >= max_per_hour:
        return "stuck", f"it was told to continue {told} times in the last hour and stopped again"
    return "tell", f"it stopped on: {err.get('text')}"


def transcript_of(chat_id: str, projects: Path = PROJECTS) -> Path | None:
    """The transcript of a conversation, in whichever project folder holds it (newest if several)."""
    hits = list(projects.glob(f"*/{chat_id}.jsonl"))
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


#: transcript records that mean the conversation moved: a message, or one typed and queued
ACTIVITY = {"user", "assistant", "queue-operation"}


def _local_command(d: dict) -> bool:
    """A record of a slash command run inside Claude Code, or of its output."""
    if d.get("type") != "user":
        return False
    c = (d.get("message") or {}).get("content")
    if isinstance(c, list):
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return isinstance(c, str) and c.lstrip().startswith(("<command-name>", "<local-command-"))


#: Claude Code's own id for the note a resumed session writes about the tasks a restart stopped
ORPHAN_SUMMARY = "__orphan_summary__"


#: the words of the note about one single task, which carries no ORPHAN_SUMMARY (seen in 2.1.358)
ORPHAN_WORDS = "before the previous session ended"


def _resume_note(d: dict) -> bool:
    """Whether a record is a resumed session's note of the background tasks the restart stopped (a
    task notification naming ORPHAN_SUMMARY or saying ORPHAN_WORDS, or a user record that Claude Code
    marks `queueTranscriptOnly`), or the dequeue of a queued message, whose own user record follows it.
    A resume writes these and starts no turn. The queued notice of a task that was killed is the same:
    an exit writes it while it ends the tasks, and in a session that goes on its user record follows."""
    if d.get("type") == "queue-operation" and d.get("operation") == "dequeue":
        return True
    if d.get("queueTranscriptOnly") is True:
        return True
    body = d.get("content") if d.get("type") == "queue-operation" else (d.get("message") or {}).get("content")
    if isinstance(body, list):
        body = " ".join(str(x.get("text") or x.get("content") or "") for x in body if isinstance(x, dict))
    if not isinstance(body, str) or not body.lstrip().startswith("<task-notification>"):
        return False
    if d.get("type") == "queue-operation" and "<status>killed</status>" in body:
        return True
    return ORPHAN_SUMMARY in body or ORPHAN_WORDS in body


def _moves(d) -> bool:
    """A record that means the conversation moved: a message, or one typed and queued."""
    if not isinstance(d, dict) or d.get("type") not in ACTIVITY:
        return False
    # a compaction writes a user record ("This session is being continued ...") with no turn
    # around it, so counting it made an idle chat look busy for ever
    if d.get("isCompactSummary") or d.get("isVisibleInTranscriptOnly"):
        return False
    # a local slash command (/reload-plugins, /model ...) is recorded as user records and starts no
    # turn, so nothing ends it: a refresh that ran one made every chat it refreshed look busy from
    # then on. A command that does start a turn is still seen, through the assistant records that
    # follow it.
    # A resumed session's note of the background tasks the restart stopped is the same: it is written
    # as a queued message and a user record, and no turn follows it.
    return not (d.get("isMeta") or _local_command(d) or _resume_note(d))


def last_message(path: Path | None, scan: int | None = None) -> dict | None:
    """The newest record in which the conversation moved (a message, or one typed and queued), or
    None when there is none or the file cannot be read.

    Read from the end, past the bookkeeping Claude Code appends after a turn ended, so a transcript
    whose last line is not a message still answers. A subagent's own transcript is read the same
    way: every record in it is marked `isSidechain`, and none is skipped for that. At most `scan`
    lines are read from the end when it is given."""
    if path is None:
        return None
    try:
        for n, line in enumerate(_lines_from_end(Path(path))):
            if scan is not None and n >= scan:
                return None
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if _moves(d):
                return d
    except OSError:
        return None
    return None


def last_activity(path: Path | None, first: int = 262144, cap: int = 64 << 20) -> dt.datetime | None:
    """When the conversation last moved: the newest message record in the transcript.

    Not the file's modification time: Claude Code appends bookkeeping after a turn has ended, so
    an idle chat's file keeps being touched. And not only the last few hundred kilobytes: a large
    transcript can end in megabytes of bookkeeping, so the tail read grows until a message is
    found or `cap` is reached."""
    if path is None:
        return None
    size = first
    try:
        total = path.stat().st_size
    except OSError:
        return None
    while True:
        try:
            with open(path, "rb") as f:
                f.seek(max(0, total - size))
                lines = f.read(min(size, total)).splitlines()
        except OSError:
            return None
        if size < total:
            lines = lines[1:]          # the first line of a window may be cut
        for raw in reversed(lines):
            if b'"timestamp"' not in raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if _moves(d) and d.get("timestamp"):
                try:
                    return dt.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00"))
                except ValueError:
                    continue
        if size >= total or size >= cap:
            return None
        size *= 4


def seconds_since_input(*, env: Mapping[str, str] | None = None) -> float | None:
    """The Mac's own count since the last keyboard, mouse or trackpad event (IOHIDSystem)."""
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem"], capture_output=True,
                             text=True, timeout=10, env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    vals = [int(m) for m in re.findall(r'"HIDIdleTime" = (\d+)', out)]
    return min(vals) / 1e9 if vals else None


def front_app(*, bundle_id: bool = False, env: Mapping[str, str] | None = None) -> str | None:
    """The name of the application in front, or its bundle id (e.g. "com.googlecode.iterm2").

    `lsappinfo` asks LaunchServices, so it needs no Automation grant and always gives a fresh
    answer. ⚠ AppKit's frontmostApplication does not: inside one process with no run loop it keeps
    its first answer (measured 2026-10-11, it still said Brave after Finder had come forward). On a
    locked screen the app in front is com.apple.loginwindow."""
    field, key = ("bundleid", "CFBundleIdentifier") if bundle_id else ("name", "LSDisplayName")
    try:
        asn = subprocess.run(["/usr/bin/lsappinfo", "front"], capture_output=True, text=True,
                             timeout=5, env=env).stdout.strip()
        if not asn:
            return None
        out = subprocess.run(["/usr/bin/lsappinfo", "info", "-only", field, asn],
                             capture_output=True, text=True, timeout=5, env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(rf'"{key}"="([^"]*)"', out)
    return m.group(1) if m else None


def process_args(pid: int, *, env: Mapping[str, str] | None = None) -> str:
    """A process's command line, as ps prints it (without quoting)."""
    try:
        return subprocess.run(["/bin/ps", "-o", "args=", "-p", str(pid)], capture_output=True,
                              text=True, timeout=5, env=env).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def process_folder(pid: int, *, env: Mapping[str, str] | None = None) -> str | None:
    """The folder a process runs in, or None when it cannot be read.

    Linux names it in /proc, with " (deleted)" after a folder that was removed; macOS's kernel names it
    (`proclist.folder`), and elsewhere lsof, and both keep naming the path after the folder is removed. All
    answer the path, so a folder made again at that path is the one a `cd` reaches."""
    try:
        return os.readlink(f"/proc/{int(pid)}/cwd").removesuffix(" (deleted)")
    except (OSError, ValueError):
        pass
    if (known := proclist.folder(int(pid))) is not None:
        return known
    lsof = shutil.which("lsof", path=(env or os.environ).get("PATH", "") + ":/usr/sbin:/usr/bin")
    if not lsof:
        return None
    try:
        out = subprocess.run([lsof, "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, check=False,
                             text=True, timeout=5, env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return next((line[1:] for line in out.splitlines() if line.startswith("n") and len(line) > 1), None)


def _wait(pred: Callable[[], bool], seconds: float, step: float = 2.0) -> bool:
    """`pred()` became true within `seconds`.

    It waits on the condition through `waiting.until`, which tests the condition before waiting at all
    and then grows its gap, so a chat that comes back quickly is noticed in a tenth of a second rather
    than at the end of a fixed step.

    ⭐ The gaps here are much longer than `until`'s own defaults, and deliberately so. These conditions
    run a process or read a terminal's screen, so testing one is not cheap, and checking a 90 second
    wait thousands of times would cost far more than the waiting. Starting at a tenth of a second and
    growing to `step` tests it about as many times as the fixed step did, while noticing a quick
    answer twenty times sooner.

    ⛔ The deadline is monotonic, where this used to take it from the wall clock. A wall-clock deadline
    moves when the machine's clock is corrected, so a wait could end early or run long for a reason
    that had nothing to do with what it waited for.

    A reading that times out (`TimeoutError`, as `inject.tmux_sessions` raises for a tmux server that
    has not answered) counts as "not yet", and the wait goes on to its own deadline. A restart waits
    here after it has ended the chat's process, so letting a slow reading end the wait would leave the
    chat stopped and not resumed. Every other error, a missing program included, is raised as before.
    """
    def holds() -> bool:
        try:
            return pred()
        except TimeoutError:
            return False

    return bool(_waiting.until(holds, most=seconds, first=0.1, step_max=step))


def restart_iterm(pid: int, session_id: str, cwd: str, chat_id: str, *,
                  env: Mapping[str, str] | None = None, stop_s: float = 30,
                  back_s: float = 90, choose_mode=None) -> tuple[bool, str]:
    """End the chat in an iTerm2 session and resume the same conversation there.

    The permission mode is read from the footer and the start flags from the process, the process
    gets SIGTERM, and once the session is back at a shell the resume line is typed into it. The
    answer is (back at Claude's prompt, what happened). `choose_mode(seen)` turns the mode read from
    the footer (None when it shows none) into the one the chat comes back in, for a supervisor
    whose rule is not "the mode it was in" (keep plan mode, say, and bring every other chat back in
    one mode); without it the chat comes back in the mode it was in."""
    mode = permission_mode(screen_of("iterm", session_id, env=env))
    if choose_mode is not None:
        mode = choose_mode(mode)
    args = process_args(pid, env=env)
    transcript = transcript_of(chat_id)
    rc = remote_control_of(transcript) or None
    model, effort = model_of(transcript)
    name = title_of(transcript)   # a rename after the start is kept, not undone by the old -n
    try:
        end_chat_process(int(pid))
    except (OSError, TypeError, ValueError) as e:
        return False, f"could not end the Claude process: {e}"

    def session():
        return _inject.iterm_sessions(env=env).get(session_id)

    def at_shell():
        s = session()
        return s is not None and not _inject.looks_like_claude("iterm", s)

    if not _wait(at_shell, stop_s):
        return False, f"Claude did not stop within {int(stop_s)} seconds of being asked to"
    cmd = resume_line(args, chat_id, mode, remote_control=rc, model=model, effort=effort, name=name,
                      ultracode=ultracode_of(transcript))
    ok, detail = _inject.send_iterm(session_id, f"cd {shlex.quote(cwd)} && {cmd}", True, env=env)
    if not ok:
        return False, f"could not type the resume command ({detail})"

    def back():
        s = session()
        return s is not None and _inject.looks_like_claude("iterm", s)

    return _wait(back, back_s), f"iTerm session {session_id} resumed"


def restart_tmux(pid: int, name: str, chat_id: str, *, command: str | None = None,
                 env: Mapping[str, str] | None = None, stop_s: float = 30,
                 back_s: float = 90, cwd: str | None = None) -> tuple[bool, str]:
    """End the chat in tmux session `name` and resume the same conversation INSIDE ITS OWN PANE.

    The pane's shell outlives Claude (`chat.new` and `restart_into_tmux` both start a shell and type
    claude into it), so the session, the terminal showing it and its desktop all stay as they are.
    ⛔ This used to end the session and start a new one, which opened a new window for a chat that
    had been shown in a tab the person chose (2026-10-11). `command` is the resume line when the
    caller knows better (a chat on a local model); by default it is built from the process.

    The resume line is typed after `cd <folder> &&`, as `restart_iterm` does, where the folder is `cwd`
    or, when that is not given, the one the Claude process runs in. A pane's shell keeps the folder it
    entered, so when that folder was deleted and made again at the same path, `claude --resume` typed
    there exits at once ("The current directory no longer exists") and the chat is left at a shell
    prompt. And when no folder is at that path any more, nothing is ended: a resume could not start."""
    folder = cwd or process_folder(pid, env=env)
    if folder is not None and not os.path.isdir(folder):
        return False, (f"the folder {folder} that {name} runs in no longer exists, so Claude was left "
                       f"running: a resume could not start there")
    if command is None:
        mode = permission_mode(screen_of("tmux", name, env=env))
        transcript = transcript_of(chat_id)
        rc = remote_control_of(transcript) or None
        model, effort = model_of(transcript)
        # the title the chat has now: a rename after the start is kept, not undone by the old -n
        command = resume_line(process_args(pid, env=env), chat_id, mode, remote_control=rc,
                              model=model, effort=effort, name=title_of(transcript),
                              ultracode=ultracode_of(transcript))
    try:
        end_chat_process(int(pid))
    except (OSError, TypeError, ValueError) as e:
        return False, f"could not end the Claude process in {name}: {e}"

    def pane():
        return _inject.tmux_sessions(env=env).get(name)

    if not _wait(lambda: pane() is not None and not _inject.looks_like_claude("tmux", pane()), stop_s):
        return False, f"Claude did not stop in {name} within {int(stop_s)} seconds"
    line = f"cd {shlex.quote(folder)} && {command}" if folder is not None else command
    ok, how = _inject.send_tmux(name, line, True, env=env)
    if not ok:
        return False, f"could not type the resume line into {name} ({how})"
    if not _wait(lambda: pane() is not None and _inject.looks_like_claude("tmux", pane()), back_s):
        return False, f"{name} did not come back to Claude within {int(back_s)} seconds"
    return True, f"tmux {name} resumed in its own pane"


def tmux_name(title: str | None, chat_id: str) -> str:
    """The tmux session for a chat: claude-<its title>, or claude-<the start of its id>. Only
    letters, digits, - and _, because tmux reads . and : in a target."""
    return "claude-" + re.sub(r"[^A-Za-z0-9_-]", "-", title or chat_id[:8] or "chat")


def restart_into_tmux(pid: int, session_id: str, cwd: str, chat_id: str, *,
                      title: str | None = None, cc: bool = False,
                      env: Mapping[str, str] | None = None, stop_s: float = 30,
                      back_s: float = 90) -> tuple[bool, dict]:
    """Move a chat that runs in an iTerm2 tab into a tmux session shown in THAT SAME TAB.

    It is a restart with a different last line: the mode and flags are read, Claude gets SIGTERM,
    and once the tab is back at its shell one line (`chat.attach_line`) starts the session, resumes
    the conversation in it and attaches the tab. No window is made or moved. The caller decides
    whether the chat may be touched (`ready`, `may_be_typing`). Refused when the running tmux
    server cannot script iTerm2 (`chat.server_context`), because the chat would lose iTerm2's
    permissions. Remote Control comes back named after the chat, since a chat in tmux is reached
    by name. The answer is (moved, detail): "tmux", "tab" and "shown", or "step" and "why"."""
    context = _chat.server_context(env=env)
    if context not in ("none", "iterm"):
        return False, {"step": "check", "why": f"the tmux server cannot script iTerm2 ({context}), "
                                               "so the chat would lose iTerm2's permissions"}
    title = title or title_of(transcript_of(chat_id))
    name = tmux_name(title, chat_id)
    if name in _inject.tmux_sessions(env=env):
        return False, {"step": "check", "why": f"a tmux session called {name} already exists"}
    mode = permission_mode(screen_of("iterm", session_id, env=env))
    model, effort = model_of(transcript_of(chat_id))
    command = resume_line(process_args(pid, env=env), chat_id, mode, remote_control=title or True,
                          model=model, effort=effort, ultracode=ultracode_of(transcript_of(chat_id)))
    try:
        end_chat_process(int(pid))
    except (OSError, TypeError, ValueError) as e:
        return False, {"step": "stop", "why": f"could not end the Claude process: {e}"}

    def at_shell():
        s = _inject.iterm_sessions(env=env).get(session_id)
        return s is not None and not _inject.looks_like_claude("iterm", s)

    if not _wait(at_shell, stop_s):
        return False, {"step": "stop", "why": f"Claude did not stop within {int(stop_s)} seconds"}
    sent, how = _inject.send_iterm(session_id, _chat.attach_line(cwd, name, command, cc), True, env=env)
    if not sent:
        return False, {"step": "type", "why": f"could not type into the tab ({how})"}

    def back():
        s = _inject.tmux_sessions(env=env).get(name)
        return s is not None and _inject.looks_like_claude("tmux", s)

    if not _wait(back, back_s):
        return False, {"step": "resume", "tmux": name,
                       "why": f"the chat did not come back in tmux within {int(back_s)} seconds"}
    return True, {"tmux": name, "tab": session_id, "shown": "iTerm tmux mode" if cc else "plain tmux"}
