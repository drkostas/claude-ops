"""Have a session read a skill as a file, so that its text does not come back after every compaction (a PreToolUse hook).

Claude Code puts the text of each skill that was opened back into the conversation after a compaction, for as long as
the conversation lives. For a skill that holds rules that is right. For a guide to one job that ended days ago it is
text the model reads again with every step. A file that was read with the Read tool leaves only its path behind, and
the model reads it again when it needs it.

This hook answers a call of the Skill tool with the path of the skill's file and asks for the Read tool. Nothing is
lost: the same text is one call away. It lets the call go on when a file would not be the same thing:

- the skill is named with `--keep` (a skill that holds rules, for example)
- its text is made at the call (`$ARGUMENTS`, or a command between !`...`), or it runs in a helper of its own (`context: fork`),
  or its front matter gives it tools, a model or an effort
- no file of it is found, as with the skills that are built into Claude Code

    python3 -P -m claude_ops.hooks.guide_files --keep house-rules --also ~/guides

`--also` names a folder with files called `<skill>.md`, for a skill without a file of its own. Put the hook on the matcher
`Skill`, in the settings of the sessions that should have it. A skill the person types as /name does not pass here.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from . import ending

#: what makes a skill more than its text
MADE = re.compile(r"\$ARGUMENTS|\$\d|!`")
FRONT = re.compile(r"^(?:context|allowed-tools|disallowed-tools|model|effort|hooks|agent)\s*:", re.M)


def file_of(name: str, cwd: str, also: str | None = None) -> Path | None:
    """The file with the text of this skill: the project's, the person's own, or one from `also`."""
    if not re.fullmatch(r"[\w.-]+", name):
        return None
    places = [Path(d) / ".claude" / "skills" / name / "SKILL.md" for d in (cwd, os.path.expanduser("~")) if d]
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
    return (f"the guide {name} is read as a file here, so that its text does not come back after every compaction. "
            f"Read {path} whole with the Read tool now and follow it. Paths in it start at {path.parent}. "
            f"After a compaction, read it again when the job still goes on.{with_args}")


@ending.ends
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="guide_files", description="Have a session read a skill as a file.")
    ap.add_argument("--keep", action="append", default=[], help="a skill that opens as before (repeatable)")
    ap.add_argument("--also", help="a folder with <skill>.md files, for skills without a file of their own")
    a = ap.parse_args(argv)
    why = check(json.load(sys.stdin), set(a.keep), a.also)
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
