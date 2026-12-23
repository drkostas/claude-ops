"""What the person typed into Claude Code chats, and what was said around it.

A transcript holds much more than the person's messages: tool results, task notifications, hook
feedback, skill text, compaction summaries, messages other sessions sent, and text that programs
typed into the terminal. And a message typed while Claude was still working is often NOT a "user"
record at all: it is a queue-operation ("enqueue"), and later maybe an attachment
("queued_command") or a "user" record with promptSource "queued". A reader that keeps only "user"
records misses a large part of what was asked (about a third of the mid-turn messages in one
measurement), and those asides are the ones most likely to be forgotten.

`person_messages` reads every shape, keeps only what a person typed, and folds the copies of one
queued message into one entry. With `since` it reads each transcript from where the range starts
(a transcript can hold gigabytes, and the range may be its last hour), and `deadline_s` bounds the
whole read and says how far back a cut answer is whole. `around` shows the conversation before
and after any entry, so a message can be read with what it answered and what was done about it.
`said_since_person` is what the assistant wrote after the person last spoke, which a question it
asks often points at. `search` is the whole search over files as one call with plain data in and out,
which `apart.call` can run in another process.

A message is named by its session and the byte its line starts at ("<session id>:@<byte>"), so a
read of a range never has to read what stands before it to say where a message is. An id that
names a line ("<session id>:<line>"), as older versions gave, still opens its message.

    claude-ops messages --since 7d --chat build
    claude-ops messages --around <session id>:@<byte> --before 6 --after 10
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import sessions

ROOT = sessions.ROOT

#: text that Claude Code or a hook writes as a "user" record; none of it was typed by the person
SYSTEM_PREFIXES = (
    "<task-notification", "<system-reminder", "<local-command-", "<user-prompt-submit-hook",
    "<command-message>", "Caveat:", "[Request interrupted", "This session is being continued",
    "Another Claude session sent a message", "Your claude.ai usage limit", "Stop hook feedback:",
    "PreToolUse:", "PostToolUse:", "Base directory for this skill", "[Image", "(Re-invocation",
    "[Cross-session",
)
#: a message that opens with a bracketed tag ("[watcher] the build is green") was typed by a
#: program into the terminal. Callers can pass their own pattern.
PROGRAM_TAG = re.compile(r"^\[(?!Image\b|Request\b|Pasted\b)[A-Za-z][\w .:/-]{0,40}\]")
#: a paste is wrapped in <pasted_content id="..."> ... </pasted_content id="...">; a paste whose
#: closing tag is missing runs to the end of the text
_PASTE = re.compile(r"<pasted_content[^>]*>(.*?)(?:</pasted_content[^>]*>|\Z)", re.S)
_COMMAND = re.compile(r"<command-name>\s*(/[^<\s]*)\s*</command-name>")
_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
#: copies of one queued message arrive within this many seconds of each other
QUEUE_WINDOW = 6 * 3600
#: a plain record holding a slash command's bare text, written this many seconds or less before the
#: command's own record, is that command stored twice (some Claude Code versions do), not a message
SHADOW_WINDOW = 5.0
#: a record that hands a tool's output back to Claude. It is a "user" record that nobody typed, and most
#: of the bytes of a transcript's "user" records are in these. The quotes are bare, so the words of a
#: message (where a quote is written \") never match
_TOOL_RESULT = re.compile(rb'"message":\{(?:"role":"user",)?"content":\[\{(?:"tool_use_id":"[^"\\]*",)?"type":"tool_result"')
#: the search for where a range starts in a transcript ends when the part left is this many bytes
SEEK_GAP = 1 << 20
#: what stands before the byte in an id, so "<session>:@<byte>" is never read as "<session>:<line>"
BYTE_MARK = "@"


@dataclass(frozen=True)
class Byte:
    """A place in a transcript, as the byte its line starts at. A plain int is a line number, counted
    from 1, and the two are kept apart by type so one is never compared with the other."""
    at: int


def message_id(entry: dict) -> str:
    """The id of one entry: its session and the byte its line starts at. A transcript only grows at its
    end, so the byte stays the same, and it is known without reading what stands before it."""
    return f"{entry['session']}:{BYTE_MARK}{entry['offset']}"


def _wanted(raw: bytes) -> bool:
    """Whether a line can hold something the person typed, or a text that timeline folds. Read from its
    bytes, so a line that cannot is never parsed. One that can may still turn out to hold neither."""
    if b"queue" in raw and (b"queue-operation" in raw or b"queued_command" in raw):
        return True
    if b'"user"' not in raw or not (b'"type":"user"' in raw or b'"type": "user"' in raw):
        return False
    return _TOOL_RESULT.search(raw) is None


def _at(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(x.get("text", "") for x in (content or [])
                     if isinstance(x, dict) and x.get("type") == "text")


def classify(text: str, program_tag: re.Pattern = PROGRAM_TAG) -> tuple[str, str]:
    """(kind, text) for the text of a user-side record. kind is "person", "pasted" (the person
    pasted something, maybe with words of their own), "command" (a slash command, given back as
    "/name args"), "program" (typed by a program) or "system"."""
    s = (text or "").strip()
    if not s:
        return "system", s
    m = _COMMAND.search(s)
    if m:
        a = _ARGS.search(s)
        return "command", (m.group(1) + (" " + a.group(1).strip() if a and a.group(1).strip() else ""))
    if s.startswith(SYSTEM_PREFIXES):
        return "system", s
    pastes = [p.strip() for p in _PASTE.findall(s)]
    outside = _PASTE.sub("", s).strip()
    if pastes and not outside:
        if all(program_tag.match(p) or p.startswith(SYSTEM_PREFIXES) for p in pastes):
            return "program", s
        return "pasted", s
    if program_tag.match(outside):
        return "program", s
    return ("pasted" if pastes else "person"), s


def _norm(text: str) -> str:
    return " ".join(text.split())


def _entry(d: dict, path: Path, line: int | None, program_tag: re.Pattern,
           offset: int | None = None) -> dict | None:
    """One record as an entry of the timeline, or None for bookkeeping. `offset` is the byte its line
    starts at, and `line` its line number, or None when the lines before it were not read."""
    t = d.get("type")
    base = {"session": d.get("sessionId") or path.stem, "file": str(path), "line": line, "offset": offset,
            "uuid": d.get("uuid"), "at": _at(d.get("timestamp"))}
    if t == "user":
        if d.get("isSidechain"):
            return None
        msg = d.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list) and any(isinstance(x, dict) and x.get("type") == "tool_result"
                                             for x in content):
            out = "\n".join(_text(x.get("content")) if isinstance(x.get("content"), list)
                            else str(x.get("content") or "") for x in content
                            if isinstance(x, dict) and x.get("type") == "tool_result")
            return {**base, "role": "result", "how": None, "text": out}
        text = _text(content)
        # a pasted picture is an image block (its size note is a separate isMeta record)
        images = sum(1 for x in content if isinstance(x, dict) and x.get("type") == "image") \
            if isinstance(content, list) else 0
        if images:
            text = (text + f" [{images} image(s)]").strip()
        origin = (d.get("origin") or {}).get("kind")
        if (d.get("isMeta") or d.get("isCompactSummary") or d.get("isVisibleInTranscriptOnly")
                or str(d.get("entrypoint") or "").startswith("sdk")):
            return {**base, "role": "system", "how": None, "text": text}
        if origin and origin != "human":
            role = "chat" if origin == "peer" else "system"
            return {**base, "role": role, "how": None, "text": text}
        # a prompt a schedule, a usage-limit reset or another session sent in
        if d.get("scheduledTaskId") or d.get("turnOrigin") not in (None, "human"):
            role = "chat" if d.get("turnOrigin") == "peer" else "system"
            return {**base, "role": role, "how": None, "text": text}
        kind, text = classify(text, program_tag)
        how = "queued" if d.get("promptSource") == "queued" else "typed"
        if kind in ("pasted", "command"):
            how = kind if how == "typed" else how
        role = "person" if kind in ("person", "pasted", "command") else kind
        return {**base, "role": role, "how": how, "text": text, "command": kind == "command",
                "source": "user"}
    if t == "queue-operation" and d.get("operation") == "enqueue":
        kind, text = classify(_text(d.get("content")), program_tag)
        role = "person" if kind in ("person", "pasted", "command") else kind
        return {**base, "role": role, "how": "queued", "text": text, "command": kind == "command",
                "source": "queue"}
    if t == "attachment":
        a = d.get("attachment") or {}
        if a.get("type") != "queued_command":
            return None
        kind, text = classify(_text(a.get("prompt")), program_tag)
        role = "person" if kind in ("person", "pasted", "command") else kind
        return {**base, "role": role, "how": "queued", "text": text, "command": kind == "command",
                "source": "queue"}
    if t == "assistant":
        parts = []
        for x in (d.get("message") or {}).get("content") or []:
            if not isinstance(x, dict):
                continue
            if x.get("type") == "text" and x.get("text", "").strip():
                parts.append(("assistant", x["text"]))
            elif x.get("type") == "tool_use":
                inp = x.get("input") or {}
                said = (inp.get("description") or inp.get("command") or inp.get("file_path")
                        or inp.get("prompt") or json.dumps(inp)[:200])
                parts.append(("tool", f"{x.get('name')}: {said}"))
        if not parts:
            return None
        # one assistant record usually holds one part; several are joined in order
        role = "assistant" if any(r == "assistant" for r, _ in parts) else "tool"
        return {**base, "role": role, "how": None, "text": "\n".join(
            (f"[{r}] " if r == "tool" and role == "assistant" else "") + s for r, s in parts)}
    return None


def _record_at(raw: bytes) -> float | None:
    """The time of one transcript line, or None for a line with no time (or no record)."""
    if b'"timestamp"' not in raw:
        return None
    try:
        d = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return _at(d.get("timestamp")) if isinstance(d, dict) else None


def _time_from(fh, start: int, end: int | None = None) -> float | None:
    """The time of the first line with one from the byte `start` (the start of a line) and before
    the byte `end`, or None."""
    fh.seek(start)
    while end is None or fh.tell() < end:
        raw = fh.readline()
        if not raw:
            return None
        at = _record_at(raw)
        if at is not None:
            return at
    return None


def _time_after(fh, pos: int, end: int) -> float | None:
    """`_time_from` the first line that starts after the byte `pos` (the line holding `pos` is
    skipped unless `pos` is 0)."""
    fh.seek(pos)
    if pos:
        fh.readline()
    return _time_from(fh, fh.tell(), end)


def offset_of(fh, when: float, *, gap: int | None = None) -> int:
    """The start of a line in the open transcript `fh` at or before the first line whose time is
    `when` or later, found by halving the file. A transcript is written in time order, so every line
    before that one is older and need not be read. 0 for a transcript under `gap` bytes."""
    gap = SEEK_GAP if gap is None else gap
    lo, hi = 0, fh.seek(0, 2)
    while hi - lo > gap:
        mid = (lo + hi) // 2
        at = _time_after(fh, mid, hi)
        if at is None or at >= when:
            hi = mid
        else:
            lo = mid
    if lo == 0:
        return 0
    fh.seek(lo)
    fh.readline()
    return fh.tell()


def _fold_texts(fh, start: int, *, until_at: float | None = None, end: int | None = None,
                queued_only: bool = False, program_tag: re.Pattern = PROGRAM_TAG) -> set[str]:
    """The texts of the lines from the byte `start` that timeline folds (or, `queued_only`, that it
    keeps waiting for a copy), up to the byte `end` or the first such line whose time is `until_at`
    or later."""
    out: set[str] = set()
    path = Path(getattr(fh, "name", ""))
    fh.seek(start)
    while end is None or fh.tell() < end:
        raw = fh.readline()
        if not raw:
            break
        if not _wanted(raw):
            continue
        try:
            d = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        at = _at(d.get("timestamp"))
        if until_at is not None and at is not None and at >= until_at:
            break
        e = _entry(d, path, 0, program_tag)
        if e is None:
            continue
        if e.get("source") == "queue" or (not queued_only and (
                e.get("source") or (e["role"] in ("system", "chat") and e.get("text")))):
            out.add(_norm(e.get("text") or ""))
    return out


def start_of(path: Path | str, since: float, *, program_tag: re.Pattern = PROGRAM_TAG,
             gap: int | None = None) -> int:
    """The byte to read the transcript `path` from so that its entries at or after the time `since`
    are the ones a read from its first line gives. Copies of a queued message are folded into the
    first one within QUEUE_WINDOW, so the read starts QUEUE_WINDOW before `since`. A line before the
    start can only fold a line within QUEUE_WINDOW after the start's own time, and only when it
    waits for a copy, so the start moves back to QUEUE_WINDOW before its own time each time a text
    that waits for a copy there is also folded in that window after the start. 0 reads the whole
    transcript."""
    try:
        fh = Path(path).open("rb")
    except OSError:
        return 0
    with fh:
        start = offset_of(fh, since - QUEUE_WINDOW, gap=gap)
        while start:
            t0 = _time_from(fh, start)
            if t0 is None:
                return start
            after = _fold_texts(fh, start, until_at=t0 + QUEUE_WINDOW, program_tag=program_tag)
            if not after:
                return start
            before = offset_of(fh, t0 - QUEUE_WINDOW, gap=gap)
            if not (after & _fold_texts(fh, before, end=start, queued_only=True, program_tag=program_tag)):
                return start
            start = before
        return 0


#: how many lines of a transcript are read between two looks at the clock when a read has a
#: deadline: a look costs a call to the clock, and these lines take well under a second to read
DEADLINE_CHECK_LINES = 2000


def _fold_shadow(out: list[dict], command: dict) -> None:
    """Fold into `command` the plain record that stored its bare text just before it, if there is one:
    a person's record with the same text, not itself a command, at most SHADOW_WINDOW seconds earlier.
    Its place joins the command's `copies_at` (and its line `copies`, when lines are known), so it is
    listed once, as the command, and still opens its conversation. The look back stops at the first
    entry older than the window."""
    want = _norm(command.get("text") or "")
    if not want or command.get("at") is None:
        return
    for i in range(len(out) - 1, -1, -1):
        e = out[i]
        if e.get("at") is None or command["at"] - e["at"] > SHADOW_WINDOW:
            return
        if (e.get("source") == "user" and e["role"] == "person" and not e.get("command")
                and _norm(e.get("text") or "") == want):
            del out[i]
            command["copies_at"] = sorted([e["offset"], *e.get("copies_at", ()), *command.get("copies_at", ())])
            if e["line"] is not None:
                command["copies"] = sorted([e["line"], *e.get("copies", ()), *command.get("copies", ())])
            return


def timeline(path: Path | str, *, program_tag: re.Pattern = PROGRAM_TAG,
             only_person: bool = False, since: float | None = None,
             stop_at: float | None = None, clock=time.monotonic,
             cut: list[int] | None = None) -> list[dict]:
    """Every entry of one transcript in order, with the copies of each queued message folded into
    the first (its `copies_at` lists the bytes the others start at). Each entry carries `offset`, the
    byte its line starts at, which is what `message_id` names it by.

    With `since`, the read starts at `start_of(path, since)` and nothing before that byte is read,
    so a transcript of gigabytes costs a read of its range. The entries at or after `since` are the
    same as a read from the first line gives, with the same `offset` and so the same id. Earlier
    entries may be missing. Line numbers need the lines before the start, so `line` (and `copies`,
    the lines of the folded copies) are given only by a read from the first line, and are None
    (and absent) in a read with `since` that starts later.

    With `stop_at` (a time on `clock`), the read stops once the clock reaches it, looking every
    DEADLINE_CHECK_LINES lines, and the byte it stopped at is appended to `cut` (a list the caller
    passes). The entries read until then are returned, so a transcript of gigabytes cannot hold a
    read past its deadline."""
    path = Path(path)
    out: list[dict] = []
    pending: dict[str, dict] = {}   # a queued message's text -> its entry, until its copy arrives
    start = start_of(path, since, program_tag=program_tag) if since is not None else 0
    try:
        fh = path.open("rb")
    except OSError:
        return out
    with fh:
        fh.seek(start)
        after = start
        for n, raw in enumerate(fh):
            offset, after = after, after + len(raw)
            line = None if start else n + 1
            if (stop_at is not None and n % DEADLINE_CHECK_LINES == DEADLINE_CHECK_LINES - 1
                    and clock() >= stop_at):
                if cut is not None:
                    cut.append(offset)
                break
            if only_person and not _wanted(raw):
                continue
            try:
                d = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            e = _entry(d, path, line, program_tag, offset)
            if e is None:
                continue
            if e.get("source") or (e["role"] in ("system", "chat") and e.get("text")):
                key = _norm(e.get("text") or "")
                first = pending.get(key)
                if first and e["at"] and first["at"] and e["at"] - first["at"] <= QUEUE_WINDOW:
                    # the same queued message again: as an absorbed attachment, a dequeued user
                    # record, or a second enqueue. The delivered record knows better who wrote it
                    # (a scheduled prompt is queued like a typed one), so its role wins.
                    first.setdefault("copies_at", []).append(offset)
                    if line is not None:
                        first.setdefault("copies", []).append(line)
                    if e.get("source") == "user" or e["role"] in ("system", "chat"):
                        first["role"] = e["role"]
                    pending.pop(key, None)   # delivered: the next one with this text is new
                    continue
                if e.get("source") == "queue":
                    pending[key] = e
            if e.get("command") and e.get("source") == "user":
                _fold_shadow(out, e)
            out.append(e)
    return [e for e in out if e["role"] == "person"] if only_person else out


def parse_when(s: str | None, now: float | None = None) -> float | None:
    """"7d", "36h", "90m", or an ISO date or time (local time when it has no zone)."""
    if not s:
        return None
    now = time.time() if now is None else now
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dhm])", s.strip())
    if m:
        return now - float(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)]
    return datetime.fromisoformat(s.strip().replace("Z", "+00:00")).timestamp()


def select(idx: list[dict], *, chats: Iterable[str] = (), folders: Iterable[str] = (),
           session_ids: Iterable[str] = (), since: float | None = None) -> list[dict]:
    """The transcripts of the sessions index that match: a chat title (glob, any case), a folder
    (the folder or anything under it) or a session id (or its start). No filter keeps every one.
    A transcript last active before `since` cannot hold a newer message, so it is left out."""
    chats, folders, session_ids = list(chats), [f.rstrip("/") for f in folders], list(session_ids)
    out = []
    for e in idx:
        if since is not None and (e.get("active_at") or e.get("mtime") or 0) < since:
            continue
        title = (e.get("title") or "").lower()
        cwd = e.get("cwd") or ""
        wanted = (not chats and not folders and not session_ids)
        wanted |= any(fnmatch.fnmatch(title, c.lower()) for c in chats)
        wanted |= any(cwd == f or cwd.startswith(f + "/") for f in folders)
        wanted |= any(e["id"].startswith(s) for s in session_ids)
        if wanted:
            out.append(e)
    return out


def person_messages(transcripts: Iterable[dict | Path | str], *, since: float | None = None,
                    until: float | None = None, grep: str | None = None, commands: bool = False,
                    program_tag: re.Pattern = PROGRAM_TAG, deadline_s: float | None = None,
                    clock=time.monotonic, unread: list[dict] | None = None) -> list[dict]:
    """What the person typed, oldest first, across the given transcripts (index entries or
    paths). Slash commands are left out unless `commands`. Each entry carries `title` and `cwd`
    when it came from an index entry, and `id` (`message_id`, "<session>:@<byte>") for `around`.
    With `since`, each transcript is read from where the range starts (`timeline`).

    `deadline_s` is the time the whole call may take, counted by `clock` (seconds, monotonic). The
    transcripts are then read newest first, one is started only while time is left, and each one
    not reached is appended to `unread` (a list the caller passes) as {"path", "active_at",
    "unread"}. A transcript whose read the deadline cut is appended too, after the messages read
    from it. Every message newer than the last write of every unread transcript is in the answer,
    so `complete_after(unread)` says how far back a cut answer is whole. The call ends within
    DEADLINE_CHECK_LINES lines of `deadline_s`, however large a transcript is."""
    end = None if deadline_s is None else clock() + deadline_s
    return _person_messages(transcripts, since, until, grep, commands, program_tag, end, deadline_s, clock, unread)


def _person_messages(transcripts, since, until, grep, commands, program_tag, end: float | None,
                     deadline_s: float | None, clock, unread: list[dict] | None) -> list[dict]:
    """`person_messages` with the time on `clock` it must end at, for a caller that has already used some of
    the `deadline_s` it was given."""
    rx = re.compile(grep, re.I) if grep else None
    out = []
    metas = [t if isinstance(t, dict) else {"path": str(t)} for t in transcripts]
    if end is not None:
        metas.sort(key=_active_at, reverse=True)
    for meta in metas:
        if end is not None and clock() >= end:
            if unread is not None:
                unread.append({"path": meta["path"], "active_at": _active_at(meta),
                               "unread": f"not reached, the {deadline_s:g} s allowed for the whole read ran out"})
            continue
        cut: list[int] = []
        read = timeline(meta["path"], program_tag=program_tag, only_person=True, since=since,
                        stop_at=end, clock=clock, cut=cut)
        if cut and unread is not None:
            unread.append({"path": meta["path"], "active_at": _active_at(meta),
                           "unread": f"read to byte {cut[0]}, the {deadline_s:g} s allowed for the whole "
                                     "read ran out"})
        for e in read:
            if e.get("command") and not commands:
                continue
            if since is not None and (e["at"] is None or e["at"] < since):
                continue
            if until is not None and (e["at"] is None or e["at"] >= until):
                continue
            if rx and not rx.search(e["text"]):
                continue
            e.update(id=message_id(e), title=meta.get("title"), cwd=meta.get("cwd"))
            out.append(e)
    return sorted(out, key=lambda e: e["at"] or 0)


def search(transcripts: Iterable[dict | str], *, folders: Iterable[str] = (), since: float | None = None,
           until: float | None = None, grep: str | None = None, commands: bool = False,
           deadline_s: float | None = None, clock=time.monotonic) -> dict:
    """Everything `person_messages` needs a transcript's files for, in one call: which transcripts belong to
    one of `folders`, the messages in them, and the title of each session that gave a message and came
    without one. {"messages": [...], "unread": [...]}, both as `person_messages` gives them.

    The arguments and the answer are plain data, so `apart.call("claude_ops.messages:search", {...})` runs
    the same search in a process of its own. A server should, because the read is long and Python runs
    one thread at a time.

    A transcript's folder and its title may stand anywhere in it, so each costs a read of the whole file.
    They are read only when a folder narrows the search, and only for a session that gave a message. Those
    reads count against `deadline_s` too, newest first. A transcript whose folder was not reached is in
    `unread`, and a message whose title was not reached has the title None."""
    end = None if deadline_s is None else clock() + deadline_s
    metas = [dict(t) if isinstance(t, dict) else {"path": str(t)} for t in transcripts]
    folders, unread = list(folders), []
    if folders:
        inside = []
        for meta in sorted(metas, key=_active_at, reverse=True):
            if end is not None and clock() >= end:
                unread.append({"path": meta["path"], "active_at": _active_at(meta),
                               "unread": f"its folder was not read, the {deadline_s:g} s allowed for the whole "
                                         "read ran out"})
                continue
            own = sessions.read_meta(Path(meta["path"]))
            inside.append({**meta, "id": own["id"], "cwd": own.get("cwd"),
                           "title": meta.get("title") or own.get("title")})
        metas = select(inside, folders=folders)
    found = _person_messages(metas, since, until, grep, commands, PROGRAM_TAG, end, deadline_s, clock, unread)
    titles: dict[str, str | None] = {m["path"]: None for m in metas if "cwd" in m}   # read above
    for e in sorted(found, key=lambda e: e["at"] or 0, reverse=True):
        if e.get("title"):
            continue
        if e["file"] not in titles:
            if end is not None and clock() >= end:
                break
            titles[e["file"]] = sessions.read_meta(Path(e["file"])).get("title")
        e["title"] = titles[e["file"]]
    return {"messages": found, "unread": unread}


def _active_at(meta: dict) -> float:
    """When a transcript was last written: its index entry's `active_at`, or the file's own time."""
    at = meta.get("active_at") or meta.get("mtime")
    if at is not None:
        return float(at)
    try:
        return Path(meta["path"]).stat().st_mtime
    except OSError:
        return 0.0


def complete_after(unread: list[dict]) -> float | None:
    """The time after which an answer of `person_messages` is whole, from the transcripts it did
    not reach (no message of theirs is newer than their last write), or None when it reached all."""
    return max((float(u["active_at"]) for u in unread), default=None)


def locate(message_id: str, root: Path = ROOT) -> tuple[Path, int | Byte]:
    """The transcript and the place of "<session id or its start>:@<byte>" (a `Byte`), or of
    "<session id or its start>:<line>" as older versions named a message (an int, its line)."""
    sid, _, place = message_id.rpartition(":")
    hits = sorted(root.glob(f"*/{sid}*.jsonl"))
    if len(hits) != 1:
        raise LookupError(f"{len(hits)} transcripts match {sid!r}")
    return hits[0], (Byte(int(place[len(BYTE_MARK):])) if place.startswith(BYTE_MARK) else int(place))


def around(path: Path | str, line: int | Byte, *, before: int = 5, after: int = 5, tools: bool = False,
           results: bool = False, system: bool = False,
           program_tag: re.Pattern = PROGRAM_TAG) -> list[dict]:
    """The entries before and after the one at `line` (counted in entries shown, not lines), the
    entry itself marked `here`. `line` is what `locate` gave: a `Byte`, the byte the entry's line
    starts at, or an int, its line number. Tool calls, tool results and system text are left out
    unless asked for; a folded queued copy finds the entry it was folded into."""
    shown = {"person", "program", "chat", "assistant"}
    shown |= {"tool"} if tools else set()
    shown |= {"result"} if results else set()
    shown |= {"system"} if system else set()
    rows = [e for e in timeline(path, program_tag=program_tag) if e["role"] in shown]
    key, folded, place = ("offset", "copies_at", line.at) if isinstance(line, Byte) else ("line", "copies", line)
    at = next((i for i, e in enumerate(rows) if e[key] == place or place in e.get(folded, ())), None)
    if at is None:
        at = next((i for i, e in enumerate(rows) if e[key] > place), len(rows))
        rows.insert(at, {"line": None, "offset": None, key: place, "role": "here",
                         "text": "(the line asked for is not shown)", "at": None})
    out = rows[max(0, at - before): at + after + 1]
    for e in out:
        e["here"] = e is rows[at]
    return out


def last_said(path: Path | str, *, before: float | None = None, chunk: int = 1 << 20,
              limit: int = 16 << 20) -> dict | None:
    """The last text the assistant wrote in a transcript, before the time `before` when given:
    {"text", "at", "line"} or None. A message a person sends a chat often answers it ("work on it",
    "yes, that one"), and this is what it answers. Read from the end, `chunk` bytes at a time up to
    `limit`, so a transcript of hundreds of megabytes costs a read of its tail."""
    path = Path(path)
    try:
        size = path.stat().st_size
        fh = path.open("rb")
    except OSError:
        return None
    with fh:
        want = chunk
        while True:
            start = max(0, size - want)
            fh.seek(start)
            data = fh.read(size - start)
            rows = data.split(b"\n")
            if start:
                rows = rows[1:]   # the first is cut
            for back, raw in enumerate(reversed(rows)):
                if b'"assistant"' not in raw:
                    continue
                try:
                    d = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(d, dict) or d.get("type") != "assistant":
                    continue
                at = _at(d.get("timestamp"))
                if before is not None and at is not None and at >= before:
                    continue
                text = _text((d.get("message") or {}).get("content")).strip()
                if text:
                    return {"text": text, "at": at, "line": None if start else len(rows) - back}
            if start == 0 or want >= limit:
                return None
            want *= 4


#: the tool that shows the person a question box; its result, unless it is an error, is their answer
QUESTION_TOOL = "AskUserQuestion"


def said_since_person(records: Iterable[dict], *, program_tag: re.Pattern = PROGRAM_TAG) -> list[str]:
    """What the assistant wrote since the person last spoke, oldest first: the text of each assistant
    record after the newest message the person typed, or their answer to a question box, in a
    transcript's parsed `records` (oldest first). A question an assistant asks often points at what
    it wrote just before it ("send the draft above?"), and this is that text, for a program that
    shows the question somewhere the conversation is not. Tool calls and side chains are left out. A
    message still in the queue does not count (the assistant has not read it), and neither does a
    box the person declined or a program closed (an error result). With no message from the person,
    every text is."""
    texts: list[str] = []
    boxes: set = set()
    for line, d in enumerate(records, 1):
        if not isinstance(d, dict) or d.get("isSidechain") or d.get("type") == "queue-operation":
            continue
        content = (d.get("message") or {}).get("content")
        if d.get("type") == "assistant":
            for x in content or []:
                if not isinstance(x, dict):
                    continue
                if x.get("type") == "text" and str(x.get("text") or "").strip():
                    texts.append(str(x["text"]).strip())
                elif x.get("type") == "tool_use" and x.get("name") == QUESTION_TOOL:
                    boxes.add(x.get("id"))
            continue
        if d.get("type") == "user" and isinstance(content, list) and any(
                isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
            if any(isinstance(x, dict) and x.get("type") == "tool_result" and x.get("tool_use_id") in boxes
                   and not x.get("is_error") for x in content):
                texts = []
            continue
        e = _entry(d, Path("-"), line, program_tag)
        if e is not None and e["role"] == "person":
            texts = []
    return texts


# ------------------------------------------------------------------------------------ the CLI

def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "????-??-?? ??:??"


def _show(text: str, width: int | None, indent: str = "    ") -> str:
    t = text if width is None or len(text) <= width else text[:width] + " ..."
    return "\n".join(indent + ln for ln in t.splitlines() or [""])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops messages",
                                description="What the person typed into chats, and the conversation around it.")
    p.add_argument("--chat", action="append", default=[], help="a chat title, globs allowed (repeat)")
    p.add_argument("--folder", action="append", default=[], help="a project folder (repeat)")
    p.add_argument("--session", action="append", default=[], help="a session id or its start (repeat)")
    p.add_argument("--since", help='"7d", "36h", "90m" or an ISO time (default: 7d)')
    p.add_argument("--until", help="the same forms, the end of the range")
    p.add_argument("--grep", help="keep messages matching this regular expression")
    p.add_argument("--commands", action="store_true", help="include slash commands")
    p.add_argument("--width", type=int, default=600, help="cut each message after this many characters")
    p.add_argument("--full", action="store_true", help="never cut a message")
    p.add_argument("-n", "--limit", type=int, default=0, help="only the newest N")
    p.add_argument("--json", action="store_true")
    p.add_argument("--around", metavar="ID", help="show the conversation around one message, by its id "
                                                  "(SESSION:@BYTE, or SESSION:LINE as older versions gave)")
    p.add_argument("--before", type=int, default=5)
    p.add_argument("--after", type=int, default=5)
    p.add_argument("--tools", action="store_true", help="with --around: include tool calls")
    p.add_argument("--results", action="store_true", help="with --around: include tool results")
    p.add_argument("--deadline", type=float, metavar="SECONDS",
                   help="stop starting transcripts after this many seconds, newest first, and say how far back it is whole")
    a = p.parse_args(argv)
    width = None if a.full else a.width

    if a.around:
        path, line = locate(a.around)
        rows = around(path, line, before=a.before, after=a.after, tools=a.tools, results=a.results)
        if a.json:
            print(json.dumps(rows, indent=1))
            return 0
        for e in rows:
            mark = ">>" if e.get("here") else "  "
            where = f"line {e['line']}" if e.get("line") is not None else f"byte {e.get('offset')}"
            print(f"{mark} {_when(e.get('at'))}  {e['role']:<9} {where}")
            print(_show(e.get("text") or "", width))
        return 0

    since = parse_when(a.since or "7d")
    until = parse_when(a.until)
    idx = select(sessions.build_index(), chats=a.chat, folders=a.folder, session_ids=a.session,
                 since=since)
    unread: list[dict] = []
    rows = person_messages(idx, since=since, until=until, grep=a.grep, commands=a.commands,
                           deadline_s=a.deadline, unread=unread)
    if unread:
        print(f"partial: {len(unread)} transcript(s) not reached in {a.deadline:g} s, "
              f"whole after {_when(complete_after(unread))}", file=sys.stderr)
    if a.limit:
        rows = rows[-a.limit:]
    if a.json:
        print(json.dumps(rows, indent=1))
        return 0
    for e in rows:
        print(f"{_when(e['at'])}  {(e.get('title') or '(untitled)')[:28]:<28}  {e['how']:<7} {e['id']}")
        print(_show(e["text"], width))
    print(f"{len(rows)} message(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
