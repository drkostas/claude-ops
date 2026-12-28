"""Keep a session's instruction files loaded when its conversation is shortened.

Claude Code reads `~/.claude/CLAUDE.md` anew at every start and after every compaction, and it puts the text behind the
system prompt, in a part it builds again each time. With long instructions and long conversations that is most of what
a compaction writes to the prompt cache. The system prompt itself stays cached, and every session of one model shares it.
So a session can take the same text as part of its system prompt:

    kept = kept_rules.keep([Path("~/.claude/CLAUDE.md").expanduser()], folder)
    chat.claude_command("build", mode, kept=kept)

`keep` writes a copy of the files and a settings file that leaves the files themselves out (`claudeMdExcludes`), so the
text stands in the session once. Both names are in the start line and nowhere else. A session started any other way reads
the files as before, and a copy that is missing stops the start with an error. No session runs without its instructions.

Three things would be lost without the hooks that the settings file names (`claude_ops.hooks.kept_rules`):

- Claude Code reads the copy once, when the program starts. After a compaction the hook adds the lines that changed since.
- A helper that gets CLAUDE.md does not get its parent's system prompt. The hook puts the copy before the helper's task,
  and points a helper that a workflow started to the file.
- A resumed conversation keeps the system prompt it had until its next compaction. Claude Code tells it that the
  files were removed, so until then it has no instructions. The hook leaves a file with the conversation's id in
  `folder/loaded` when the text has really arrived. Give a running conversation this start line only together with a
  compaction right after it, and look with `loaded` before it works on.

All sessions share the text only while it is the same to the letter. So `keep` gives one copy to every start of a day, and
a change of that day reaches a session through the hook. The next day's first start writes a new copy.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import shlex
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

#: the flag that adds the copy to the system prompt, and the one without which no two folders share it
FILE_FLAG = "--append-system-prompt-file"
SHARE_FLAG = "--exclude-dynamic-system-prompt-sections"
#: the kinds of helper that never read CLAUDE.md, or that have their parent's whole prompt
WITHOUT = ("Explore", "Plan", "fork")
#: the most a hook may add to a session, under Claude Code's own cut at 10,000 characters
MOST = 9500
HEAD = ("These are the instructions of the person you work for. They hold for every project, they go before any default "
        "behaviour, and you follow them exactly as they are written.")


@dataclasses.dataclass(frozen=True)
class Kept:
    """What a start line needs: the copy, and the two settings files, without and with ultracode."""
    file: str
    settings: str
    ultracode: str

    def flags(self, ultracode: bool = False) -> list[str]:
        return ["--settings", self.ultracode if ultracode else self.settings, FILE_FLAG, self.file, SHARE_FLAG]


def text_of(sources: Iterable[Path | str]) -> str:
    """The files as one text, each under its own name. An empty or unreadable file raises, so nobody starts with half."""
    parts = [HEAD]
    for p in sources:
        body = Path(p).read_text(encoding="utf-8")
        if not body.strip():
            raise ValueError(f"{p} is empty")
        parts.append(f"Contents of {p}:\n\n{body.rstrip()}")
    if len(parts) == 1:
        raise ValueError("no instruction file was named")
    return "\n\n".join(parts) + "\n"


def _sha(text: str, letters: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:letters]


def _write(path: Path, text: str) -> None:
    """The whole file or none of it, and nothing when it stands there already."""
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    new = path.with_name(f".{path.name}.{os.getpid()}")
    new.write_text(text, encoding="utf-8")
    os.replace(new, path)


def settings_of(copy: Path, sources: Sequence[Path | str], *, skip: Sequence[str] = (), python: str = sys.executable,
                pythonpath: str | None = None, leave_out: Sequence[Path | str] = ()) -> dict:
    """The settings of a session that has `copy`: its files left out, and the three hooks."""
    words = [python, "-P", "-m", "claude_ops.hooks.kept_rules", "--copy", str(copy)]
    for s in sources:
        words += ["--source", str(s)]
    for s in skip:
        words += ["--skip", s]
    line = (f"PYTHONPATH={shlex.quote(pythonpath)} " if pythonpath else "") + shlex.join(words)
    hook = {"hooks": [{"type": "command", "command": line, "timeout": 20}]}
    return {"claudeMdExcludes": [str(s) for s in [*sources, *leave_out]],
            "hooks": {"SessionStart": [hook], "SubagentStart": [hook], "PreToolUse": [{"matcher": "Agent|Task", **hook}]}}


def keep(sources: Sequence[Path | str], folder: Path | str, *, skip: Sequence[str] = (), today: dt.date | None = None,
         python: str = sys.executable, pythonpath: str | None = None, leave_out: Sequence[Path | str] = ()) -> Kept:
    """The copy that a start of today takes, written when today has none yet.

    `skip` names more kinds of helper that never read these files. `leave_out` names files that the session does not
    read any more and that are not in the copy. A copy is never changed or deleted, because running sessions name it."""
    folder, day = Path(folder), (today or dt.date.today()).isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    now = text_of(sources)
    first = f"{day}-{_sha(chr(10).join(str(s) for s in sources), 6)}"        # another set of files is another copy
    copy = next(iter(sorted(folder.glob(f"{first}-*.md"))), None)
    if copy is None:
        copy = folder / f"{first}-{_sha(now, 12)}.md"
        _write(copy, now)
    made = settings_of(copy, sources, skip=skip, python=python, pythonpath=pythonpath, leave_out=leave_out)
    out = []
    for word, more in (("settings", {}), ("ultracode", {"ultracode": True})):
        text = json.dumps({**made, **more}, indent=1) + "\n"
        p = folder / f"{copy.stem}-{word}-{_sha(text, 8)}.json"
        _write(p, text)
        out.append(str(p))
    return Kept(str(copy), *out)


def with_ultracode(settings: str, on: bool) -> str:
    """The settings file beside this one, with ultracode on or off, or `settings` when there is none."""
    p = Path(settings)
    m = re.match(r"^(.*)-(settings|ultracode)-[0-9a-f]{8}\.json$", p.name)
    if not m or (m[2] == "ultracode") == on:
        return settings
    want = {k: v for k, v in json.loads(p.read_text(encoding="utf-8")).items() if k != "ultracode"}
    if on:
        want["ultracode"] = True
    text = json.dumps(want, indent=1) + "\n"
    other = p.with_name(f"{m[1]}-{'ultracode' if on else 'settings'}-{_sha(text, 8)}.json")
    return str(other) if other.is_file() else settings


def changed(copy: Path | str, sources: Sequence[Path | str]) -> str:
    """What a session that has `copy` must know of the files now, or "" when they are the same."""
    old, now = Path(copy).read_text(encoding="utf-8"), text_of(sources)
    if old == now:
        return ""
    lines = [ln for ln in difflib.unified_diff(old.splitlines(), now.splitlines(), lineterm="", n=0)
             if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    said = ("Your instructions changed since this session was started. A line that begins with - no longer holds, and a line "
            "that begins with + holds from now on.\n" + "\n".join(lines))
    if len(said) <= MOST:
        return said
    return ("Your instructions changed since this session was started, by more than fits here. Read these files whole before "
            "you go on, and follow them where they differ from your system prompt: " + ", ".join(str(s) for s in sources))


def _mark(copy: Path | str, session: str) -> Path:
    return Path(copy).parent / "loaded" / session


def loaded(folder: Path | str, session: str) -> str | None:
    """The copy that this conversation has in its system prompt, or None when nothing says that it has one."""
    try:
        return (Path(folder) / "loaded" / session).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def forget(folder: Path | str, session: str) -> None:
    """For a conversation that goes back to reading the files themselves."""
    (Path(folder) / "loaded" / session).unlink(missing_ok=True)
