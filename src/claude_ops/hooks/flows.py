"""One frame for many small checks, each of which can first only count (a hook for PreToolUse, PostToolUse and Stop).

A *flow* is one rule that a program applies at its moment. The frame reads the call once, runs every flow that wants it,
and answers once, so a session gets all faults of a call in one answer. A flow is one small function:

    from claude_ops.hooks import flows

    def sed_boundary(call: flows.Call):
        if <this is not my moment>:
            return None                      # nothing is logged
        if <it is done right>:
            return flows.Pass()              # the moment came and the call is fine
        return flows.Hold("what to do instead", new_input=None)

`new_input` is the whole tool input to run instead. Before a tool call a `Hold` with it changes the call, and one
without it refuses the call. After a tool call, and on other events, the words are added as context. At a `Stop` they
keep the turn going once: when the turn is already kept going (`stop_hook_active`), it ends.

The settings are a JSON file:

    {"log": "~/.local/state/claude-ops/flows.jsonl",
     "alarm": [{"field": "urgent", "values": [true]}, {"field": "kind", "values": ["alarm", "stop"]}],
     "flows": {
       "sed-boundary": {"function": "my_checks:sed_boundary", "mode": "counts", "tools": "Bash"},
       "wifi-join": {"moment": {"command": "\\\\bsetnetwork\\\\b"}, "say": "use the join script", "mode": "holds"}}}

`path` lists folders with the modules of the functions. Each flow has either `function` ("module:name") or `moment` with `say`. A `moment` takes the conditions of
`claude_ops.hooks.rule_moments` (`tool`, `bare`, `command`, `files`, `folder`, `input`, `prompt`, `unless`). Its other
keys:

- `mode`: `off`, `counts` (the default: it only writes what it would have done) or `holds`.
- `tools`: a pattern that must match the whole tool name. `events`: hook events, `["PreToolUse"]` by default.
- `seconds`: its time limit, 0.5 by default.
- `broken`: what happens while it cannot run, `passes` (the default) or `holds`.
- `settings`: any object, which the function finds in `call.settings`.
- `meant`: `false` for a check that the comment below does not pass.

No flow holds a call that is an alarm: one whose input has a field and a value that `alarm` names. The answer comes
from the fields of the tool, never from words in its text. A shell command with a comment `# meant so: <why>` passes
every flow, and the log says so.

The log has one line for each moment: the time, the flow, the tool, the result and the milliseconds. It never holds a
word of the call. The results are `passed`, `held`, `changed`, `would_hold`, `would_change`, `alarm`, `meant`,
`gave_up` and `broken`.

A program that is no hook, a tool server for example, calls `judge(load(path), payload)` with the same shape of
payload and gets the refusals, the words about a change and the changed input. It may put more keys into the payload,
which a function reads from `call.payload`.

    python3 -P -m claude_ops.hooks.flows --config FILE                 # the hook
    python3 -P -m claude_ops.hooks.flows set FLOW off --config FILE    # or counts, holds
    python3 -P -m claude_ops.hooks.flows cases CASES --config FILE     # calls as data, with the result each must have
    python3 -P -m claude_ops.hooks.flows past --since 2026-01-01 --config FILE   # what would have happened to past calls
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime
import glob
import importlib
import io
import json
import os
import random
import re
import signal
import sys
import tempfile
import threading
import time
from typing import NamedTuple

from claude_ops.hooks import commandline, ending, rule_moments

DEFAULT = "~/.config/claude-ops/flows.json"
LOG = "~/.local/state/claude-ops/flows.jsonl"
MODES = ("off", "counts", "holds")
SECONDS = 0.5
LOG_BYTES = 5_000_000
BEFORE = "PreToolUse"
_MEANT = re.compile(r"(?:^|[\s;&|()])#[ \t]*meant so:[ \t]*\S")


class Pass(NamedTuple):
    pass


class Hold(NamedTuple):
    say: str
    new_input: dict | None = None


class Slow(BaseException):
    """A flow ran past its limit. Not an `Exception`, so a flow's own `except` does not swallow it."""


class Call:
    def __init__(self, payload: dict, settings: dict | None = None):
        self.payload = payload
        self.settings = settings or {}
        ti = payload.get("tool_input")
        self.input: dict = ti if isinstance(ti, dict) else {}
        self.event = str(payload.get("hook_event_name") or BEFORE)
        self.tool = str(payload.get("tool_name") or "")
        self.cwd = str(payload.get("cwd") or os.getcwd())
        self.command = self.input.get("command") if self.tool == "Bash" else ""
        self.command = self.command if isinstance(self.command, str) else ""
        self._steps: list | None = None

    def steps(self) -> list:
        """Each simple command of a shell line as (command, folder), as `commandline.steps` gives them."""
        if self._steps is None:
            self._steps = list(commandline.steps(self.command, self.cwd)) if self.command else []
        return self._steps


def load(path: str | None) -> dict:
    with open(os.path.expanduser(path or DEFAULT), encoding="utf-8") as f:
        config = json.load(f)
    if not isinstance(config, dict) or not isinstance(config.get("flows"), dict):
        raise ValueError("the settings have no object `flows`")
    for folder in config.get("path", []):
        folder = os.path.expanduser(folder)
        if folder not in sys.path:
            sys.path.append(folder)  # where the modules of the functions live, when they are not installed
    return config


def _function(spec: dict):
    if "function" in spec:
        module, _, name = str(spec["function"]).partition(":")
        return getattr(importlib.import_module(module), name)
    moment = spec["moment"]
    say = str(spec["say"])

    def by_moment(call: Call):
        return Hold(say) if rule_moments._matches(moment, rule_moments._Call(call.payload)) else None

    return by_moment


def _wants(spec: dict, event: str, tool: str) -> bool:
    if event not in spec.get("events", [BEFORE]):
        return False
    return "tools" not in spec or re.fullmatch(str(spec["tools"]), tool) is not None


def _limited(function, call: Call, seconds: float):
    """`function(call)`, ended with `Slow` after `seconds`. A timer that already runs (a hook chain's) is put back,
    also at the moment this one rings, so a function that swallows `Slow` is still ended by the outer one."""
    if threading.current_thread() is not threading.main_thread():
        return function(call)  # a server's worker thread cannot be interrupted, so its flows have no limit here
    left = signal.getitimer(signal.ITIMER_REAL)[0]
    began = time.monotonic()
    old = signal.getsignal(signal.SIGALRM)
    state = {"restoring": False, "rang": False}

    def restore() -> None:
        if not state["restoring"]:
            state["restoring"] = True  # a ring from here on does nothing, so it cannot cut the restoring
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
            if left:
                signal.setitimer(signal.ITIMER_REAL, max(left - (time.monotonic() - began), 0.001))

    def ring(signum, frame):
        if state["restoring"]:
            return
        state["rang"] = True
        restore()
        raise Slow()

    try:
        signal.signal(signal.SIGALRM, ring)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        answer = function(call)
    finally:
        restore()
    if state["rang"]:
        raise Slow()
    return answer


def _no_room(seconds: float) -> bool:
    """Whether an outer timer would ring while a flow of this limit runs, which would lose every answer so far."""
    if threading.current_thread() is not threading.main_thread():
        return False
    left = signal.getitimer(signal.ITIMER_REAL)[0]
    return 0 < left <= seconds + 0.2


def _run(spec: dict, payload: dict):
    """One flow's answer. The function gets its own copy of the payload, and nothing it prints or warns reaches the
    hook's answer. The limit covers loading its module too."""
    def whole(call: Call):
        return _function(spec)(call)

    # the streams belong to the whole process, so a worker thread must not move them
    main_thread = threading.current_thread() is threading.main_thread()
    out = contextlib.redirect_stdout(io.StringIO()) if main_thread else contextlib.nullcontext()
    err = contextlib.redirect_stderr(io.StringIO()) if main_thread else contextlib.nullcontext()
    with out, err:
        answer = _limited(whole, Call(copy.deepcopy(payload), spec.get("settings")), float(spec.get("seconds", SECONDS)))
    if answer is None or isinstance(answer, Pass):
        return answer
    if not isinstance(answer, Hold) or not isinstance(answer.say, str) \
            or not (answer.new_input is None or isinstance(answer.new_input, dict)):
        raise TypeError("a flow answers None, Pass() or Hold(words, new input)")
    return answer


def _alarm_value(value: object) -> str:
    return str(value).lower()


def is_alarm(call: Call, alarm: list) -> bool:
    for a in alarm:
        try:
            if "tool" in a and not re.fullmatch(a["tool"], call.tool):
                continue
            if a["field"] in call.input and _alarm_value(call.input[a["field"]]) in map(_alarm_value, a["values"]):
                return True
        except (KeyError, TypeError, re.error):
            continue  # a wrong entry marks nothing, and the others still count
    return False


def meant(call: Call) -> bool:
    """Whether a real comment of the shell line, outside quotes and here-documents, says `meant so:` and why."""
    if not call.command or "meant so" not in call.command:
        return False
    text = commandline.without_heredoc_bodies(call.command)
    return len(_MEANT.findall(text)) > len(_MEANT.findall(commandline.strip_comments(text)))


def judge(config: dict, payload: dict) -> tuple[list[str], list[str], dict | None]:
    """(words that refuse or add, words about a change, the changed input or None). Writes the log.

    The flows run in the order of the settings. A flow sees the changes of the flows before it, and no earlier one
    looks at a later change, so put the flows that change a call first."""
    # a helper of a flow may report a fault of its own to `ending`, which would drop the answer of the others
    before = ending._fault
    try:
        return _judge(config, payload)
    finally:
        ending._fault = before


def _judge(config: dict, payload: dict) -> tuple[list[str], list[str], dict | None]:
    call = Call(payload)
    refusals: list[str] = []
    exits: list[bool] = []  # for each refusal, whether the comment would pass it
    changes: list[str] = []
    changed: dict | None = None
    lines: list[dict] = []
    alarm = is_alarm(call, config.get("alarm") or [])
    try:
        commented = meant(call)
    except Exception:  # noqa: BLE001 - a line nobody can read is not overridden
        commented = False
    ended = call.event == "Stop" and bool(payload.get("stop_hook_active"))
    for name, spec in config["flows"].items():
        began = time.monotonic()
        answer = None
        holds = exit_by_comment = False
        try:
            mode = spec.get("mode", "counts")
            if mode == "off" or not _wants(spec, call.event, call.tool):
                continue
            holds = mode == "holds"
            exit_by_comment = spec.get("meant", True) is not False
            overridden = commented and exit_by_comment
            if mode not in MODES:
                raise ValueError("unknown mode")
            if _no_room(float(spec.get("seconds", SECONDS))):
                raise TimeoutError("no time left")
            answer = _run(spec, payload)
            if answer is None:
                continue
            if isinstance(answer, Pass):
                result = "passed"
            elif overridden:
                result = "meant"
            elif alarm:
                result = "alarm"
            elif ended:
                result = "gave_up"
            elif answer.new_input is not None and call.event == BEFORE:
                result = "changed" if holds else "would_change"
                if holds:
                    changed = answer.new_input
                    changes.append(answer.say)
                    payload = {**payload, "tool_input": changed}
                    call = Call(payload)
            else:
                result = "held" if holds else "would_hold"
                if holds:
                    refusals.append(f"{name}: {answer.say}")
                    exits.append(exit_by_comment)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001 - one broken flow, also one that exits, must not stop the others
            result = "broken"
            if isinstance(spec, dict) and spec.get("broken") == "holds" and spec.get("mode") == "holds" \
                    and not (alarm or ended or (commented and exit_by_comment)):
                refusals.append(f"{name}: the check cannot run ({type(e).__name__})")
                exits.append(exit_by_comment)
        lines.append({"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "flow": name,
                      "tool": call.tool, "result": result, "ms": round((time.monotonic() - began) * 1000, 1)})
    _write(config.get("log") or LOG, lines)
    # the sentence about the comment is for a call that the comment would let pass whole
    if refusals and all(exits) and call.event == BEFORE and call.tool == "Bash":
        refusals.append("When this call is right as it is, add the comment `# meant so: <why>` to it.")
    return refusals, changes, changed


def _write(log: str, lines: list[dict]) -> None:
    if not lines:
        return
    try:
        path = os.path.expanduser(log)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > LOG_BYTES:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(x) + "\n" for x in lines))
    except (OSError, TypeError, ValueError):
        pass  # a log that cannot be written stops no call


def hook(config: dict, payload: dict) -> int:
    refusals, changes, changed = judge(config, payload)
    event = str(payload.get("hook_event_name") or BEFORE)
    if refusals and event in (BEFORE, "Stop"):
        words = "\n".join(refusals)
        print(f"Blocked: {words}", file=sys.stderr)
        return 2
    spec: dict = {"hookEventName": event}
    if changed is not None:
        spec.update(updatedInput=changed, additionalContext="The call was changed: " + " ".join(changes))
    elif refusals:
        spec.update(additionalContext="\n".join(refusals))
    else:
        return 0
    print(json.dumps({"hookSpecificOutput": spec}))
    return 0


def outcome(spec: dict, payload: dict) -> tuple[str, Hold | None]:
    """What one flow says about one call, whatever its mode: `held`, `passed` or `none`."""
    answer = None
    if _wants(spec, str(payload.get("hook_event_name") or BEFORE), str(payload.get("tool_name") or "")):
        answer = _run(spec, payload)
    if answer is None:
        return "none", None
    return ("passed", None) if isinstance(answer, Pass) else ("held", answer)


def set_mode(path: str, flow: str, mode: str) -> None:
    path = os.path.realpath(os.path.expanduser(path))
    config = load(path)
    config["flows"][flow]["mode"] = mode
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def run_cases(config: dict, path: str) -> int:
    """Each line: {"flow", "tool", "input", "want": "held"|"passed"|"none", "event"?, "cwd"?, "new_input"?}."""
    wrong = total = 0
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            case = json.loads(line)
            total += 1
            payload = {"hook_event_name": case.get("event", BEFORE), "tool_name": case.get("tool", "Bash"),
                       "tool_input": case.get("input", {}), "cwd": case.get("cwd", os.getcwd())}
            got, hold = outcome(config["flows"][case["flow"]], payload)
            bad = got != case["want"] or ("new_input" in case and (hold is None or hold.new_input != case["new_input"]))
            if bad:
                wrong += 1
                print(f"line {number}, {case['flow']}: wanted {case['want']}, got {got}"
                      + (f" with {hold.new_input}" if hold and hold.new_input else ""))
    print(f"{total - wrong} of {total} calls as wanted")
    return 1 if wrong or not total else 0


def past_calls(root: str, since: str, until: str, stops: bool = False):
    """Each tool call of the conversation files under `root`, once, as a payload. With `stops` also a `Stop` payload at
    each end of a turn: `transcript_path`, `last_assistant_message`, and `transcript_lines`, how many lines the file
    had then, past which a function must not read."""
    seen: set[str] = set()
    stopped: set[str] = set()  # a resumed or copied conversation holds the same turns again
    try:
        oldest = datetime.datetime.fromisoformat(since).timestamp() - 86400 if since else 0.0  # a day for the zone
    except ValueError:
        oldest = 0.0
    for path in glob.iglob(os.path.join(os.path.expanduser(root), "**", "*.jsonl"), recursive=True):
        turns = stops and f"{os.sep}subagents{os.sep}" not in path  # a helper's turn is no turn of a session
        said = None  # the last words of the session in this turn, and where they stand

        def stop(last):
            return {"hook_event_name": "Stop", "transcript_path": path, "transcript_lines": last[0],
                    "last_assistant_message": last[1], "cwd": last[3]}

        try:
            if os.path.getmtime(path) < oldest:
                continue  # last written before the time asked for
            with open(path, encoding="utf-8", errors="replace") as f:
                for number, line in enumerate(f, 1):
                    if '"tool_use"' not in line and not turns:
                        continue
                    try:
                        entry = json.loads(line)
                        at = str(entry.get("timestamp", ""))
                        content = entry["message"]["content"]
                        role = entry["message"].get("role")
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
                    blocks = [x for x in content if isinstance(x, dict)] if isinstance(content, list) else []
                    if turns and role == "assistant":
                        ident = str(entry.get("uuid") or f"{path}:{number}")
                        text = "\n".join(str(x.get("text", "")) for x in blocks if x.get("type") == "text")
                        if text:
                            said = (number, text, at, entry.get("cwd"), ident)
                    elif turns and said and role == "user" and not entry.get("isMeta") \
                            and not any(x.get("type") == "tool_result" for x in blocks):
                        if "[Request interrupted" in str(content):
                            said = None  # a turn that was stopped by hand ends without this event
                        elif since <= said[2] < until and said[4] not in stopped:
                            stopped.add(said[4])
                            yield stop(said)
                        said = None
                    if not since <= at < until:
                        continue
                    for block in blocks:
                        if block.get("type") == "tool_use" and block.get("id") not in seen:
                            seen.add(block.get("id"))
                            yield {"hook_event_name": BEFORE, "tool_name": block.get("name"),
                                   "tool_input": block.get("input"), "cwd": entry.get("cwd")}
        except OSError:
            continue
        if said and since <= said[2] < until and said[4] not in stopped:
            stopped.add(said[4])
            yield stop(said)


def run_past(config: dict, names: list[str], root: str, since: str, until: str, sample: int, out) -> None:
    """What each flow would have done. The sample holds the calls themselves, so keep what is printed private."""
    found = {n: {"moments": 0, "held": 0, "broken": 0, "sample": []} for n in names}
    calls = 0
    stops = any("Stop" in config["flows"][n].get("events", []) for n in names)
    for payload in past_calls(root, since, until, stops):
        calls += 1
        for name in names:
            try:
                got, hold = _limited(lambda _: outcome(config["flows"][name], payload), None, 2.0)
            except (Exception, Slow):  # noqa: BLE001
                found[name]["broken"] += 1
                continue
            if got == "none":
                continue
            found[name]["moments"] += 1
            if got == "held":
                found[name]["held"] += 1
                # each held call has the same chance to be in the sample
                kept, count = found[name]["sample"], found[name]["held"]
                slot = len(kept) if len(kept) < sample else random.randrange(count)
                if slot < sample:
                    old = payload.get("tool_input", payload.get("last_assistant_message", ""))
                    old = old.get("command", old) if isinstance(old, dict) else old
                    entry = {"tool": payload.get("tool_name", "Stop"), "old": old, "say": hold.say}
                    if "transcript_path" in payload:
                        entry["at"] = f"{payload['transcript_path']}:{payload['transcript_lines']}"
                    if hold.new_input is not None:
                        entry["new"] = hold.new_input.get("command", hold.new_input)
                    kept[slot:slot + 1] = [entry]
    json.dump({"calls": calls, "flows": found}, out, indent=1, ensure_ascii=False)
    out.write("\n")


def _options(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="flows", description="One frame for many small checks.")
    ap.add_argument("--config", default=DEFAULT)
    ap.add_argument("action", nargs="?", choices=("set", "cases", "past"))
    ap.add_argument("rest", nargs="*")
    ap.add_argument("--flow", action="append")
    ap.add_argument("--since", default="")
    ap.add_argument("--until", default="9999")
    ap.add_argument("--sample", type=int, default=30)
    ap.add_argument("--root", default="~/.claude/projects")
    return ap.parse_args(argv)


@ending.ends(by_hand=("set", "cases", "past"))
def main(argv: list[str] | None = None) -> int:
    a = _options(list(sys.argv[1:] if argv is None else argv))
    if a.action == "set":
        if len(a.rest) != 2 or a.rest[1] not in MODES:
            print("give a flow and off, counts or holds", file=sys.stderr)
            return 1
        set_mode(a.config, a.rest[0], a.rest[1])
        return 0
    if a.action == "cases":
        return run_cases(load(a.config), a.rest[0])
    if a.action == "past":
        config = load(a.config)
        run_past(config, a.flow or list(config["flows"]), a.root, a.since, a.until, a.sample, sys.stdout)
        return 0
    try:
        config = load(a.config)
    except (OSError, ValueError) as e:
        ending.unread(e, a.config, DEFAULT)
        return 0
    return hook(config, json.load(sys.stdin))


if __name__ == "__main__":
    # `-m` loads this file as `__main__`, a second copy beside the one a function imports, whose `Pass` and `Hold`
    # would not be these. So the copy that the functions see does the work.
    from claude_ops.hooks import flows

    sys.exit(flows.main())
