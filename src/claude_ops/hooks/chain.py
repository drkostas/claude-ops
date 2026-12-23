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

A step is broken when its module cannot be imported or raises, when its command cannot start or runs past
its `timeout`, and when either exits 2 without a "Blocked:" reason. A broken step is skipped, because a
broken hook must never stop all work. A skipped check looks the same as one that found nothing, so two
things say that it was skipped:

- the chain leaves a note, one line for each skipped call, in the file `<step>.log` of `--state`, else
  `CLAUDE_OPS_HOOK_CHAIN_STATE`, else `~/.local/state/claude-ops/hook-chain`. A line holds the time and the
  kind of error, never the call. The first call the step judges again adds a line that says so, and a note
  that has said so for a week is removed. `--broken` prints what the notes say as JSON, one object for each
  step, and `broken(folder)` returns it.
- a step can name the calls that must not go on without it:

      {"module": "claude_ops.hooks.public_voice", "tools": "Bash|Write|mcp__github__.*",
       "when_broken": {"tools": "Bash|mcp__github__.*", "input": "\\bgit push\\b|\\bgh (pr|issue) create\\b"}}

  While that step is broken, a call whose tool matches `tools` and whose input has a text that `input`
  finds is refused, and every other call goes on, so a session can still repair the step. Each of the two
  is optional, and without them the step's own `tools` decide. A list of such objects refuses what any of
  them names, for a step that guards one set of words in a shell command and another in an MCP call.

When the config file cannot be read, the chain runs the last copy it could read, which it keeps in the same
folder, and leaves a note under the name `config`. Without such a copy nothing is checked. To switch the
chain off, give it an empty list of `steps` or take it out of settings.json.

    python3 -P -m claude_ops.hooks.chain [--config FILE] [--state DIR] [--broken]
"""
from __future__ import annotations

import contextlib
import importlib
import inspect
import io
import json
import os
import re
import subprocess
import sys
import time
import zlib
from typing import NamedTuple

DEFAULT_CONFIG = "~/.config/claude-ops/hook-chain.json"
PASSED_ENV = "CLAUDE_OPS_CHAIN_PASSED"
STATE_ENV = "CLAUDE_OPS_HOOK_CHAIN_STATE"
WORKS = "works-again"
NOTE_MAX = 64 * 1024                 # a note is cut here, so a step nobody repairs cannot fill the disk
NOTE_LINES = 200                     # and keeps this many of its newest lines
NOTE_KEEP_S = 7 * 86400              # how long a note stays once its step works again


class Broken(NamedTuple):
    """A step that could not judge the call, and the kind of error."""
    why: str


def _option(argv: list[str], name: str) -> str | None:
    found = None
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            found = argv[i + 1]
    return found


def state_dir(argv: list[str]) -> str:
    """The folder of the notes, from `--state`, the environment or the default."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join("~", ".local", "state")
    return os.path.expanduser(_option(argv, "--state") or os.environ.get(STATE_ENV)
                              or os.path.join(base, "claude-ops", "hook-chain"))


def _steps(text: str) -> list[dict]:
    steps = json.loads(text)["steps"]
    if not isinstance(steps, list):
        raise TypeError("steps is not a list")
    return [s for s in steps if isinstance(s, dict)]


def config(argv: list[str], state: str | None = None) -> list[dict]:
    """The steps, from `--config`, the environment or the default file; [] when none is readable. With `state`
    the last readable text is kept there, and a file that cannot be read is answered from it, with a note."""
    path = _option(argv, "--config") or os.environ.get("CLAUDE_OPS_HOOK_CHAIN_CONFIG") or DEFAULT_CONFIG
    path = os.path.abspath(os.path.expanduser(path))
    kept = state and os.path.join(state, f"config-{zlib.crc32(path.encode()):08x}.json")
    try:
        with open(path) as f:
            text = f.read()
        steps = _steps(text)
    except (OSError, ValueError, TypeError, KeyError) as e:
        if not kept:
            return []
        if isinstance(e, FileNotFoundError) and not os.path.exists(kept):
            return []                         # a chain nobody configured is not a broken one
        note(state, "config", type(e).__name__)
        try:
            with open(kept) as f:
                return _steps(f.read())
        except (OSError, ValueError, TypeError, KeyError):
            return []
    if kept:
        works(state, "config")
        with contextlib.suppress(OSError):
            if not _same(kept, text):
                _write(kept, text)
    return steps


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


def run_module(name: str, args: list[str], raw: str) -> tuple[int, str, str] | Broken:
    """(exit code, standard output, standard error) of the module's main on this call, or how it broke."""
    saved = sys.stdin, sys.argv
    out, err = io.StringIO(), io.StringIO()
    try:
        mod = importlib.import_module(name)
        sys.stdin, sys.argv = io.StringIO(raw), [name, *args]
        takes_argv = bool(inspect.signature(mod.main).parameters)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = mod.main(list(args)) if takes_argv else mod.main()
            except SystemExit as e:
                rc = _code(e)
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


def chain(raw: str, steps: list[dict], state: str | None = None) -> tuple[int, str, str]:
    """(exit code, standard output, standard error) for the call `raw` through `steps`. `state` is the folder of
    the notes about steps that could not run, and None leaves none."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0, "", ""
    if not isinstance(payload, dict):
        return 0, "", ""
    tool, event = str(payload.get("tool_name") or ""), str(payload.get("hook_event_name") or "")
    passed: list[str] = []
    answers: list[dict] = []
    plain: list[str] = []
    noted: set[str] = set()
    if state:
        with contextlib.suppress(OSError):
            noted = set(os.listdir(state))
    for step in steps:
        if not applies(step, tool, event):
            continue
        if step.get("module"):
            got = run_module(str(step["module"]), [os.path.expanduser(str(a)) for a in step.get("args") or []], raw)
        else:
            got = run_command(step, raw, passed)
        if not isinstance(got, Broken) and got[0] == 2 and not got[2].lstrip().startswith("Blocked:"):
            got = Broken("exit 2 without a reason")
        if isinstance(got, Broken):
            note(state, step_name(step), got.why)
            if must_not_go_on(step, tool, payload.get("tool_input")):
                return 2, "", (f"Blocked: the check {step_name(step)} cannot run ({got.why}), and this call must not go on "
                               f"without it. Other calls go on, so repair the check and run this again.")
            continue
        works(state, step_name(step), noted)
        rc, out, err = got
        if rc == 2:
            return 2, "", err
        ans = _answer(out.strip()) if out.strip() else None
        if ans is not None and _denies(ans):
            return 0, json.dumps(ans), ""
        if ans is not None:
            answers.append(ans)
            spec = ans.get("hookSpecificOutput")
            updated = spec.get("updatedInput") if isinstance(spec, dict) else None
            if isinstance(updated, dict):     # the steps after this one read the changed call
                payload["tool_input"] = updated
                raw = json.dumps(payload)
        elif out.strip():
            plain.append(out.strip())
        if step.get("module") and rc == 0:
            passed.append(str(step["module"]))
    if answers:
        return 0, json.dumps(merge(answers)), ""
    return 0, "\n".join(plain), ""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    state = state_dir(args)
    if "--broken" in args:
        print(json.dumps(broken(state)))
        return 0
    try:
        rc, out, err = chain(sys.stdin.read(), config(args, state), state)
        works(state, "chain")
    except Exception as e:  # noqa: BLE001 - a broken hook must never stop work
        note(state, "chain", type(e).__name__)
        return 0
    if out:
        print(out)
    if err:
        print(err, end="" if err.endswith("\n") else "\n", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
