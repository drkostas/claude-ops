"""Give a session, and the helpers it starts, the instructions it keeps in its system prompt (see `claude_ops.kept_rules`).

`kept_rules.keep` writes the settings file that names this hook, so nobody installs it by hand. It answers four events:

    SessionStart    notes that the conversation has the copy when Claude Code has just built the system prompt (a new
                    conversation, /clear or a compaction), and adds the lines that changed in the files since the copy.
                    At a resume it adds them for the copy that the conversation has
    PreToolUse      on Agent, puts the files before the helper's task, unless the helper's kind never had them. On Workflow
                    it does the same for every helper that the script starts (see `_workflow`)
    SubagentStart   points a helper that has no copy in its task to the files. That is one of a workflow started by its
                    name, or by another workflow, because this hook never sees that script
    SubagentStop    sends such a helper back when it wants to end and has not read the files whole. Small models skip the
                    reading (2 of 4 did in a trial). After TRIES times it may end, and the person at the session is told.
                    Claude Code's own helper of a compaction ends here too, with an empty kind, and is left alone

It refuses no tool. To change a helper's task it has to answer "allow", and a deny or ask rule in the settings still goes
before that. For a workflow it does not answer "allow", so whoever is asked about a workflow today is still asked. When the
files cannot be read it says so to the session, because it then has the older text. Any other error ends the program with
its message, which Claude Code shows. A silent end would leave a helper without its instructions, and nobody would know.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .. import kept_rules as kr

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


def answer(payload: dict, copy: str, sources: list[str], skip: list[str]) -> dict | None:
    """What the hook prints for this event, or None for nothing."""
    event = payload.get("hook_event_name")
    without = {*kr.WITHOUT, *skip}
    if event == "SessionStart":
        session = str(payload.get("session_id") or "")
        if payload.get("agent_id") or not re.fullmatch(r"[\w-]+", session):
            return None
        built = payload.get("source") in BUILT
        # a resumed conversation still has the copy its prompt was built with, which may be older than the one named here
        has = copy if built else kr.loaded(Path(copy).parent, session)
        if not has:
            return None
        try:
            said = kr.changed(has, sources)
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
    a = ap.parse_args(argv)
    payload = json.load(sys.stdin)
    if out := answer(payload, a.copy, a.source, a.skip):
        plain = payload["hook_event_name"] == "SubagentStop"        # its answer stands at the top level
        print(json.dumps(out if plain else {"hookSpecificOutput": {"hookEventName": payload["hook_event_name"], **out}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
