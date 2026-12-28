"""Have a session read a skill as a file, so that its text does not come back after every compaction (a PreToolUse and a SessionStart hook).

Claude Code puts the text of each skill that was opened back into the conversation after a compaction, for as long as
the conversation lives. For a skill that holds rules that is right. For a guide to one job that ended days ago it is
text the model reads again with every step. The text of a file that was read does not come back.

On PreToolUse this hook answers a call of the Skill tool with the path of the skill's file and asks for the Read tool,
and it notes the path for the conversation. On SessionStart after a compaction it names the noted files in one line, so
that a job that still goes on can read its guide again. Claude Code names files by itself too, but only a few of the
newest, and a guide from the start of a long job is not among them.

It lets the call go on when a file would not be the same thing:

- the skill is named with `--keep` (a skill that holds rules, for example)
- its text is made at the call (`$ARGUMENTS`, `${CLAUDE_SKILL_DIR}`, named arguments, a command after an exclamation mark), or
  it runs in a helper of its own (`context: fork`), or its front matter gives it tools, a model or an effort
- no file of it is found, as with the skills that are built into Claude Code

    python3 -P -m claude_ops.hooks.guide_files --keep house-rules --also ~/guides

`--also` names a folder with files called `<skill>.md`, for a skill without a file of its own. Put the same command on
PreToolUse with the matcher `Skill` and on SessionStart with the matcher `compact`, in the settings of the sessions that
should have it. A skill the person types as /name does not pass here.

After a compaction Claude Code brings back at most the first 5,000 tokens of a skill, while a job that goes on reads the
whole file again. So a long guide for a job over many compactions can cost more this way. Name such a one with `--keep`.

The paths are kept in a small file for each conversation, in `CLAUDE_OPS_GUIDE_FILES`, else
`~/.local/state/claude-ops/guide-files`. Such a file ends in `.guides`, and one that nobody wrote to for 60 days is removed.
A helper reads the file too and makes no note, because the note would go to the conversation that started it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from . import ending

#: the ending of the notes, so that the clean-up never touches a file of somebody else
ENDING = ".guides"
#: what makes a skill more than its text
MADE = re.compile(r"\$ARGUMENTS|\$\d|!`|\$\{CLAUDE_|^\s*```!", re.M)
FRONT = re.compile(r"^(?:context|arguments|allowed-tools|disallowed-tools|model|effort|hooks|agent)\s*:", re.M)


def file_of(name: str, cwd: str, also: str | None = None) -> Path | None:
    """The file with the text of this skill: the person's own, the project's (the order of Claude Code), or one from `also`."""
    if not re.fullmatch(r"[\w.-]+", name):
        return None
    places = [Path(d) / ".claude" / "skills" / name / "SKILL.md" for d in (os.path.expanduser("~"), cwd) if d]
    if also:
        places.append(Path(also).expanduser() / f"{name}.md")
    return next((p for p in places if p.is_file()), None)


def check(payload: dict, keep: set[str] = frozenset(), also: str | None = None) -> str | None:
    """What to say instead of opening the skill, or None when the call goes on."""
    if payload.get("tool_name") != "Skill":
        return None
    asked = payload.get("tool_input") or {}
    name = str(asked.get("skill") or "")
    if not name or name in keep:
        return None
    path = file_of(name, str(payload.get("cwd") or ""), also)
    if path is None:
        return None
    text = path.read_text(encoding="utf-8")
    front = text.split("\n---", 1)[0] if text.startswith("---") else ""
    if MADE.search(text) or FRONT.search(front):
        return None
    with_args = " Your arguments are not part of the file, so keep them in mind." if asked.get("args") else ""
    return (f"the guide '{name}' is read as a file here, so that its text does not come back after every compaction. "
            f"Read {path} with the Read tool now, to its end and in parts when it is long, and follow it. "
            f"Paths in it start at {path.parent}.{with_args}")


def notes(session: str) -> Path | None:
    """The file that holds the paths this conversation was sent to."""
    if not re.fullmatch(r"[\w-]+", session):
        return None
    folder = os.environ.get("CLAUDE_OPS_GUIDE_FILES") or "~/.local/state/claude-ops/guide-files"
    return Path(folder).expanduser() / f"{session}{ENDING}"


def remember(session: str, path: Path) -> None:
    """Note the path for this conversation, the newest last, and remove notes nobody wrote to for 60 days."""
    note = notes(session)
    if note is None:
        return
    note.parent.mkdir(parents=True, exist_ok=True)
    had = note.read_text(encoding="utf-8").splitlines() if note.is_file() else []
    note.write_text("\n".join([p for p in had if p != str(path)] + [str(path)]) + "\n", encoding="utf-8")
    for old in note.parent.glob(f"*{ENDING}"):
        if old.is_file() and time.time() - old.stat().st_mtime > 60 * 86400:
            old.unlink(missing_ok=True)


def reminder(payload: dict) -> str | None:
    """The line for a conversation that was just compacted, or None when it was sent to no file."""
    note = notes(str(payload.get("session_id") or ""))
    if payload.get("source") != "compact" or note is None or not note.is_file():
        return None
    paths = [p for p in note.read_text(encoding="utf-8").splitlines() if p and Path(p).is_file()]
    if not paths:
        return None
    return f"Guides that this conversation read as files: {', '.join(paths)}. Read one again if its job still goes on."


@ending.ends
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="guide_files", description="Have a session read a skill as a file.")
    ap.add_argument("--keep", action="append", default=[], help="a skill that opens as before (repeatable)")
    ap.add_argument("--also", help="a folder with <skill>.md files, for skills without a file of their own")
    a = ap.parse_args(argv)
    payload = json.load(sys.stdin)
    if payload.get("hook_event_name") == "SessionStart":
        line = reminder(payload)
        if line:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": line}}))
        return 0
    why = check(payload, set(a.keep), a.also)
    if why:
        if not payload.get("agent_id"):
            remember(str(payload.get("session_id") or ""), file_of(str(payload["tool_input"]["skill"]), str(payload.get("cwd") or ""), a.also))
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
