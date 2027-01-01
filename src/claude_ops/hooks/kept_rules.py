"""Give a session, and the helpers it starts, the instructions it keeps in its system prompt (see `claude_ops.kept_rules`).

`kept_rules.keep` writes the settings file that names this hook, so nobody installs it by hand. It answers four events:

    SessionStart    notes that the conversation has the copy when Claude Code has just built the system prompt (a new
                    conversation, /clear or a compaction), and adds the lines that changed in the files since the copy.
                    At a resume it adds them for the copy that the conversation has. Lines too long to add go to one
                    file, which the session is told to read
    PreToolUse      while such a file is owed, refuses a call that changes something until the conversation shows every
                    line of it since the last compaction. The tools and command lines that only read are not refused, nor is a tool named as a way out, and after WAVES tries the call goes
                    on and the person is told
    PreToolUse      on Agent, puts the files before the helper's task, unless the helper's kind never had them. On Workflow
                    it does the same for every helper that the script starts (see `_workflow`)
    SubagentStart   points a helper that has no copy in its task to the files. That is one of a workflow started by its
                    name, or by another workflow, because this hook never sees that script
    SubagentStop    sends such a helper back when it wants to end and has not read the files whole. Small models skip the
                    reading (2 of 4 did in a trial). After TRIES times it may end, and the person at the session is told.
                    Claude Code's own helper of a compaction ends here too, with an empty kind, and is left alone

It refuses only what the second entry says. To change a helper's task it has to answer "allow", and a deny or ask rule in the settings still goes
before that. For a workflow it does not answer "allow", so whoever is asked about a workflow today is still asked. When the
files cannot be read it says so to the session, because it then has the older text. Any other error ends the program with
its message, which Claude Code shows. A silent end would leave a helper without its instructions, and nobody would know.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from .. import kept_rules as kr
from ..transcript import lines_from_end
from . import commandline

#: the starts at which Claude Code builds the system prompt anew. A resume takes the one it had
BUILT = ("startup", "clear", "compact")
#: how often a helper is sent back to read the files. A kind without a tool that reads must be able to end
TRIES = 3
SENT_BACK = "You have not read the instructions of the person you work for."
#: a file counts as read when this part of its lines stood in what the helper was given. A line is compared by its start,
#: because the Read tool cuts a very long one, and the files may have changed by a few lines since
READ, START = 0.95, 120
#: how long a script the Workflow tool takes. A longer one would be refused, so it runs as it is, with the line for its helpers
LONGEST = 524_288
#: how often calls are refused before one goes on anyway, so that a session whose record this cannot read is never stuck.
#: Calls within WAVE_S of each other were made together and count as one try
WAVES, WAVE_S = 3, 5
#: how long the last result may take to reach the transcript, looked at LOOKS times
LAG_S, LOOKS = 0.5, 3
#: the tools that change something whatever they are given
CHANGING = {"Edit", "Write", "NotebookEdit", "REPL", "PowerShell", "SendMessage", "Artifact", "CronCreate", "CronDelete",
            "RemoteTrigger", "PushNotification", "SendUserFile", "Workflow"}
#: an MCP tool whose name begins with one of these words reads
READ_WORDS = {"get", "list", "read", "search", "find", "fetch", "view", "show", "describe", "status"}
#: what a script of ours begins with after its `meta`, and what its last line begins with
WRAP, TEXT = "; const __agent = agent;", "function __before() { return "


def _after_meta(script: str) -> int | None:
    """Where `export const meta = {...}` ends, or None when the script does not begin with one that can be read."""
    m = re.match(r"\s*(?:(?://[^\n]*\n|/\*.*?\*/)\s*)*export\s+const\s+meta\s*=\s*(?=\{)", script, re.S)
    if not m:
        return None
    depth = 0
    for t in re.finditer(r"""//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|[{}]""", script[m.end():], re.S):
        depth += {"{": 1, "}": -1}.get(t[0], 0)
        if not depth and t[0] == "}":
            return m.end() + t.end()
    return None


def _workflow(given: dict, cwd: str, before: str, without: set[str]) -> dict | None:
    """The input of a Workflow call whose script puts `before` in front of every helper's task, or None for a script this
    cannot see. The script's body becomes a function with its own `agent`, on the lines it had.

    The text is the last line of the script. In `args` it would come back to the session, because Claude Code repeats them
    when the workflow ends (39,000 tokens in a trial). A session that opens the script's file to change it sees only the
    start of that line, because the Read tool cuts long ones. A run that goes on from an earlier one keeps the text
    that one had, because with another text every helper would run again."""
    out, script, path = dict(given), given.get("script"), given.get("scriptPath")
    if path:
        try:
            script = (Path(cwd) / Path(path).expanduser()).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None                     # Claude Code says what is wrong with it
    if not isinstance(script, str):
        return None
    last = f"{TEXT}{json.dumps(before, ensure_ascii=False)} }}\n"
    if WRAP in script and f"\n{TEXT}" in script:
        if given.get("resumeFromRunId"):
            return None
        script = script[:script.rindex(f"\n{TEXT}") + 1] + last
    elif (at := _after_meta(script)) is None or re.search(r"\b(?:const|let|var|class|function)\s+agent\b", script):
        return None                         # a second name `agent` beside ours would be a syntax error
    else:
        script = (f"{script[:at]}{WRAP} return await (async agent => {{{script[at:].removeprefix(';')}\n}})((p, o) => typeof p !== 'string' || "
                  f"{json.dumps(sorted(without))}.includes(o?.agentType) ? __agent(p, o) : "
                  f"__agent(__before() + p, {{label: p.trim().slice(0, 60), ...o}}))\n{last}")
    if len(script) > LONGEST:
        return None
    out.pop("scriptPath", None)
    out["script"] = script
    return out


def _given(transcript: str) -> str:
    """Everything a helper was given, its task and the results of its tools, as one text."""
    out = []
    for line in Path(transcript).expanduser().read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:                  # the last line may still be on its way to the disk
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user":
            continue
        todo = [(entry.get("message") or {}).get("content")]
        while todo:
            part = todo.pop()
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, list):
                todo += part
            elif isinstance(part, dict):
                todo += [part.get("text"), part.get("content")]
    return "\n".join(out)


def _unread(given: str, files: list[str]) -> list[str]:
    """The files that this text does not hold nearly whole."""
    out = []
    for f in files:
        lines = {x.strip()[:START] for x in Path(f).read_text(encoding="utf-8").splitlines() if x.strip()}
        if sum(x in given for x in lines) < READ * len(lines):
            out.append(f)
    return out


def changes(payload: dict) -> bool:
    """Whether this call can change something. A command line counts unless every step of it is known to only read."""
    tool, given = str(payload.get("tool_name") or ""), payload.get("tool_input") or {}
    if tool in CHANGING:
        return True
    if tool in ("Agent", "Task"):
        return given.get("subagent_type") not in ("Explore", "Plan")
    if tool in ("Bash", "Monitor"):
        return not commandline.only_reads(str(given.get("command") or ""), payload.get("cwd") or ".")
    if tool.startswith("mcp__"):
        word = re.split(r"[_-]|(?<=[a-z])(?=[A-Z])", tool.split("__", 2)[-1])[0]
        return word.lower() not in READ_WORDS
    return False


def shown(transcript: str, since: float, call: str, want: set[str]) -> set[str]:
    """Which of the lines in `want` a tool showed to the session since its last compaction and since `since`. A result of
    the message that makes this call does not count, because the session has not seen it when it makes the call."""
    results, made_by = [], {}
    for line in lines_from_end(Path(transcript).expanduser()):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain") or entry.get("isCompactSummary"):
            continue
        if entry.get("subtype") == "compact_boundary":
            break
        at = entry.get("timestamp")
        if at and dt.datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() < since:
            continue                # a message that waited is written later and keeps its old time, so older ones do not end the search
        message = entry.get("message") or {}
        parts = message.get("content")
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and entry.get("type") == "assistant":
                made_by[part.get("id")] = message.get("id")
            elif part.get("type") == "tool_result" and entry.get("type") == "user":
                results.append((part.get("tool_use_id"), part.get("content")))
    now = made_by.get(call)
    got = set()
    for use, content in results:
        if now is not None and made_by.get(use) == now:
            continue
        texts = [content] if isinstance(content, str) else [p.get("text") for p in content or [] if isinstance(p, dict)]
        for text in texts:
            for ln in str(text or "").splitlines():
                bare = re.sub(r"^\s*\d+\t", "", ln).strip()
                if bare in want:
                    got.add(bare)
    return got


def _waves(times: list[float]) -> int:
    count, start = 0, None
    for t in times:
        if start is None or t - start > WAVE_S:
            count, start = count + 1, t
    return count


def gate(payload: dict, folder: Path, sleep=None, ways_out: Sequence[str] = ()) -> tuple[str | None, str | None]:
    """(why this call is refused, what the person is told), each None for nothing."""
    session = str(payload.get("session_id") or "")
    if payload.get("agent_id") or not re.fullmatch(r"[\w-]+", session):
        return None, None
    debt = kr.owed(folder, session)
    if debt is None or str(payload.get("tool_name") or "") in ways_out or not changes(payload):
        return None, None
    file, since, times = debt
    want = {ln.strip() for ln in Path(file).read_text(encoding="utf-8").splitlines() if ln.strip()}
    for look in range(LOOKS):
        missing = want - shown(payload["transcript_path"], since, str(payload.get("tool_use_id") or ""), want)
        if not missing:
            kr.settle(folder, session)
            return None, None
        if look + 1 < LOOKS:
            (sleep or time.sleep)(LAG_S)
    at = time.time()
    if _waves([*times, at]) > WAVES:
        kr.settle(folder, session)
        return None, f"This session goes on without having shown {file}, the lines of your instructions that changed."
    kr.refused(folder, session, at)
    return (f"Not yet. Your instructions changed, and {len(missing)} of the lines in {file} do not stand in this "
            "conversation. Read that file whole with the Read tool (allow_large true), follow it, and then make this call "
            "again. Reading that file is not refused."), None


def _before_helpers(payload: dict, copy: str, sources: list[str], without: set[str]) -> dict | None:
    """The input of an Agent or Workflow call with the files in front of each helper's task, or None."""
    given, flow = payload.get("tool_input") or {}, payload.get("tool_name") == "Workflow"
    if not flow and (not isinstance(given.get("prompt"), str) or given.get("subagent_type") in without):
        return None
    try:
        text = kr.text_of(sources)
    except (OSError, ValueError):
        text = Path(copy).read_text(encoding="utf-8")
    before = f"<rules>\n{text}</rules>\n\nYour task:\n"
    if flow:
        new = _workflow(given, payload.get("cwd") or ".", before, without)
        return {"updatedInput": new} if new else None
    return {"permissionDecision": "allow", "updatedInput": {**given, "prompt": before + given["prompt"]}}


def answer(payload: dict, copy: str, sources: list[str], skip: list[str], ways_out: Sequence[str] = ()) -> dict | None:
    """What the hook prints for this event, or None for nothing."""
    event = payload.get("hook_event_name")
    without = {*kr.WITHOUT, *skip}
    if event == "SessionStart":
        session = str(payload.get("session_id") or "")
        if payload.get("agent_id") or not re.fullmatch(r"[\w-]+", session):
            return None
        built = payload.get("source") in BUILT
        # a resumed conversation still has the copy its prompt was built with, which may be older than the one named here
        folder = Path(copy).parent
        kr.settle(folder, session)          # first, so that a fault further down leaves no old refusal standing
        has = copy if built else kr.loaded(folder, session)
        if not has:
            return None
        try:
            said = kr._lines_since(has, sources)
            if len(said) > kr.MOST:
                file, said = kr.to_read(has, sources, said)
                # the compaction is not in the transcript yet when this runs, so only what comes from now on counts
                kr.owe(folder, session, file, time.time() if built else 0)
        except (OSError, ValueError) as e:
            there = [s for s in sources if Path(s).is_file()]
            said = (f"What changed in your instruction files since this session was started cannot be told ({e}). "
                    + (f"Read {' and '.join(there)} whole with the Read tool (allow_large true) before anything else, and follow that text "
                       "where it differs." if there else "You have them as they were then."))
        if built:
            mark = kr._mark(copy, session)
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(copy + "\n", encoding="utf-8")
        return {"additionalContext": said} if said else None
    if event == "PreToolUse":
        tool = str(payload.get("tool_name") or "")
        try:
            why, note = gate(payload, Path(copy).parent, ways_out=ways_out)
        except Exception as e:              # a fault of the check never locks a session out of its tools
            why, note = None, f"The check for changed instructions could not run, so the call goes on ({type(e).__name__}: {e})."
        if why:
            return {"permissionDecision": "deny", "permissionDecisionReason": why}
        if tool and tool not in ("Agent", "Task", "Workflow"):
            return {"systemMessage": note} if note else None
        out = _before_helpers(payload, copy, sources, without)
        return {**(out or {}), "systemMessage": note} if note else out
    if event == "SubagentStart" and payload.get("agent_type") not in without:
        files = " and ".join(sources if all(Path(s).is_file() for s in sources) else [copy])
        return {"additionalContext": (
            "The instructions of the person you work for hold for you too. When your task does not begin with them, between "
            f"<rules> and </rules>, read {files} whole with the Read tool (allow_large true) before anything else.")}
    if event == "SubagentStop" and payload.get("agent_type") and payload["agent_type"] not in without:
        given = _given(payload["agent_transcript_path"])
        files = _unread(given, sources if all(Path(s).is_file() for s in sources) else [copy])
        if not files:
            return None
        if given.count(SENT_BACK) >= TRIES:
            return {"systemMessage": f"A helper ({payload.get('agent_type')}) ended without reading {' and '.join(files)}, though it was "
                                     f"asked {TRIES} times."}
        return {"decision": "block", "reason": (
            f"{SENT_BACK} They hold for you too. Read {' and '.join(files)} whole with the Read tool (allow_large true) now. Then look at "
            "what you did, correct what breaks them, and give your whole answer again, in the form you were asked for.")}
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--copy", required=True)
    ap.add_argument("--source", action="append", required=True)
    ap.add_argument("--skip", action="append", default=[])
    ap.add_argument("--way-out", action="append", default=[])
    a = ap.parse_args(argv)
    payload = json.load(sys.stdin)
    if out := answer(payload, a.copy, a.source, a.skip, a.way_out):
        if payload["hook_event_name"] == "SubagentStop":             # its answer stands at the top level
            print(json.dumps(out))
        else:
            top = {"systemMessage": out.pop("systemMessage")} if "systemMessage" in out else {}
            if out:
                top["hookSpecificOutput"] = {"hookEventName": payload["hook_event_name"], **out}
            print(json.dumps(top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
