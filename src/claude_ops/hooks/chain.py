"""Run several tool hooks in one interpreter, in order (a hook chain).

Claude Code starts one process for every hook command that matches a tool call. With half a dozen
Python hooks on Bash, every Bash call starts half a dozen interpreters, each importing the same
modules, before the command runs. On a machine with many busy sessions that is a real share of the
CPU. The chain is one settings.json entry that reads the call once and runs the same hooks in one
interpreter:

- a `module` step imports a hook module and calls its `main` with the step's `args`, with the call on
  standard input, as Claude Code would run it. A module that exits 2 with a reason starting with
  "Blocked:" refuses the call: the chain stops there and refuses with that reason. A module whose
  JSON answer denies the call (`hookSpecificOutput.permissionDecision` "deny") stops it the same way.
  Anything else lets the call go on to the next step.
- a `command` step runs a program (a shell hook, for example) with the call on its standard input,
  after the steps before it allowed the call. Its exit 2 refuses only when its text starts with
  "Blocked:", because exit 2 is also how a broken interpreter fails. What it prints on standard
  output (an `updatedInput`, for example) is passed on.
- a step that changes the call (an `updatedInput` in its answer) changes it for the steps after it:
  they read the changed input, so a later check judges what will run, and a later rewrite builds on
  the earlier one. The chain answers with the last `updatedInput`, which holds every change.
- each step names the tools it applies to (`tools`, a regular expression matched against the whole
  tool name, as settings.json's `matcher` is) and, optionally, the hook events (`events`).

A command step finds the module steps that already ran and allowed the call in the environment
variable CLAUDE_OPS_CHAIN_PASSED (their module names, comma separated), so a shell hook that would
start one of them itself can skip it.

The file is `--config`, else `CLAUDE_OPS_HOOK_CHAIN_CONFIG`, else
`~/.config/claude-ops/hook-chain.json`:

    {"steps": [
      {"module": "claude_ops.hooks.no_session_links", "tools": "Bash|Write|Edit|MultiEdit|mcp__github__.*"},
      {"module": "claude_ops.hooks.plain_voice", "args": ["--config", "~/.config/claude-ops/plain-voice.json"],
       "tools": "Bash|mcp__github__.*"},
      {"command": ["~/.claude/hooks/rewrite.sh"], "tools": "Bash", "timeout": 10}
    ]}

A step is broken when its module cannot be imported or raises, when its `main` says that it could not judge the
call (`claude_ops.hooks.ending`, which every judging hook here uses), when its command cannot start or runs past
its `timeout`, when either exits 2 without a "Blocked:" reason, and when the file its own `--config` names is
missing or is no JSON and the step refused nothing without it. A broken step is skipped, because a broken hook
must never stop all work. A skipped check looks the same as one that found nothing, so two
things say that it was skipped:

- the chain leaves a note, one line for each skipped call, in the file `<step>.log` of `--state`, else
  `CLAUDE_OPS_HOOK_CHAIN_STATE`, else a folder of this config file's own in `~/.local/state/claude-ops/hook-chain`,
  so a trial with a copy of the settings never writes into the notes of the chain that guards the sessions. A line
  holds the time and the kind of error, never the call. The first call the step judges again adds a line that says so, and a note
  that has said so for a week is removed. `--broken` prints what the notes say as JSON, one object for each
  step, and `broken(folder)` returns it.
- a step can name the calls that must not go on without it:

      {"module": "claude_ops.hooks.public_voice", "tools": "Bash|Write|mcp__github__.*",
       "when_broken": {"tools": "Bash|mcp__github__.*", "input": "\\bgit push\\b|\\bgh (pr|issue) create\\b"}}

  While that step is broken, a call whose tool matches `tools` and whose input has a text that `input`
  finds is refused, and every other call goes on, so a session can still repair the step. Each of the two
  is optional, and without them the step's own `tools` decide. A list of such objects refuses what any of
  them names, for a step that guards one set of words in a shell command and another in an MCP call.

A step with `off` in it is not run, and it keeps its place and its settings in the file. That is the way out when a
check refuses what it should let through. `claude-ops chain-step` (`claude_ops.chain_step`) writes it, with the time
and the reason, takes it away again, and lists the steps:

    claude-ops chain-step off held_devices --why "it refuses a call the person allowed"
    claude-ops chain-step on held_devices

`--broken` names each step that is out too, not as broken, with `out` holding since when and why, so whatever reads
it can say that a check was forgotten. `taken_out(argv)` returns the same. A step with `keep` in it, a sentence that
says who may lift it, is one that `chain-step off` refuses with that sentence:

      {"module": "claude_ops.hooks.mail_guard", "tools": "mcp__gmail__.*", "keep": "Only the person takes this out."}

Claude Code ends a hook that runs past the `timeout` in settings.json, and the call then goes on with nothing
checked. So the chain keeps its own time. It stops by itself `limit_s` seconds after its process began (24 when
the file does not say, for a hook timeout of 30; keep it some seconds below yours), which counts the time a busy
machine needs to start Python. The steps whose `when_broken` names the call run first. When one of them has not
answered by then, the call is refused with words that say so and ask to run it again. Every other call goes on,
with a note under the name `chain` that says which steps had no time. A step that changes the call after such a
step has judged it makes that step judge it again.

    {"limit_s": 24, "steps": [...]}

One slow step can take the time of all others. So a step may have a limit of its own, `step_s`. When it has not answered
by then, the others judge first, and it judges the call again from the beginning with all the time that is left. That
happens to one step of a call at most, never to one whose `when_broken` names the call, and not when no other waits.

      {"module": "claude_ops.hooks.helper_acts", "step_s": 5}

Give it only to a step that leaves nothing behind when it is ended, since it begins twice: none that refuses a call only
the first time, and none that sets a timer of its own.

Each call the chain refused leaves one line in the file `refusals.jsonl` of the same folder, so that a refusal that
happened can be told from the same words in a document or a test, and counted. A line is a JSON object with the time
(`at`), the `step`, the `kind` ("judged" for a step that said no, "broken" and "no time" for a call that must not go
on without a step), the `tool`, the `session`, the id of the `call` and the plain words the reason begins with (`why`). They
stop at the first quote mark, path or number, and the call itself is never written, because it can hold a password.
The session's transcript has it, under that id. A call without a session or an id was no tool call of a session.
The folder keeps the newest two files of 1 MB. `--refusals` prints the lines, and `--since` leaves out what came
before a time, in seconds since 1970. `refusals(folder, since)` returns them.

The steps load one after the other. When this package runs from a git checkout that a deployment moves meanwhile, a call
that began before the move keeps the old version of every step (`claude_ops.one_version`), so it never meets half of each.

When the config file cannot be read, the chain runs the last copy it could read, which it keeps in the same
folder, and leaves a note under the name `config`. Without such a copy nothing is checked. To switch the
chain off, give it an empty list of `steps` or take it out of settings.json.

    python3 -P -m claude_ops.hooks.chain [--config FILE] [--state DIR] [--broken | --refusals [--since SECONDS]]
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import importlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time
import zlib
from typing import NamedTuple

from . import ending

DEFAULT_CONFIG = "~/.config/claude-ops/hook-chain.json"
PASSED_ENV = "CLAUDE_OPS_CHAIN_PASSED"
STATE_ENV = "CLAUDE_OPS_HOOK_CHAIN_STATE"
WORKS = "works-again"
NOTE_MAX = 64 * 1024                 # a note is cut here, so a step nobody repairs cannot fill the disk
NOTE_LINES = 200                     # and keeps this many of its newest lines
NOTE_KEEP_S = 7 * 86400              # how long a note stays once its step works again
REFUSED = "refusals.jsonl"           # one line for each refused call, never read by `broken`, which reads *.log
REFUSED_MAX = 1024 * 1024            # a file this long becomes the older one, and the one before it goes
WHY_MAX = 200                        # how much of a reason a line holds
#: whole words of letters only (an apostrophe or a hyphen may stand inside one) with plain punctuation around them
PLAIN_WORDS = re.compile(r"(?:\(?[^\W\d_]+(?:['\u2019-][^\W\d_]+)*[.,;:!?)]*(?:\s+|$))*")


LIMIT_S = 24.0                       # how long the steps may take, some seconds below a hook timeout of 30
STARTED = time.time()
GIT_S = 5.0                          # and how much of it git may take to give the steps their old version, all together


class OutOfTime(BaseException):
    """The chain's own time is over. Not an Exception, so a step that catches every error does not catch this."""


class StepSlow(BaseException):
    """The step has had its own limit, and the chain has time left. Not an Exception either."""


class Clock:
    """Ends the step that runs when the chain's time is over, by an alarm of this process. `share` gives the next step a
    shorter time, and `whole` takes that back."""

    def __init__(self, seconds: float):
        self.over = self.slow = self._sharing = False
        self._before = None
        self._end = time.monotonic() + seconds
        if seconds <= 0:
            self.over = True
            return
        with contextlib.suppress(ValueError):                  # only the main thread can set one
            self._before = signal.signal(signal.SIGALRM, self._ring)
            signal.setitimer(signal.ITIMER_REAL, seconds)

    def _ring(self, *_: object) -> None:
        left = self._end - time.monotonic()
        if left > 0.005:
            signal.setitimer(signal.ITIMER_REAL, left)
            if self._sharing:
                self._sharing, self.slow = False, True
                raise StepSlow
            return
        self.over = True
        raise OutOfTime

    def share(self, seconds: float) -> None:
        if self._before is not None and 0 < seconds < self._end - time.monotonic():
            self._sharing = True
            signal.setitimer(signal.ITIMER_REAL, seconds)

    def whole(self) -> None:
        """The step has ended. When its own alarm rang, `slow` stays true until it is asked for."""
        if self._sharing:
            self._sharing = False
            signal.setitimer(signal.ITIMER_REAL, max(self._end - time.monotonic(), 0.001))

    def stop(self) -> None:
        if self._before is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._before)
            self._before = None


def process_age() -> float:
    """The seconds since this process began. On a busy machine the interpreter alone can take many seconds to start,
    and the timeout of the hook counts them. When the system does not say, the seconds since this module was read."""
    began = STARTED
    with contextlib.suppress(Exception):
        if sys.platform == "darwin":
            import ctypes
            info = ctypes.create_string_buffer(136)            # struct proc_bsdinfo, which ends in the start time
            if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo(os.getpid(), 3, ctypes.c_uint64(0), info, 136) == 136:
                began = int.from_bytes(info.raw[120:128], sys.byteorder) + int.from_bytes(info.raw[128:136], sys.byteorder) / 1e6
        else:
            with open("/proc/self/stat") as f, open("/proc/uptime") as up:
                ticks = float(f.read().rsplit(")", 1)[1].split()[19])
                began = time.time() - float(up.read().split()[0]) + ticks / os.sysconf("SC_CLK_TCK")
    return max(0.0, time.time() - began)


class Broken(NamedTuple):
    """A step that could not judge the call, and the kind of error."""
    why: str


def _option(argv: list[str], name: str) -> str | None:
    found = None
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            found = argv[i + 1]
    return found


def config_path(argv: list[str]) -> str:
    """The whole path of the config file, from `--config`, the environment or the default."""
    return os.path.abspath(os.path.expanduser(
        _option(argv, "--config") or os.environ.get("CLAUDE_OPS_HOOK_CHAIN_CONFIG") or DEFAULT_CONFIG))


def state_dir(argv: list[str]) -> str:
    """The folder of the notes, from `--state`, the environment, or the default one of this config file.

    Two chains with the same steps would read as one in a shared folder: a trial whose copied settings are gone
    marks the live checks as broken, and its next good call says that a broken live check works again."""
    given = _option(argv, "--state") or os.environ.get(STATE_ENV)
    if given:
        return os.path.expanduser(given)
    path = config_path(argv)
    base = os.environ.get("XDG_STATE_HOME") or os.path.join("~", ".local", "state")
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.splitext(os.path.basename(path))[0])[:60]
    return os.path.expanduser(os.path.join(base, "claude-ops", "hook-chain", f"{name}-{zlib.crc32(path.encode()):08x}"))


def _every_step(text: str) -> list[dict]:
    steps = json.loads(text)["steps"]
    if not isinstance(steps, list):
        raise TypeError("steps is not a list")
    return [s for s in steps if isinstance(s, dict)]


def _steps(text: str) -> list[dict]:
    """The steps that run."""
    return [s for s in _every_step(text) if not s.get("off")]


def _kept(state: str, path: str) -> str:
    """Where the last readable text of the config file `path` is kept."""
    return os.path.join(state, f"config-{zlib.crc32(path.encode()):08x}.json")


def taken_out(argv: list[str]) -> list[dict]:
    """The steps the config file holds that do not run, because `off` is in them: each one's `step` name, `since` when,
    in seconds since 1970, and `why`. A time or a reason that the file does not say is None. A file that cannot be read
    is answered from its last readable text, as the chain itself runs."""
    path = config_path(argv)
    for p in (path, _kept(state_dir(argv), path)):
        try:
            with open(p) as f:
                steps = _every_step(f.read())
        except (OSError, ValueError, TypeError, KeyError):
            continue
        return [{"step": step_name(s), **_off(s["off"])} for s in steps if s.get("off")]
    return []


def _off(off: object) -> dict:
    said = off if isinstance(off, dict) else {"why": off}
    since = None
    with contextlib.suppress(ValueError, TypeError):
        if "since" in said:
            # Python 3.9 and 3.10 read a zone only as +02:00, so +0200 and Z are written that way first
            at = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", re.sub(r"Z$", "+00:00", said["since"]))
            since = int(datetime.datetime.fromisoformat(at).timestamp())
    why = said.get("why")
    return {"since": since, "why": why if isinstance(why, str) else None}


def _limit(text: str) -> float:
    n = json.loads(text).get("limit_s")
    return float(n) if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0 else LIMIT_S


def _own_limit(step: dict) -> float:
    n = step.get("step_s")
    return float(n) if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0 else 0.0


def config(argv: list[str], state: str | None = None) -> list[dict]:
    """The steps, as `settings` reads them."""
    return settings(argv, state)[0]


def settings(argv: list[str], state: str | None = None) -> tuple[list[dict], float]:
    """(the steps, how many seconds they may take), from `--config`, the environment or the default file; [] when none is readable. With `state`
    the last readable text is kept there, and a file that cannot be read is answered from it, with a note."""
    path = config_path(argv)
    kept = state and _kept(state, path)
    try:
        with open(path) as f:
            text = f.read()
        steps = _steps(text)
    except (OSError, ValueError, TypeError, KeyError) as e:
        if not kept:
            return [], LIMIT_S
        if isinstance(e, FileNotFoundError) and not os.path.exists(kept):
            return [], LIMIT_S                # a chain nobody configured is not a broken one
        note(state, "config", type(e).__name__)
        try:
            with open(kept) as f:
                text = f.read()
            return _steps(text), _limit(text)
        except (OSError, ValueError, TypeError, KeyError):
            return [], LIMIT_S
    if kept:
        works(state, "config")
        with contextlib.suppress(OSError):
            if not _same(kept, text):
                _write(kept, text)
    return steps, _limit(text)


def _same(path: str, text: str) -> bool:
    try:
        with open(path) as f:
            return f.read() == text
    except FileNotFoundError:
        return False


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def step_name(step: dict) -> str:
    """The module's name, or the file name of the command's program."""
    cmd = step.get("command")
    return str(step.get("module") or os.path.basename(str(cmd[0] if isinstance(cmd, list) and cmd else cmd or "")) or "step")


def _note_file(state: str, name: str) -> str:
    return os.path.join(state, re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:120] + ".log")


def note(state: str | None, name: str, why: str) -> None:
    """One line, the time and the kind of error, in the note of the step `name`. Never raises."""
    if not state:
        return
    path = _note_file(state, name)
    with contextlib.suppress(OSError):
        os.makedirs(state, exist_ok=True)
        with open(path, "a") as f:
            f.write(f"{time.time():.0f} {re.sub(r'[^A-Za-z0-9_. -]', '_', why)[:80]}\n")
            size = f.tell()
        if size > NOTE_MAX:
            with open(path) as f:
                lines = f.read().splitlines()
            since = 1 + max((i for i, ln in enumerate(lines[:-1]) if ln.endswith(f" {WORKS}")), default=-1)
            start = lines[since:since + 1] if since < len(lines) - NOTE_LINES else []     # when it broke stays known
            _write(path, "\n".join([*start, *lines[-NOTE_LINES:]]) + "\n")


def works(state: str | None, name: str, noted: set[str] | None = None) -> None:
    """The step `name` judged a call: say so once in its note when it has one, and remove a note that has said so
    for a week. `noted` is the folder's listing, so that a step without a note costs nothing."""
    if not state:
        return
    path = _note_file(state, name)
    if noted is not None and os.path.basename(path) not in noted:
        return
    with contextlib.suppress(OSError, ValueError, IndexError):
        with open(path) as f:
            last = f.read().rstrip("\n").rsplit("\n", 1)[-1].split(" ", 1)
        if last[1] != WORKS:
            note(state, name, WORKS)
        elif time.time() - float(last[0]) > NOTE_KEEP_S:
            os.unlink(path)


def broken(state: str, now: float | None = None) -> list[dict]:
    """What the notes in the folder say, one entry for each step: its `step` name, the newest `why`, whether it is
    `broken` still (no call was judged since), `since` when, the time of the `last` skipped call, and how many calls
    were `skipped` since then and in the last hour (`hour`), as far as the note goes back. Times are seconds since 1970."""
    now, out = time.time() if now is None else now, []
    try:
        names = sorted(n for n in os.listdir(state) if n.endswith(".log"))
    except OSError:
        return []
    for n in names:
        lines = []
        with contextlib.suppress(OSError):
            with open(os.path.join(state, n)) as f:
                for ln in f:
                    at, _, why = ln.rstrip("\n").partition(" ")
                    if at.isdigit() and why:
                        lines.append((int(at), why))
        fails = [x for x in lines if x[1] != WORKS]
        if not fails:
            continue
        ended = max((i for i, x in enumerate(lines[:lines.index(fails[-1])]) if x[1] == WORKS), default=-1)
        run = [x for x in lines[ended + 1:] if x[1] != WORKS]      # the skipped calls since it last worked
        out.append({"step": n[:-4], "why": fails[-1][1], "broken": lines[-1][1] != WORKS, "since": run[0][0],
                    "last": fails[-1][0], "skipped": len(run), "hour": sum(now - t <= 3600 for t, _ in fails)})
    return out


def first_words(reason: str) -> str:
    """The plain words a refusal's reason begins with, on one line, and "[...]" for all the rest. It stops at the first
    quote mark of any kind, and at the first word that holds anything but letters (a path, a number, an option), because
    a hook puts parts of the call there and a command can hold a password. The end of a quote is never looked for: a
    quoted line can hold the same quote mark itself."""
    text = " ".join(reason.split()).removeprefix("Blocked:").strip()
    plain = PLAIN_WORDS.match(text)[0].rstrip()
    if len(plain) > WHY_MAX:
        return plain[:WHY_MAX - 3].rstrip() + "..."
    return plain if plain == text else f"{plain} [...]".strip()


def refused(state: str | None, payload: dict, step: str, kind: str, reason: str) -> None:
    """One line about a call that was refused. Never raises, and never holds the call."""
    if not state:
        return
    line = json.dumps({"at": round(time.time(), 3), "step": step, "kind": kind, "tool": payload.get("tool_name"),
                       "session": payload.get("session_id"), "call": payload.get("tool_use_id"),
                       "why": first_words(reason)}) + "\n"
    path = os.path.join(state, REFUSED)
    with contextlib.suppress(OSError):
        os.makedirs(state, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())                         # one write, so two sessions never mix their lines
            if os.fstat(fd).st_size > REFUSED_MAX:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one of them moves it, and the others go on
                if os.path.samestat(os.fstat(fd), os.stat(path)):
                    os.replace(path, path + ".1")
        finally:
            os.close(fd)


def refusals(state: str, since: float = 0) -> list[dict]:
    """The calls refused after `since`, in seconds since 1970, oldest first, as far as the two files go back."""
    out = []
    for name in (REFUSED + ".1", REFUSED):
        with contextlib.suppress(OSError):
            with open(os.path.join(state, name), errors="replace") as f:
                for ln in f:
                    got = _answer(ln)
                    if got and isinstance(got.get("at"), (int, float)) and got["at"] > since:
                        out.append(got)
    return sorted(out, key=lambda r: r["at"])


def applies(step: dict, tool: str, event: str) -> bool:
    try:
        if not re.fullmatch(step.get("tools") or ".*", tool or ""):
            return False
    except re.error:
        return False
    events = step.get("events")
    return not events or event in events


def _code(e: SystemExit) -> int:
    return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)


def _texts(value: object) -> list[str]:
    """Every text in the call's input, however deep."""
    if isinstance(value, str):
        return [value]
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return [t for v in inner for t in _texts(v)]


def must_not_go_on(step: dict, tool: str, tool_input: object) -> bool:
    """Whether `when_broken` names this call, which is then refused while the step cannot judge it."""
    want = step.get("when_broken")
    return any(_names(w, tool, tool_input) for w in (want if isinstance(want, list) else [want]) if isinstance(w, dict))


def _names(want: dict, tool: str, tool_input: object) -> bool:
    try:
        if want.get("tools") and not re.fullmatch(str(want["tools"]), tool):
            return False
        return not want.get("input") or any(re.search(str(want["input"]), t) for t in _texts(tool_input))
    except re.error:
        return False


def unreadable_settings(step: dict) -> str | None:
    """What is wrong with the file the step's own `--config` names, or None. A hook reads a file it cannot use as one
    without rules, so the step would let every call go on and look as if it had judged it."""
    args = [str(a) for a in step.get("args") or []]
    named = _option(args, "--config") or next((a.split("=", 1)[1] for a in args if a.startswith("--config=")), None)
    if not step.get("module") or not named:
        return None
    try:
        with open(os.path.expanduser(named)) as f:
            text = f.read()
        if named.endswith(".json"):
            json.loads(text)
    except (OSError, ValueError) as e:
        return f"its settings cannot be read - {type(e).__name__}"
    return None


def _takes_arguments(main: object) -> bool:
    main = getattr(main, "__wrapped__", main)                  # `ending.ends` puts itself around it
    code = getattr(main, "__code__", None)
    if code is not None:
        return bool(code.co_argcount or code.co_kwonlyargcount or code.co_flags & 0x0C)     # or *args, **kwargs
    import inspect                                              # slow to load, and only a main that is no plain function needs it
    return bool(inspect.signature(main).parameters)


def run_module(name: str, args: list[str], raw: str) -> tuple[int, str, str] | Broken:
    """(exit code, standard output, standard error) of the module's main on this call, or how it broke."""
    saved = sys.stdin, sys.argv
    out, err = io.StringIO(), io.StringIO()
    try:
        mod = importlib.import_module(name)
        sys.stdin, sys.argv = io.StringIO(raw), [name, *args]
        takes_argv = _takes_arguments(mod.main)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = mod.main(list(args)) if takes_argv else mod.main()
            except SystemExit as e:
                rc = _code(e)
        if isinstance(rc, ending.Unjudged):
            return Broken(rc.why)
        return (rc if isinstance(rc, int) else 0), out.getvalue(), err.getvalue()
    except Exception as e:  # noqa: BLE001 - a broken hook must never stop work
        return Broken(type(e).__name__)
    finally:
        sys.stdin, sys.argv = saved


def run_command(step: dict, raw: str, passed: list[str]) -> tuple[int, str, str] | Broken:
    cmd = step.get("command")
    argv = [cmd] if isinstance(cmd, str) else list(cmd or [])
    if not argv:
        return Broken("no module and no command")
    env = {**os.environ, PASSED_ENV: ",".join(passed), **{str(k): str(v) for k, v in (step.get("env") or {}).items()}}
    try:
        p = subprocess.run([os.path.expanduser(a) for a in argv], input=raw, capture_output=True, text=True,
                           env=env, timeout=float(step.get("timeout") or 30))
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return Broken(type(e).__name__)
    return p.returncode, p.stdout, p.stderr


def _answer(text: str) -> dict | None:
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _denies(obj: dict) -> bool:
    out = obj.get("hookSpecificOutput")
    return isinstance(out, dict) and out.get("permissionDecision") == "deny"


def merge(answers: list[dict]) -> dict:
    """One answer from several: later keys win, and additionalContext texts are joined."""
    merged: dict = {}
    for a in answers:
        for k, v in a.items():
            if k == "hookSpecificOutput" and isinstance(v, dict):
                spec = merged.setdefault(k, {})
                for sk, sv in v.items():
                    if sk == "additionalContext" and spec.get(sk):
                        spec[sk] = f"{spec[sk]}\n\n{sv}"
                    else:
                        spec[sk] = sv
            else:
                merged[k] = v
    return merged


def chain(raw: str, steps: list[dict], state: str | None = None, limit: float = LIMIT_S,
          age: float | None = 0.0) -> tuple[int, str, str]:
    """(exit code, standard output, standard error) for the call `raw` through `steps`. `state` is the folder of
    the notes about steps that could not run, and None leaves none. `limit` is how many seconds the
    steps may take, and `age` how many of them have gone by. None counts from the start of this process, which is
    right only for a process that Claude Code started for this one call."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0, "", ""
    if not isinstance(payload, dict):
        return 0, "", ""
    tool, event = str(payload.get("tool_name") or ""), str(payload.get("hook_event_name") or "")
    todo = [i for i, step in enumerate(steps) if applies(step, tool, event)]
    if not todo:
        return 0, "", ""
    guards = {i: must_not_go_on(steps[i], tool, payload.get("tool_input")) for i in todo}
    if age is None:
        age = process_age() if any(guards.values()) else time.time() - STARTED
    run = _Run(raw, payload, steps, state, guards)
    clock = Clock(limit - age)
    late: int | None = None                                     # the step that was put behind the others
    try:
        while todo:
            # the steps this call must not go on without come first, so that a slow one after them costs no check they make
            todo.sort(key=lambda i: (not guards[i], i == late, i))
            if clock.over:
                raise OutOfTime
            at = todo[0]
            judged, streams = None, (sys.stdout, sys.stderr)
            try:
                if late is None and len(todo) > 1 and not guards[at]:
                    clock.share(_own_limit(steps[at]))
                judged = run.ask(at)
                clock.whole()
            except StepSlow:                                    # an answer that was whole when it rang is kept
                pass
            if clock.slow:
                clock.slow = False
                sys.stdout, sys.stderr = streams                # the alarm can ring while the step's output is given back
                late = at
                # what it said on the way out may lack something, and only a refusal is sure
                if judged is None or isinstance(judged, Broken) or judged[0] != 2 or not judged[2].lstrip().startswith("Blocked:"):
                    continue
            got = run.take(at, judged, tool)
            if got is not None:
                clock.stop()
                return got
            if clock.over:                                      # a step that caught even this
                raise OutOfTime
            again = run.changed_by(todo.pop(0), tool)
            todo += [i for i in again if i not in todo]
        clock.stop()
    except OutOfTime:
        first = next((i for i in todo if guards[i]), None)
        clock.stop()
        waiting = step_name(steps[todo[0]]) if todo else "the last step"
        note(state, "chain", f"no time for {waiting}" + (f" and {len(todo) - 1} more" if len(todo) > 1 else ""))
        if first is not None:
            late = step_name(steps[first])
            err = (f"Blocked: the machine was too busy for the check {late} (no answer after "
                   f"{limit:.0f} s), and this call must not go on without it. That says nothing against the call, "
                   "so run the same call again. If it ends the same way, put a long text into a file and name the file.")
            refused(state, payload, late, "no time", err)
            return 2, "", err
    else:
        works(state, "chain", run.noted)
    finally:
        clock.stop()
    return run.answer()


class _Run:
    """One call on its way through the steps: what it says now, and what the steps have answered."""

    def __init__(self, raw: str, payload: dict, steps: list[dict], state: str | None, guards: dict[int, bool]):
        self.raw, self.payload, self.steps, self.state, self.guards = raw, payload, steps, state, guards
        self.answers: dict[int, dict] = {}                      # by the step's place in the settings, as they are merged
        self.plain: dict[int, str] = {}
        self.passed: list[str] = []
        self.judged: list[int] = []
        self.changed = False
        self.noted: set[str] = set()
        if state:
            with contextlib.suppress(OSError):
                self.noted = set(os.listdir(state))

    def ask(self, i: int) -> tuple[int, str, str] | Broken:
        """What this step says of the call as it is now. Nothing is kept of it yet."""
        step = self.steps[i]
        if step.get("module"):
            return run_module(str(step["module"]), [os.path.expanduser(str(a)) for a in step.get("args") or []], self.raw)
        return run_command(step, self.raw, self.passed)

    def take(self, i: int, got: tuple[int, str, str] | Broken, tool: str) -> tuple[int, str, str] | None:
        """The chain's answer when what this step said ends it, else None."""
        step, name = self.steps[i], step_name(self.steps[i])
        if not isinstance(got, Broken) and got[0] == 2 and not got[2].lstrip().startswith("Blocked:"):
            got = Broken("exit 2 without a reason")
        why = None if isinstance(got, Broken) or got[0] == 2 else unreadable_settings(step)
        if why:                                                 # what it knows without them refused nothing
            got = Broken(why)
        self.changed = False
        if isinstance(got, Broken):
            note(self.state, name, got.why)
            if self.guards[i]:
                err = (f"Blocked: the check {name} cannot run ({got.why}), and this call must not go on "
                       f"without it. Run it once more, and repair the check when it ends the same way. Other calls go on.")
                refused(self.state, self.payload, name, "broken", err)
                return 2, "", err
            return None
        works(self.state, name, self.noted)
        rc, out, err = got
        if rc == 2:
            refused(self.state, self.payload, name, "judged", err)
            return 2, "", err
        self.judged.append(i)
        self.answers.pop(i, None)
        self.plain.pop(i, None)
        ans = _answer(out.strip()) if out.strip() else None
        if ans is not None and _denies(ans):
            refused(self.state, self.payload, name, "judged",
                    str(ans["hookSpecificOutput"].get("permissionDecisionReason") or ""))
            return 0, json.dumps(ans), ""
        if ans is not None:
            self.answers[i] = ans
            spec = ans.get("hookSpecificOutput")
            updated = spec.get("updatedInput") if isinstance(spec, dict) else None
            if isinstance(updated, dict) and updated != self.payload.get("tool_input"):
                self.payload["tool_input"] = updated            # the steps after this one read the changed call
                self.raw = json.dumps(self.payload)
                self.changed = True
        elif out.strip():
            self.plain[i] = out.strip()
        if step.get("module") and rc == 0 and str(step["module"]) not in self.passed:
            self.passed.append(str(step["module"]))
        return None

    def changed_by(self, i: int, tool: str) -> list[int]:
        """The steps that judged the call before step `i` changed it, although the settings put them after it. They
        judge it again as it is now."""
        if not self.changed:
            return []
        for k in self.guards:
            self.guards[k] = must_not_go_on(self.steps[k], tool, self.payload.get("tool_input"))
        return [k for k in self.judged if k > i]

    def answer(self) -> tuple[int, str, str]:
        if self.answers:
            return 0, json.dumps(merge([self.answers[i] for i in sorted(self.answers)])), ""
        return 0, "\n".join(self.plain[i] for i in sorted(self.plain)), ""


def main(argv: list[str] | None = None, age: float | None = 0.0) -> int:
    """`age` is `chain`'s."""
    args = list(sys.argv[1:] if argv is None else argv)
    state = state_dir(args)
    if "--broken" in args:
        out = {t["step"]: {"since": t["since"], "why": t["why"]} for t in taken_out(args)}
        said = [b if b["step"] not in out else {**b, "broken": False, "out": out.pop(b["step"])} for b in broken(state)]
        print(json.dumps(said + [{"step": n, "why": o["why"], "broken": False, "since": o["since"], "last": None,
                                  "skipped": 0, "hour": 0, "out": o} for n, o in out.items()]))
        return 0
    if "--refusals" in args:
        try:
            since = float(_option(args, "--since") or 0)
        except ValueError:
            print("--since takes a time in seconds since 1970", file=sys.stderr)
            return 1
        for line in refusals(state, since):
            print(json.dumps(line))
        return 0
    try:
        steps, limit = settings(args, state)
        rc, out, err = chain(sys.stdin.read(), steps, state, limit, age)
    except Exception as e:  # noqa: BLE001 - a broken hook must never stop work
        note(state, "chain", type(e).__name__)
        return 0
    if out:
        print(out)
    if err:
        print(err, end="" if err.endswith("\n") else "\n", file=sys.stderr)
    return rc


if __name__ == "__main__":
    # The steps load one by one, so a checkout that moves in between would give this call old modules and new ones, and
    # every step that meets both would be broken for it (claude_ops.one_version).
    with contextlib.suppress(Exception):                       # the chain runs without it as it did before
        from claude_ops import one_version
        one_version.keep("claude_ops", env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, git_s=GIT_S)
    sys.exit(main(age=None))
