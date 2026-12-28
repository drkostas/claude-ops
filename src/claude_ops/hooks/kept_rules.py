"""Give a session, and the helpers it starts, the instructions it keeps in its system prompt (see `claude_ops.kept_rules`).

`kept_rules.keep` writes the settings file that names this hook, so nobody installs it by hand. It answers three events:

    SessionStart    notes that the conversation has the copy when Claude Code has just built the system prompt (a new
                    conversation, /clear or a compaction), and adds the lines that changed in the files since the copy.
                    At a resume it adds them for the copy that the conversation has
    PreToolUse      on Agent, puts the copy before the helper's task, unless the helper's kind never had these files
    SubagentStart   points a helper that has no copy in its task, one that a workflow started, to the file

It refuses nothing. To change a helper's task it has to answer "allow", and a deny or ask rule in the settings still goes
before that. When the files cannot be read it says so to the session, because it then has the older text. Any other error
ends the program with its message, which Claude Code shows. A silent end would leave a helper without its instructions,
and nobody would know.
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
        given = payload.get("tool_input") or {}
        if not isinstance(given.get("prompt"), str) or given.get("subagent_type") in without:
            return None
        try:
            text = kr.text_of(sources)
        except (OSError, ValueError):
            text = Path(copy).read_text(encoding="utf-8")
        return {"permissionDecision": "allow",
                "updatedInput": {**given, "prompt": f"<rules>\n{text}</rules>\n\nYour task:\n{given['prompt']}"}}
    if event == "SubagentStart" and payload.get("agent_type") not in without:
        files = " and ".join(sources if all(Path(s).is_file() for s in sources) else [copy])
        return {"additionalContext": (
            "The instructions of the person you work for hold for you too. When your task does not begin with them, between "
            f"<rules> and </rules>, read {files} whole with the Read tool (allow_large true) before anything else.")}
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--copy", required=True)
    ap.add_argument("--source", action="append", required=True)
    ap.add_argument("--skip", action="append", default=[])
    a = ap.parse_args(argv)
    payload = json.load(sys.stdin)
    if out := answer(payload, a.copy, a.source, a.skip):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": payload["hook_event_name"], **out}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
