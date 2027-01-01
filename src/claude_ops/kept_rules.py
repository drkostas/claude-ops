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

A change that is too long for the hook is written to one file that holds only the changed lines, or the new text whole
when that is shorter than the list of changes. The session is
told to read it, and the hook refuses calls that change something until the conversation shows the whole file.

Three things would be lost without the hooks that the settings file names (`claude_ops.hooks.kept_rules`):

- Claude Code reads the copy once, when the program starts. After a compaction and at a restart the hook adds the lines
  that changed since.
- A helper that gets CLAUDE.md does not get its parent's system prompt. The hook puts the copy before the helper's task,
  and of every helper that a workflow's script starts. A script it cannot see (one started by its name) gets a pointer
  to the file for its helpers, and they cannot end before they have read it whole.
- A resumed conversation keeps the system prompt it had until its next compaction. Claude Code tells it that the
  files were removed, so until then it has no instructions. The hook leaves a file with the conversation's id in
  `folder/loaded` when the text has really arrived. Give a running conversation this start line only together with a
  compaction right after it, and look with `loaded` before it works on.

All sessions share the text only while it is the same to the letter. So `keep` gives one copy to every start of a day, and
a change of that day reaches a session through the hook. The next day's first start writes a new copy, and so does a start
after a change that is too long for the hook. A session with an older copy then reads the changed lines after each
compaction. `fits` says so, and the way out is a new start on the new copy, together with a compaction.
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
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

#: the flag that adds the copy to the system prompt, and the one without which no two folders share it
FILE_FLAG = "--append-system-prompt-file"
SHARE_FLAG = "--exclude-dynamic-system-prompt-sections"
#: the kinds of helper that never read CLAUDE.md, or that have their parent's whole prompt
WITHOUT = ("Explore", "Plan", "fork")
#: the most a hook may add to a session, under Claude Code's own cut at 10,000 characters
MOST = 9500
#: a longer line is cut into pieces in the file of changes, because the Read tool shows only the start of a very long one
WIDE = 1000
#: the tools whose calls the second PreToolUse entry sees. The hook decides which of them change something
ACTS = (r"^(?:Bash|PowerShell|REPL|Monitor|Edit|Write|NotebookEdit|SendMessage|Artifact|CronCreate|CronDelete|RemoteTrigger"
        r"|PushNotification|SendUserFile|mcp__.*)$")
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


#: `@path` as Claude Code reads it: at a word's start, a space in the path behind a backslash, never in code
_FENCED = re.compile(r"^ {0,3}(`{3,}|~{3,}).*?(?:^ {0,3}\1[`~]*[ \t]*$|\Z)", re.M | re.S)
_SPAN = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
_INCLUDE = re.compile(r"(?<!\S)@((?:\\ |\S)+)")


def includes(source: Path | str) -> list[Path]:
    """The files that `source` includes with `@path`, as Claude Code reads it. A word such as @someone names no file."""
    here = Path(source)
    text = _SPAN.sub(" ", _FENCED.sub("", here.read_text(encoding="utf-8")))
    out = []
    for word in _INCLUDE.findall(text):
        word = word.replace("\\ ", " ")
        for name in dict.fromkeys((word, word.rstrip(".,;:!?)"))):         # a sentence may end behind the path
            try:
                p = here.parent / Path(name).expanduser()
                found = p.is_file()
            except (OSError, RuntimeError, ValueError):
                continue
            if name and found:
                out.append(p)
                break
    return out


def _whole(sources: Sequence[Path | str], leave_out: Sequence[Path | str]) -> None:
    """Refuse a set that includes a file nobody named. The copy keeps the line `@MORE.md` and not the text behind it, and
    the settings take away the file that would have loaded it, so its rules would be gone without a word."""
    known = {Path(p).expanduser().resolve() for p in (*sources, *leave_out)}
    for s in sources:
        for p in includes(s):
            if p.resolve() not in known:
                raise ValueError(f"{s} includes {p}, which is neither among the sources nor in leave_out")


def _sha(text: str, letters: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:letters]


#: the names `keep` gives its settings files
_SETTINGS = re.compile(r"^(.*)-(settings|ultracode)-[0-9a-f]{8}\.json$")


def ours(settings: str) -> bool:
    """Whether this settings file is one that `keep` writes. It names no model, where another file may."""
    return bool(_SETTINGS.match(Path(settings).name))


def has_ultracode(settings: str) -> bool:
    """Whether this settings file of `keep` is the one with ultracode on, read from its name, so also once it is gone."""
    m = _SETTINGS.match(Path(settings).name)
    return bool(m) and m[2] == "ultracode"


def _write(path: Path, text: str) -> None:
    """The whole file or none of it, and nothing when it stands there already."""
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    new = path.with_name(f".{path.name}.{os.getpid()}")
    new.write_text(text, encoding="utf-8")
    os.replace(new, path)


#: `python -P -m claude_ops.hooks.kept_rules` for every Python this package runs on, since -P came with 3.11. The folder
#: that the session works in must not be searched for modules, because a json.py there would run in the hook's place
_RUN = "import sys; sys.path[:] = [p for p in sys.path if p]; from claude_ops.hooks.kept_rules import main; sys.exit(main())"


def settings_of(copy: Path, sources: Sequence[Path | str], *, skip: Sequence[str] = (), ways_out: Sequence[str] = (),
                python: str = sys.executable, pythonpath: str | None = None, leave_out: Sequence[Path | str] = (), more: Mapping | None = None) -> dict:
    """The settings of a session that has `copy`: its files left out, and the four hooks. `more` adds settings of the
    session: a key extends a list that is already there, `hooks` are appended after the built-in ones, and any other key
    is set as given."""
    words = [python, "-c", _RUN, "--copy", str(copy)]
    for s in sources:
        words += ["--source", str(s)]
    for s in skip:
        words += ["--skip", s]
    for tool in ways_out:
        words += ["--way-out", tool]
    line = (f"PYTHONPATH={shlex.quote(pythonpath)} " if pythonpath else "") + shlex.join(words)
    hook = {"hooks": [{"type": "command", "command": line, "timeout": 20}]}
    out = {"claudeMdExcludes": [str(s) for s in [*sources, *leave_out]],
           "hooks": {"SessionStart": [hook], "SubagentStart": [hook], "SubagentStop": [hook],
                     "PreToolUse": [{"matcher": "Agent|Task|Workflow", **hook}, {"matcher": ACTS, **hook}]}}
    for key, value in (more or {}).items():
        if key == "hooks":
            for event, items in value.items():
                out["hooks"][event] = [*out["hooks"].get(event, []), *items]
        elif isinstance(out.get(key), list) and isinstance(value, list):
            out[key] = [*out[key], *value]
        else:
            out[key] = value
    return out


def keep(sources: Sequence[Path | str], folder: Path | str, *, skip: Sequence[str] = (), ways_out: Sequence[str] = (),
         today: dt.date | None = None, python: str = sys.executable, pythonpath: str | None = None, leave_out: Sequence[Path | str] = (),
         more: Mapping | None = None) -> Kept:
    """The copy that a start of today takes, written when today has none yet, or none whose changes since fit in the hook.

    `skip` names more kinds of helper that never read these files. `ways_out` names the tools with which a session asks
    for a new start on the newest copy. They are not refused while a file is owed, because such a start brings the whole
    new text. `leave_out` names files that the session does not
    read any more and that are not in the copy. A file that a source includes with `@path` has to be in one of the two,
    or this raises. A copy is never changed or deleted, because running sessions name it, so `folder` is one that no
    clean-up empties, and its path holds no space (`update.resume_line` reads a command line word by word)."""
    folder, day = Path(folder), (today or dt.date.today()).isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    _whole(sources, leave_out)
    now = text_of(sources)
    first = f"{day}-{_sha(chr(10).join(str(s) for s in sources), 6)}"        # another set of files is another copy
    copies = sorted(folder.glob(f"{first}-*.md"), key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    copy = next((c for c in copies if fits(c, sources)), None)
    if copy is None:
        copy = folder / f"{first}-{_sha(now, 12)}.md"
        _write(copy, now)
    made = settings_of(copy, sources, skip=skip, ways_out=ways_out, python=python, pythonpath=pythonpath, leave_out=leave_out, more=more)
    out = []
    for word, flag in (("settings", {}), ("ultracode", {"ultracode": True})):
        text = json.dumps({**made, **flag}, indent=1) + "\n"
        p = folder / f"{copy.stem}-{word}-{_sha(text, 8)}.json"
        _write(p, text)
        out.append(str(p))
    return Kept(str(copy), *out)


def with_ultracode(settings: str, on: bool) -> str:
    """The settings file beside this one, with ultracode on or off, or `settings` when there is none."""
    p = Path(settings)
    m = _SETTINGS.match(p.name)
    if not m or (m[2] == "ultracode") == on:
        return settings
    want = {k: v for k, v in json.loads(p.read_text(encoding="utf-8")).items() if k != "ultracode"}
    if on:
        want["ultracode"] = True
    text = json.dumps(want, indent=1) + "\n"
    other = p.with_name(f"{m[1]}-{'ultracode' if on else 'settings'}-{_sha(text, 8)}.json")
    return str(other) if other.is_file() else settings


def _lines_since(copy: Path | str, sources: Sequence[Path | str]) -> str:
    """Every line that changed since `copy`, with how to read it, however long, or "" when they are the same."""
    old, now = Path(copy).read_text(encoding="utf-8"), text_of(sources)
    if old == now:
        return ""
    diff = list(difflib.unified_diff(old.splitlines(), now.splitlines(), lineterm="", n=0))[2:]     # without the two names
    lines = [ln for ln in diff if ln[:1] in "+-"]
    return ("Your instructions changed since this session was started. A line that begins with - no longer holds, and a line "
            "that begins with + holds from now on. When a new line names a file as @path, read that file too.\n" + "\n".join(lines))


def fits(copy: Path | str, sources: Sequence[Path | str]) -> bool:
    """Whether the hook can tell a session with `copy` every line that changed since. A copy that is gone never fits.
    When this is False, the session reads the changed lines after each compaction until it is started on a new copy."""
    if not Path(copy).is_file():
        return False
    return len(_lines_since(copy, sources)) <= MOST


def changed(copy: Path | str, sources: Sequence[Path | str]) -> str:
    """What a session that has `copy` must know of the files now, or "" when they are the same."""
    said = _lines_since(copy, sources)
    return said if len(said) <= MOST else to_read(copy, sources, said)[1]


def to_read(copy: Path | str, sources: Sequence[Path | str], said: str) -> tuple[Path, str]:
    """(the file that the session reads, what it is told) for a change that is too long for the hook. `said` is what
    `_lines_since` gives. After a rewrite that list holds every old line and every new one and is longer than the new
    text, so the session then gets the new text whole instead."""
    now = text_of(sources)
    if len(said) > len(now):
        path = change_file(copy, now)
        return path, (
            "Your instructions were written anew since this session was started. The new text stands whole in "
            f"{path}, and it holds in place of the older one that you have. {_READ_IT}")
    path = change_file(copy, said)
    return path, read_first(path)


def change_file(copy: Path | str, said: str) -> Path:
    """The changed lines, or the whole new text, in a file beside the copies, named by what it holds. It is never changed, so the
    session that was told to read it reads what it was told, even when the instruction files change again."""
    folder = Path(copy).parent / "changed"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [piece for ln in said.splitlines() for piece in [ln[i:i + WIDE] for i in range(0, len(ln), WIDE)] or [""]]
    path = folder / f"{_sha(said, 12)}.md"
    _write(path, "\n".join(lines) + "\n")
    return path


_READ_IT = "Read that file whole with the Read tool (allow_large true) now. Until then every call that changes something is refused."


def read_first(path: Path | str) -> str:
    return ("Your instructions changed since this session was started, by more than fits here. The changed lines, and only "
            f"those, are in {path}. {_READ_IT}")


def _debt(folder: Path | str, session: str) -> Path:
    return Path(folder) / "owed" / session


def owe(folder: Path | str, session: str, file: Path | str, since: float) -> None:
    """This conversation has to show `file`, in a result that is not older than `since`."""
    debt = _debt(folder, session)
    debt.parent.mkdir(parents=True, exist_ok=True)
    _write(debt, json.dumps({"file": str(file), "since": since}) + "\n")


def owed(folder: Path | str, session: str) -> tuple[str, float, list[float]] | None:
    """(the file, since when a result counts, when a call was refused), or None when nothing is owed."""
    try:
        first, *rest = _debt(folder, session).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    head = json.loads(first)
    return head["file"], head["since"], [float(x) for x in rest]


def refused(folder: Path | str, session: str, at: float) -> None:
    try:
        fd = os.open(_debt(folder, session), os.O_WRONLY | os.O_APPEND)     # never made anew: a call beside this one may have settled it
    except FileNotFoundError:
        return
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(f"{at}\n")


def settle(folder: Path | str, session: str) -> None:
    _debt(folder, session).unlink(missing_ok=True)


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
    settle(folder, session)
