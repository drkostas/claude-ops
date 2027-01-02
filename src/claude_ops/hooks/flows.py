"""One frame for many small checks, each of which can first only count (a hook for PreToolUse and PostToolUse).

A *flow* is one rule that a program applies at its moment. The frame reads the call once, runs every flow that wants it,
and answers once, so a session gets all faults of a call in one answer. A flow is one small function:

    from claude_ops.hooks import flows

    def sed_boundary(call: flows.Call):
        if <this is not my moment>:
            return None                      # nothing is logged
        if <it is done right>:
            return flows.Pass()              # the moment came and the call is fine
        return flows.Hold("what to do instead", new_input=None)

`tag` is a short fixed word of the flow itself, for a flow that holds for more than one reason, so that they can be
counted apart: `flows.Hold(words, tag="late")`.

`new_input` is the whole tool input to run instead. Before a tool call a `Hold` with it changes the call, and one
without it refuses the call. After a tool call, and on other events, the words are added as context.

The frame holds nothing at a `Stop`: the end of a turn is `claude_ops.hooks.reply_gate`'s, which is one program so
that a turn is not held once for each check. `past` still replays the ends of turns, so that a check for them can be
counted on old conversations.

The settings are a JSON file:

    {"log": "~/.local/state/claude-ops/flows.jsonl", "total_seconds": 3,
     "alarm": [{"tool": "mcp__notes__.*", "field": "urgent", "values": [true]},
               {"tool": "Bash", "program": "notes-cli", "options": {"--urgent": ["true"]}}],
     "flows": {
       "sed-boundary": {"function": "my_checks:sed_boundary", "mode": "counts", "tools": "Bash"},
       "wifi-join": {"moment": {"command": "\\bsetnetwork\\b"}, "say": "use the join script", "mode": "holds"}}}

`path` lists folders with the modules of the functions. Each flow has either `function` ("module:name") or `moment`
with `say`. A `moment` takes the conditions of `claude_ops.hooks.rule_moments` (`tool`, `bare`, `command`, `files`,
`folder`, `input`, `prompt`, `unless`). Its other keys:

- `mode`: `off`, `counts` (the default: it only writes what it would have done) or `holds`.
- `tools`: a pattern that must match the whole tool name. `events`: hook events, `["PreToolUse"]` by default.
- `word`: a pattern that must be found in the tool's name, the prompt or a text of the input before the flow runs
  at all.
- `seconds`: its time limit, 0.5 by default. Loading its module falls under the shared limit only.
  All flows of one call share `total_seconds`, 3 by default. The flows that hold run first, each group in the file's
  order, and the ones that only count get what is left of it, together at most 1 second. A flow that got no time is logged
  with `skipped`.
- `once`: minutes, for a flow on a message that must never be lost. When a flow with `once` refused the same
  session at the same tool within that time (at most 1440), this one lets the call through and the log says
  `held_before`. It also lets it through while it is broken, when the log cannot be read or written, and when nobody
  knows which session calls, because then a second hold could not be told from the first. `set` refuses to let a flow
  hold that has `once` and `"broken": "holds"`, because a guard must not open at the second try.
- `broken`: what happens while it cannot run, `passes` (the default) or `holds`. With `holds` it refuses only the
  calls that `when_broken` names, as in a hook chain: `{"tools": "Bash", "input": "\\\\bgit push\\\\b"}`. Every entry
  needs an `input` pattern. Without one the flow passes while broken and is listed as broken.
- `settings`: any object, which the function finds in `call.settings`.
- `meant`: `false` for a check that the comment below does not pass. It is `false` by itself for a flow with
  `"broken": "holds"`.

A flow that writes a call anew must run before the checks that guard, so that they judge the new form. In a hook
chain, put this step in front of them.

No flow holds a call that is an alarm. An entry of `alarm` names its `tool`, and either a `field` of the tool's input
with its `values`, or, for a shell, a `program` with the `options` that mark an alarm. A shell line counts only when
that program is its single command. The answer never comes from words in a text. A shell command with a comment
`# meant so: <why>` passes every flow, and the log says so.

The log has one file for each day (`flows-2026-01-31.jsonl` for `flows.jsonl`), kept for 14 days, and one line for
each moment: the time, the session, the flow, the tool, the result and the milliseconds, and the `tag` of a hold that
has one. It never holds a word of the call. The results are `passed`, `held`, `changed`, `would_hold`, `would_change`, `alarm`, `meant`, `held_before`, `broken` and `ran` (a run without an answer after a broken one).

A program that is no hook, a tool server for example, calls `judge(load(path), payload)` with the same shape of
payload and gets the refusals, the words about a change and the changed input. It may put more keys into the payload,
which a function reads from `call.payload`. In a worker thread there is no time limit, so a flow that runs there may
not start a process or ask the network, and a question to a database carries its own statement timeout.

    python3 -P -m claude_ops.hooks.flows --config FILE                 # the hook
    python3 -P -m claude_ops.hooks.flows set FLOW off --why WORDS --config FILE    # or counts, holds
    python3 -P -m claude_ops.hooks.flows broken --config FILE          # the flows that failed in the last day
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
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from typing import NamedTuple

from claude_ops.hooks import commandline, ending, rule_moments

DEFAULT = "~/.config/claude-ops/flows.json"
LOG = "~/.local/state/claude-ops/flows.jsonl"
MODES = ("off", "counts", "holds")
SECONDS = 0.5
LOG_DAYS = 14
TOTAL_SECONDS = 3.0
COUNTING_SECONDS = 1.0  # all flows that only count, together, so that a hanging one costs a call this much
BEFORE = "PreToolUse"
LOG_TAIL = 1_000_000  # the newest part of the log that is searched for an earlier hold
_TAG = re.compile(r"[a-z-]{0,16}")
_MEANT = re.compile(r"(?:^|[\s;&|()])#[ \t]*meant so:[ \t]*\S")


class Pass(NamedTuple):
    pass


class Hold(NamedTuple):
    say: str
    new_input: dict | None = None
    tag: str = ""  # goes into the log, so a fixed word of the flow and never one of the call


class Slow(BaseException):
    """A flow ran past its limit. Not an `Exception`, so a flow's own `except` does not swallow it."""


class Call:
    def __init__(self, payload: dict, settings: dict | None = None, read: dict | None = None):
        self.payload = payload
        self.settings = settings or {}
        ti = payload.get("tool_input")
        self.input: dict = ti if isinstance(ti, dict) else {}
        self.event = str(payload.get("hook_event_name") or BEFORE)
        self.tool = str(payload.get("tool_name") or "")
        self.cwd = str(payload.get("cwd") or os.getcwd())
        self.command = self.input.get("command") if self.tool == "Bash" else ""
        self.command = self.command if isinstance(self.command, str) else ""
        self._read = {} if read is None else read  # the lines of this call, read once for all flows

    def steps(self) -> list:
        """Each simple command of a shell line as (command, folder), as `commandline.steps` gives them. The line is
        read once for all flows of a call, and each gets its own list and words."""
        key = (self.command, self.cwd)
        if key not in self._read:
            self._read[key] = list(commandline.steps(*key)) if self.command else []
        return copy.deepcopy(self._read[key])


def ended(argv: list[str], **how) -> subprocess.CompletedProcess:
    """A program a flow asks, once it ended by itself, whatever its exit code says. One that gives no answer (it takes
    too long, a signal ends it, or it does not start) raises, so that the flow is logged as broken. A flow that catches
    this, or asks through a helper that does, takes no answer for a "no"."""
    p = subprocess.run(argv, capture_output=True, **how)
    if p.returncode < 0:
        raise subprocess.CalledProcessError(p.returncode, argv)
    return p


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
        # the readings of a call are worked out once and shared by the flows with a moment, which only read them. Each is
        # kept only once it is whole, and the key holds the whole input, which another flow can have changed
        key = ("moment", call.tool, call.cwd, json.dumps(call.input, sort_keys=True, default=str))
        if key not in call._read:
            call._read[key] = rule_moments._Call(call.payload)
        return Hold(say) if rule_moments._matches(moment, call._read[key]) else None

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


def _room(seconds: float) -> float:
    """The limit a flow can have: `seconds`, or less when an outer timer rings sooner, which would lose every answer
    so far. 0 when almost nothing is left."""
    if threading.current_thread() is threading.main_thread():
        left = signal.getitimer(signal.ITIMER_REAL)[0]
        if left > 0:
            seconds = min(seconds, left - 0.2)
    return seconds if seconds > 0.02 else 0


def _run(spec: dict, payload: dict, seconds: float, read: dict | None = None, said: list[str] | None = None,
         loading: float = TOTAL_SECONDS):
    """One flow's answer. The function gets its own copy of the payload, and nothing it prints or warns reaches the
    hook's answer. `seconds` limits the word search and the function, and `loading` the import of its module."""
    function = None

    def load(_):
        return _function(spec)

    def wanted(call: Call):
        # searched under a limit too, since a bad pattern can take for ever
        return _has_word(spec, said if said is not None else _said(call))

    def whole(call: Call):
        return function(call)

    # the streams belong to the whole process, so a worker thread must not move them
    main_thread = threading.current_thread() is threading.main_thread()
    out = contextlib.redirect_stdout(io.StringIO()) if main_thread else contextlib.nullcontext()
    err = contextlib.redirect_stderr(io.StringIO()) if main_thread else contextlib.nullcontext()
    with out, err:
        if "word" in spec and not _limited(wanted, Call(payload), _room(seconds) or 0.001):
            return None  # a cheap look before anything is loaded or read
        # loading a module is not the flow's own work, and on a busy machine it alone can pass a flow's limit
        function = _limited(load, None, _room(loading) or 0.001)
        # the import has used some of the outer timer, so what is left for the function is read anew
        answer = _limited(whole, Call(copy.deepcopy(payload), spec.get("settings"), read), _room(seconds) or 0.001)
    if answer is None or isinstance(answer, Pass):
        return answer
    if not isinstance(answer, Hold) or not isinstance(answer.say, str) \
            or not (answer.new_input is None or isinstance(answer.new_input, dict)) \
            or not (isinstance(answer.tag, str) and _TAG.fullmatch(answer.tag)):
        raise TypeError("a flow answers None, Pass() or Hold(words, new input, tag)")
    return answer


def _alarm_value(value: object) -> str:
    return str(value).lower()


def _says(words: list[str], options: dict) -> bool:
    for option, values in options.items():
        wanted = [_alarm_value(v) for v in values]
        for i, word in enumerate(words):
            if word == option and i + 1 < len(words) and _alarm_value(words[i + 1]) in wanted:
                return True
            if word.startswith(option + "=") and _alarm_value(word.partition("=")[2]) in wanted:
                return True
    return False


def _runs_more(command: str) -> bool:
    """Whether the line starts a second command inside a word: `$( )` or backquotes outside single quotes, or
    `<( )`, `>( )` or `=( )` outside all quotes."""
    if "<<" in command:  # a here-document's quotes are not the line's, so any of them counts
        return any(x in command for x in ("$(", "`", "<(", ">(", "=("))
    quote, i = "", 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif quote == "$'":  # here a backslash does count
            if c == "\\":
                i += 1
            elif c == "'":
                quote = ""
        elif c == "\\":
            i += 1
        elif c == "`" or command.startswith(("$(", "${(e"), i) or (not quote and command.startswith("(e", i)):
            return True
        elif c == '"':
            quote = "" if quote else '"'
        elif c == "'" and not quote:
            quote = "$'" if command[i - 1:i] == "$" else "'"
        elif not quote and command[i:i + 2] in ("<(", ">(", "=("):
            return True
        i += 1
    return False


_ONE_CAT = re.compile(r"""\$\(cat[ \t]+(?:"[^"$`\\]+"|'[^']+'|[\w./~-]+)\)""")
_QUOTED_MARK = re.compile(r"<<-?[ \t]*['\"\\]")


def _one_command(call: Call) -> list[str]:
    """The words of a shell line that runs one command and nothing else, or []. A text that a single `$(cat FILE)`
    gives is still one command, and a here-document with a quoted mark and a comment run nothing."""
    text = call.command
    if "<<" in text and len(_QUOTED_MARK.findall(text)) == text.count("<<"):
        text = commandline.without_heredoc_bodies(text)
    text = _ONE_CAT.sub("text", commandline.strip_comments(text), count=1)
    if _runs_more(text):
        return []
    steps = list(commandline.steps(text, call.cwd))
    return steps[0][0]["words"] if len(steps) == 1 else []


def is_alarm(call: Call, alarm: list) -> bool:
    """An entry without `tool` marks nothing, so that a field of the same name in another tool is no way out."""
    for a in alarm:
        try:
            if not re.fullmatch(a["tool"], call.tool):
                continue
            if "program" in a:
                words = _one_command(call)
                if words and os.path.basename(words[0]) == a["program"] and _says(words[1:], a["options"]):
                    return True
            elif a["field"] in call.input and _alarm_value(call.input[a["field"]]) in map(_alarm_value, a["values"]):
                return True
        except (KeyError, TypeError, AttributeError, IndexError, re.error):
            continue  # a wrong entry marks nothing, and the others still count
    return False


def _guards(spec: dict, call: Call) -> bool:
    """Whether `when_broken` names this call. An entry without an `input` pattern would refuse every call of a tool,
    also the one that repairs the flow, so it counts as wrong."""
    want = spec.get("when_broken")
    entries = want if isinstance(want, list) else [want]
    if not all(isinstance(w, dict) and isinstance(w.get("input"), str) and w["input"] for w in entries):
        return False
    from claude_ops.hooks import chain  # imported here: only a broken flow needs it

    return chain.must_not_go_on(spec, call.tool, call.input)


def _exit_by_comment(spec: dict) -> bool:
    return spec.get("meant", spec.get("broken") != "holds") is not False


def meant(call: Call) -> bool:
    """Whether a real comment of the shell line, outside quotes and here-documents, says `meant so:` and why."""
    if not call.command or "meant so" not in call.command:
        return False
    text = commandline.without_heredoc_bodies(call.command)
    return len(_MEANT.findall(text)) > len(_MEANT.findall(commandline.strip_comments(text)))


def _said(call: Call) -> list[str]:
    """The tool's name, the prompt and every text in the input, each as it is, so that a line break or a quote in it
    is the character itself."""
    out: list[str] = []
    todo: list = [call.tool, call.payload.get("prompt"), call.input]
    while todo:
        x = todo.pop()
        if isinstance(x, str):
            out.append(x)
        elif isinstance(x, dict):
            todo += [*x.keys(), *x.values()]
        elif isinstance(x, list):
            todo += x
    return out


def _has_word(spec: dict, said: list[str]) -> bool:
    return any(re.search(spec["word"], text) for text in said)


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
    started = time.monotonic()
    try:
        total = float(config.get("total_seconds") or TOTAL_SECONDS)
    except (TypeError, ValueError):
        total = TOTAL_SECONDS
    session = str(payload.get("session_id") or "")
    once: list[int] = []  # the places of the refusals that may come only once
    log = config.get("log") or LOG
    read: dict = {}
    said: list[str] | None = None  # the texts of the call, gathered when a flow first asks for them
    # the flows that hold run first, whatever their place, each group in the file's order (a flow that writes a call
    # anew stands before one that reads it). The ones that only count get the time that is left.
    ordered = sorted(config["flows"].items(),
                     key=lambda x: not (isinstance(x[1], dict) and x[1].get("mode") == "holds"))
    counting_began = None
    try:  # a setting or a folder that cannot be used costs the marks and never the answer
        marks = _marks(log)
    except (TypeError, ValueError):
        marks = None
    failing = set()
    with contextlib.suppress(OSError, ValueError):
        failing = set(os.listdir(marks)) if marks else set()
    for name, spec in ordered:
        began = time.monotonic()
        answer = None
        skipped = False
        holds = exit_by_comment = False
        try:
            mode = spec.get("mode", "counts")
            if mode == "off" or not _wants(spec, call.event, call.tool):
                continue
            holds = mode == "holds"
            exit_by_comment = _exit_by_comment(spec)
            overridden = commented and exit_by_comment
            if mode not in MODES:
                raise ValueError("unknown mode")
            if not holds and counting_began is None:
                counting_began = began

            def left() -> float:
                spare = total - (time.monotonic() - started)
                return spare if holds else min(spare, COUNTING_SECONDS - (time.monotonic() - counting_began))

            seconds = min(float(spec.get("seconds", SECONDS)), left())
            seconds = _room(seconds)
            if not seconds:
                skipped = True
                raise TimeoutError("no time left")
            if "word" in spec and said is None:
                said = _said(call)
            answer = _run(spec, payload, seconds, read, said, left())
            # no word in the call means that the flow did not run, which says nothing about whether it can
            if answer is None and (_mark(name) not in failing or "word" in spec and not _has_word(spec, said)):
                continue
            if answer is None:  # a quiet run after a broken one leaves a line, or it would read as broken for a day
                result = "ran"
            elif isinstance(answer, Pass):
                result = "passed"
            elif overridden:
                result = "meant"
            elif alarm:
                result = "alarm"
            elif answer.new_input is not None and call.event == BEFORE:
                result = "changed" if holds else "would_change"
                if holds:
                    changed = answer.new_input
                    changes.append(answer.say)
                    payload = {**payload, "tool_input": changed}
                    call = Call(payload)
                    said = None
            else:
                result = "held" if holds else "would_hold"
                if holds and "once" in spec and call.event == BEFORE:
                    if _held_lately(log, session, call.tool, float(spec["once"])):
                        result = "held_before"
                    else:
                        once.append(len(refusals))
                if result == "held":
                    refusals.append(f"{name}: {answer.say}")
                    exits.append(exit_by_comment)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001 - one broken flow, also one that exits, must not stop the others
            result = "broken"
            if isinstance(spec, dict) and spec.get("broken") == "holds" and spec.get("mode") == "holds" and "once" not in spec \
                    and not (alarm or (commented and exit_by_comment)) and _guards(spec, call):
                refusals.append(f"{name}: the check cannot run ({type(e).__name__})")
                exits.append(exit_by_comment)
        if marks and (result == "broken") != (_mark(name) in failing):
            with contextlib.suppress(OSError, ValueError):  # a mark that cannot be written changes no answer
                if result == "broken":
                    os.makedirs(marks, exist_ok=True)
                    open(os.path.join(marks, _mark(name)), "w").close()
                else:
                    os.unlink(os.path.join(marks, _mark(name)))
        lines.append({"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "session": session,
                      "flow": name,
                      "tool": call.tool, "result": result, "ms": round((time.monotonic() - began) * 1000, 1)})
        if result == "held" and "once" in spec and call.event == BEFORE:
            lines[-1]["once"] = True
        if isinstance(answer, Hold) and answer.tag:
            lines[-1]["tag"] = answer.tag
        if skipped:  # never run, which is not the same fault as a flow that failed
            lines[-1]["skipped"] = "holds" if holds else "counts"
    if not _write(log, lines) and once:
        # a hold that nobody can remember would come again at each try
        refusals, exits = ([x for n, x in enumerate(kept) if n not in once] for kept in (refusals, exits))
    elif once and len(once) == len(refusals):
        refusals.append("Repair it and send it again. It is held only once, so the next try goes out, also unchanged.")
    # the sentence about the comment is for a call that the comment would let pass whole
    if refusals and all(exits) and call.event == BEFORE and call.tool == "Bash":
        refusals.append("When this call is right as it is, add the comment `# meant so: <why>` to it.")
    return refusals, changes, changed


def _marks(log: str) -> str:
    """The folder with one empty file for each flow whose latest run failed."""
    return os.path.splitext(os.path.expanduser(log))[0] + "-failing"


def _mark(name: str) -> str:
    """A file name of its own for each flow, also for two names that differ only in their signs."""
    return f"{re.sub(r'[^A-Za-z0-9_-]', '_', str(name))[:80]}-{zlib.crc32(str(name).encode(errors='replace')):08x}"


def _day_file(log: str, day: datetime.date) -> str:
    stem, end = os.path.splitext(os.path.expanduser(log))
    return f"{stem}-{day.isoformat()}{end}"


def _write(log: str, lines: list[dict]) -> bool:
    """Whether the lines stand in the log now."""
    if not lines:
        return True
    try:
        today = datetime.date.today()
        path = _day_file(log, today)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if not os.path.exists(path):  # the first line of a day takes the old days away
            stem, end = os.path.splitext(os.path.expanduser(log))
            oldest = _day_file(log, today - datetime.timedelta(days=LOG_DAYS))
            for old in glob.glob(f"{glob.escape(stem)}-????-??-??{end}"):
                if old < oldest:
                    os.unlink(old)
        cut = False
        with contextlib.suppress(OSError), open(path, "rb") as f:
            # a line that a full disk or an ended writer cut would swallow the first one of these
            cut = bool(f.seek(0, os.SEEK_END)) and (f.seek(-1, os.SEEK_END), f.read(1))[1] != b"\n"
        with open(path, "ab") as f:
            f.write(("\n" if cut else "").encode() + "".join(json.dumps(x) + "\n" for x in lines).encode())
        return True
    except (OSError, TypeError, ValueError):
        return False  # a log that cannot be written stops no call


def _held_lately(log: str, session: str, tool: str, minutes: float) -> bool:
    """Whether a flow with `once` refused this session at this tool in the last minutes, and also True when nobody can know it."""
    if not 0 < minutes <= 24 * 60:
        raise ValueError("`once` is a number of minutes, at most a day")
    if not session:
        return True
    now = datetime.datetime.now().astimezone()
    since = now - datetime.timedelta(minutes=minutes)
    for day in sorted({now.date(), since.date()}, reverse=True):
        try:
            with open(_day_file(log, day), "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - LOG_TAIL))
                rows = f.read().splitlines()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        older = False  # whether the row that was read last, the oldest one, is from before that time
        for row in reversed(rows):
            try:
                x = json.loads(row)
                older = datetime.datetime.fromisoformat(x["at"]) < since
                if older:  # no end of the search, because a clock that was wrong for a moment leaves such a row
                    continue
                if x["result"] == "held" and x.get("once") and x["session"] == session and x["tool"] == tool:
                    return True
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        if size > LOG_TAIL and not older:
            return True
    return False


def failed(log: str, now: datetime.datetime | None = None) -> dict:
    """The flows that were broken in the last day: how often, when last, and how each stands now. `broken` is True when the
    latest run failed, False when a later run did not, and "no line since" when the log cannot tell."""
    now = now or datetime.datetime.now().astimezone()
    since = now - datetime.timedelta(days=1)
    out: dict[str, dict] = {}
    for day in (since.date(), now.date()):
        try:
            with open(_day_file(log, day), encoding="utf-8") as f:
                rows = f.read().splitlines()
        except OSError:
            continue
        for row in rows:
            try:
                x = json.loads(row)
                if datetime.datetime.fromisoformat(x["at"]) < since:
                    continue
                flow, result = x["flow"], x["result"]
            except (ValueError, KeyError, TypeError):
                continue
            if result == "broken":
                entry = out.setdefault(flow, {"times": 0})
                entry.update(times=entry["times"] + 1, last=x["at"], broken=True)
            elif flow in out:
                out[flow]["broken"] = False
    for flow, entry in out.items():
        if entry["broken"] and not os.path.exists(os.path.join(_marks(log), _mark(flow))):
            entry["broken"] = "no line since"
    return out


def hook(config: dict, payload: dict) -> int:
    if payload.get("hook_event_name") == "Stop":
        return 0  # the end of a turn is reply_gate's
    refusals, changes, changed = judge(config, payload)
    event = str(payload.get("hook_event_name") or BEFORE)
    if refusals and event == BEFORE:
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


def outcome(config: dict, name: str, payload: dict) -> tuple[str, Hold | None]:
    """What one flow says about one call, whatever its mode: `held`, `passed`, `none`, `alarm`, `meant` or `broken`."""
    try:
        spec = config["flows"][name]
        if not _wants(spec, str(payload.get("hook_event_name") or BEFORE), str(payload.get("tool_name") or "")):
            return "none", None
        before = ending._fault
        try:
            answer = _run(spec, payload, float(spec.get("seconds", SECONDS)))
        finally:
            ending._fault = before
        if answer is None:
            return "none", None
        if isinstance(answer, Pass):
            return "passed", None
        call = Call(payload)
        if _exit_by_comment(spec) and meant(call):
            return "meant", answer
        if is_alarm(call, config.get("alarm") or []):
            return "alarm", answer
        return "held", answer
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001 - a flow that cannot run is a result here
        return "broken", None


def set_mode(path: str, flow: str, mode: str, why: str) -> None:
    path = os.path.realpath(os.path.expanduser(path))
    config = load(path)
    old = config["flows"][flow].get("mode", "counts")
    config["flows"][flow]["mode"] = mode
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    changes = os.path.splitext(os.path.expanduser(config.get("log") or LOG))[0] + "-changes.jsonl"
    os.makedirs(os.path.dirname(changes) or ".", exist_ok=True)
    with open(changes, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "flow": flow,
                            "from": old, "to": mode, "why": why}, ensure_ascii=False) + "\n")


def run_cases(config: dict, path: str) -> int:
    """Each line: {"flow", "tool", "input", "want", "event"?, "cwd"?, "new_input"?}. `want` is `held`, `passed`,
    `none`, `alarm`, `meant` or `broken`."""
    wrong = total = 0
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            case = json.loads(line)
            total += 1
            payload = {"hook_event_name": case.get("event", BEFORE), "tool_name": case.get("tool", "Bash"),
                       "tool_input": case.get("input", {}), "cwd": case.get("cwd", os.getcwd())}
            got, hold = outcome(config, case["flow"], payload)
            bad = got != case["want"] or ("new_input" in case and (hold is None or hold.new_input != case["new_input"]))
            if bad:
                wrong += 1
                print(f"line {number}, {case['flow']}: wanted {case['want']}, got {got}"
                      + (f" with {hold.new_input}" if hold and hold.new_input else ""))
    print(f"{total - wrong} of {total} calls as wanted")
    return 1 if wrong or not total else 0


def past_calls(root: str, since: str, until: str, stops: bool = False):
    """Each tool call of the conversation files under `root`, once, as a payload. With `stops` also a `Stop` payload at
    each end of a turn, with `last_assistant_message`. Both have `transcript_lines`, how many lines the conversation
    file had then. A `Stop` names the file as `transcript_path`, and a tool call as `past_transcript`, so that only a
    function that stops reading at that line opens it: a later line holds what the call did not know yet. A call in a
    helper's file also has `agent_id`, as a live call of a helper does."""
    seen: set[str] = set()
    stopped: set[str] = set()  # a resumed or copied conversation holds the same turns again
    try:
        oldest = datetime.datetime.fromisoformat(since).timestamp() - 86400 if since else 0.0  # a day for the zone
    except ValueError:
        oldest = 0.0
    for path in glob.iglob(os.path.join(os.path.expanduser(root), "**", "*.jsonl"), recursive=True):
        helper = f"{os.sep}subagents{os.sep}" in path
        turns = stops and not helper                                # a helper's turn is no turn of a session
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
                                   "tool_input": block.get("input"), "cwd": entry.get("cwd"),
                                   "past_transcript": path, "transcript_lines": number,
                                   **({"agent_id": os.path.basename(path)[:-len(".jsonl")].removeprefix("agent-")} if helper else {})}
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
            got, hold = outcome(config, name, payload)
            if got == "broken":
                found[name]["broken"] += 1
                continue
            if got == "none":
                continue
            found[name]["moments"] += 1
            if got in ("held", "alarm", "meant"):
                found[name]["held"] += 1
                # each held call has the same chance to be in the sample
                kept, count = found[name]["sample"], found[name]["held"]
                slot = len(kept) if len(kept) < sample else random.randrange(count)
                if slot < sample:
                    old = payload.get("tool_input", payload.get("last_assistant_message", ""))
                    old = old.get("command", old) if isinstance(old, dict) else old
                    entry = {"tool": payload.get("tool_name", "Stop"), "old": old, "say": hold.say}
                    if "transcript_lines" in payload:
                        path = payload.get("transcript_path") or payload["past_transcript"]
                        entry["at"] = f"{path}:{payload['transcript_lines']}"
                    if hold.tag:
                        entry["tag"] = hold.tag
                    if hold.new_input is not None:
                        entry["new"] = hold.new_input.get("command", hold.new_input)
                    kept[slot:slot + 1] = [entry]
    json.dump({"calls": calls, "flows": found}, out, indent=1, ensure_ascii=False)
    out.write("\n")


def _options(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="flows", description="One frame for many small checks.")
    ap.add_argument("--config", default=DEFAULT)
    ap.add_argument("action", nargs="?", choices=("set", "broken", "cases", "past"))
    ap.add_argument("rest", nargs="*")
    ap.add_argument("--flow", action="append")
    ap.add_argument("--why", default="")
    ap.add_argument("--since", default="")
    ap.add_argument("--until", default="9999")
    ap.add_argument("--sample", type=int, default=30)
    ap.add_argument("--root", default="~/.claude/projects")
    return ap.parse_args(argv)


@ending.ends(by_hand=("set", "broken", "cases", "past"))
def main(argv: list[str] | None = None) -> int:
    a = _options(list(sys.argv[1:] if argv is None else argv))
    if a.action == "set":
        if len(a.rest) != 2 or a.rest[1] not in MODES or not a.why.strip():
            print("give a flow, off, counts or holds, and --why", file=sys.stderr)
            return 1
        wanted = load(a.config)["flows"].get(a.rest[0])
        if a.rest[1] == "holds" and isinstance(wanted, dict) and "once" in wanted and wanted.get("broken") == "holds":
            print('"once" is for a message that must not be lost, and "broken": "holds" for an act that nobody can take back. '
                  "A flow with both would open its door at the second try, so take one of them out.", file=sys.stderr)
            return 1
        set_mode(a.config, a.rest[0], a.rest[1], a.why)
        return 0
    if a.action == "broken":
        print(json.dumps(failed(load(a.config).get("log") or LOG), indent=1))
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
