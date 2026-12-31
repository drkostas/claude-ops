"""The rules each conversation was given, cut into parts, and the log of the rule_at_act hook."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import stat
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from . import guide_files

#: room a part keeps back for what the hook writes around the slices
FRAME = 1000


class Slice(NamedTuple):
    id: str
    text: str
    start: int
    size: int


class Delivery(NamedTuple):
    slices: list[Slice]
    part: int
    of: int


#: seconds after a refusal in which a call of the same message can still follow
RECENT = 900
#: seconds in which a second call counts as the same message when the transcript does not say
AT_ONCE = 2
#: how much of the transcript's end is read to find the skills the session has in front of it
FRONT_BYTES = 32 * 2**20
#: a rule with fewer letters is never counted as read, because so few words can stand in a skill by chance
SHORTEST = 40
#: how Claude Code begins the text of an opened skill
_SKILL = "Base directory for this skill"


class _Known:
    def __init__(self):
        self.asked = []
        self.had = {}         # a rule that came whole, and the mark of the text that came
        self.progress = {}    # a rule that came in part, how far, and the mark of its text
        self.last = None
        self.told = False


def note(payload: dict) -> Path | None:
    """The file of the rules this conversation was given, or of one helper's when it has an agent id."""
    session = str(payload.get("session_id") or "")
    base = guide_files.notes(session)
    if base is None:
        return None
    agent = str(payload.get("agent_id") or "")
    if not agent:
        return base.with_name(f"{session}.rules")
    if guide_files.notes(agent) is None:
        return None
    return base.with_name(f"{session}.{agent}.rules")


def _know(data: bytes) -> _Known:
    """What the lines of the file say was asked, had and told; a line that cannot be read counts for nothing."""
    k = _Known()
    for raw in data.split(b"\n"):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("told") is True:
            k.told = True
        asked = rec.get("asked")
        if isinstance(asked, list):
            for i in asked:
                if isinstance(i, str) and i not in k.asked:
                    k.asked.append(i)
        given = rec.get("given")
        if isinstance(given, dict):
            for i, v in given.items():
                if isinstance(v, str):
                    k.had[i] = v
                    k.progress.pop(i, None)
                elif isinstance(v, list) and len(v) == 2 and type(v[0]) is int and isinstance(v[1], str):
                    k.had.pop(i, None)
                    k.progress[i] = (v[0], v[1])
        part, of = rec.get("part"), rec.get("of")
        if type(part) is int and type(of) is int:
            k.last = (part, of)
    return k


def _mark(text: str) -> str:
    """A short mark of a rule's text, so that a rule whose words changed comes again."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _due(k: _Known, ids: list[str], text: Callable[[str], str]) -> list[str]:
    owed = [i for i in k.asked if i not in k.had]
    more = [i for i in dict.fromkeys(ids) if i not in owed and (i not in k.had or k.had[i] != _mark(text(i)))]
    return owed + more


def _read(note: Path | None) -> bytes:
    if note is None:
        return b""
    try:
        return note.read_bytes()
    except FileNotFoundError:
        return b""


def _content(fd: int) -> bytes:
    out, at = [], 0
    while chunk := os.pread(fd, 1 << 16, at):
        out.append(chunk)
        at += len(chunk)
    return b"".join(out)


@contextlib.contextmanager
def _lock(note: Path):
    note.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(note, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _cut(fd: int, size: int) -> None:
    with contextlib.suppress(OSError):
        os.ftruncate(fd, size)


def _append(fd: int, data: bytes, rec: dict) -> None:
    line = json.dumps(rec).encode() + b"\n"
    if data and not data.endswith(b"\n"):
        # a last line without its newline would otherwise run into this one
        line = b"\n" + line
    try:
        wrote = os.write(fd, line)
    except OSError:
        _cut(fd, len(data))
        raise
    if wrote != len(line):
        _cut(fd, len(data))
        raise OSError("the record was only partly written")


def _pack(ids: list[str], progress: dict[str, tuple[int, str]], text: Callable[[str], str], limit: int) -> list[list[Slice]]:
    room = limit - FRAME
    parts: list[list[Slice]] = []
    cur: list[Slice] = []
    used = 0
    for i in ids:
        whole = text(i)
        over = len(i) + 70
        if room <= over:
            # with no room past the heading an empty part is never filled, and the loop would not end
            raise ValueError(f"limit {limit} leaves no room for the rule {i}")
        at, mark = progress.get(i, (0, ""))
        if at and (mark != _mark(whole) or at >= len(whole)):
            at = 0         # its words changed since the first part came, so it starts over
        while True:
            rest = whole[at:]
            need = len(rest) + over
            if used + need <= room:
                cur.append(Slice(i, rest, at, len(whole)))
                used += need
                break
            avail = room - used - over
            if need <= room or avail <= 0:
                parts.append(cur)
                cur, used = [], 0
                continue
            cur.append(Slice(i, rest[:avail], at, len(whole)))
            at += avail
            parts.append(cur)
            cur, used = [], 0
    if cur:
        parts.append(cur)
    return parts


def _plan(k: _Known, ids: list[str], text: Callable[[str], str], limit: int) -> tuple[Delivery, dict] | None:
    text = functools.cache(text)
    due_ids = _due(k, ids, text)
    if not due_ids:
        return None
    parts = _pack(due_ids, k.progress, text, limit)
    first = parts[0]
    part = k.last[0] + 1 if k.last and k.last[0] < k.last[1] else 1
    of = part - 1 + len(parts)
    given: dict[str, str | list] = {}
    for s in first:
        done = s.start + len(s.text)
        mark = _mark(text(s.id))
        given[s.id] = mark if done == s.size else [done, mark]
    rec = {"asked": list(dict.fromkeys(ids)), "given": given, "part": part, "of": of}
    return Delivery(first, part, of), rec


def _tidy(folder: Path) -> None:
    with contextlib.suppress(OSError):
        for old in folder.glob("*.rules"):
            with contextlib.suppress(OSError):
                if old.is_file() and time.time() - old.stat().st_mtime > 60 * 86400:
                    old.unlink(missing_ok=True)


def due(note: Path | None, ids: list[str], text: Callable[[str], str]) -> list[str]:
    """The ids that take would work on, in its order, read without writing anything."""
    return _due(_know(_read(note)), ids, text)


def take(note: Path | None, ids: list[str], text: Callable[[str], str], limit: int, call: str = "") -> Delivery | None:
    """The first part of what is due now, recorded so that the next call goes on where it stopped. `call` is the id of
    the refused tool call, which `unread` compares with the ids of later ones."""
    if note is None:
        # without a file there is nowhere to record the delivery, so it is given and not kept
        planned = _plan(_Known(), ids, text, limit)
        return planned[0] if planned else None
    if not ids and not note.is_file():
        return None
    with _lock(note) as fd:
        data = _content(fd)
        planned = _plan(_know(data), ids, text, limit)
        if planned is None:
            return None
        delivery, rec = planned
        if call:
            rec |= {"call": call, "at": time.time()}
        _append(fd, data, rec)
    _tidy(note.parent)
    return delivery


def _words(text: str) -> str:
    return " ".join(text.split())


def _skill_texts(rec: dict) -> list[str]:
    """The texts of the skills that this line of a transcript puts in front of the session."""
    if rec.get("isSidechain") is not False:
        return []
    if rec.get("type") == "user" and rec.get("isMeta") is True:
        message = rec.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            found = [content]
        else:
            found = [b.get("text") for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        return [t for t in found if isinstance(t, str) and t.startswith(_SKILL)]
    attachment = rec.get("attachment")
    if rec.get("type") != "attachment" or not isinstance(attachment, dict) or attachment.get("type") != "invoked_skills":
        return []
    skills = attachment.get("skills")
    if not isinstance(skills, list):
        return []
    return [s["content"] for s in skills if isinstance(s, dict) and isinstance(s.get("content"), str)]


def _written_by(rec: dict) -> str | None:
    """The id of the message of the session that this line is a part of, when it is one."""
    if rec.get("type") != "assistant" or rec.get("isSidechain") is not False:
        return None
    message = rec.get("message")
    got = message.get("id") if isinstance(message, dict) else None
    return got if isinstance(got, str) and got else None


def _skills_in_front(path: Path) -> list[str]:
    """The skill texts after the last compaction, on the branch of the conversation that goes on. None at all when the
    end of the file that is read does not show all of that, or when a line there cannot be read."""
    from claude_ops import log_cap

    # anything but a plain file is left alone, since opening a pipe would wait for a writer
    if not stat.S_ISREG(os.stat(path).st_mode):
        return []
    data = log_cap.tail(path, FRONT_BYTES)
    # asked after the read, so that a file which grew past the limit meanwhile is not taken for a whole one
    whole = os.stat(path).st_size <= FRONT_BYTES
    # without either word there is no skill, and no line needs to be parsed
    if _SKILL.encode() not in data and b"invoked_skills" not in data:
        return []
    lines: dict[str, tuple[object, str | None, bool, list[str]]] = {}
    last = None
    for raw in reversed(data.split(b"\n")):
        if not raw.strip():
            continue
        rec = json.loads(raw)
        if not isinstance(rec, dict):
            return []
        if rec.get("subtype") == "compact_boundary" and rec.get("isSidechain") is not True:
            break
        uuid = rec.get("uuid")
        if isinstance(uuid, str):
            # an opened skill is a user line, a skill put back after a compaction is an attachment
            lines.setdefault(uuid, (rec.get("parentUuid"), _written_by(rec), rec.get("type") == "user", _skill_texts(rec)))
            last = last or uuid
    else:
        if not whole:
            return []
    texts: list[str] = []
    after: set[str] = set()                     # the messages the session wrote later than the line at hand
    waiting: list[tuple[str, set[str]]] = []    # opened skills whose message before them is not reached yet
    while isinstance(last, str) and last in lines:
        # taken out as it is read, so that parents which form a circle end the walk
        last, message, opened, found = lines.pop(last)
        if opened:
            waiting += [(t, set(after)) for t in found]
        else:
            texts += found
        if message:
            # An opened skill counts when the session began a new message after it. A call of the same message as the
            # one that opened it was written before the skill's text was read.
            texts += [t for t, later in waiting if later - {message}]
            waiting = []
            after.add(message)
    return texts + [t for t, later in waiting if later]


def in_front(ids: list[str], text: Callable[[str], str], payload: dict) -> list[str]:
    """The ids among these whose whole text stands in a skill the session has in front of it now. Runs of white space
    count as one blank. Any doubt leaves a rule out, so that it is brought."""
    if payload.get("agent_id"):
        return []         # a helper has another transcript
    rules = {i: _words(text(i)) for i in ids}
    rules = {i: words for i, words in rules.items() if len(words) >= SHORTEST}
    if not rules:
        return []
    try:
        skills = [_words(s) for s in _skills_in_front(Path(str(payload.get("transcript_path") or "")))]
    except (OSError, ValueError, RecursionError):
        return []
    # with a blank on both sides, so that "lock" is not found in "unlock", nor "10" in "100"
    return [i for i, words in rules.items() if any(f" {words} " in f" {s} " for s in skills)]


def _unstarted(k: _Known, ids: list[str], text: Callable[[str], str]) -> list[str]:
    """What is due and was not begun: a rule given in part, or owed after a refusal, goes on as it is."""
    return [i for i in _due(k, ids, text) if i not in k.progress and (i in k.had or i not in k.asked)]


def due_in_front(note: Path, ids: list[str], text: Callable[[str], str], payload: dict) -> list[str]:
    """The ids that `seen` would record, read without writing anything."""
    if not ids:
        return []
    return in_front(_unstarted(_know(_read(note)), ids, text), text, payload)


def _begun(note: Path) -> bytes:
    """The record as it is now. An empty one gets a line first, so that emptying it later can be told from nothing."""
    with _lock(note) as fd:
        data = _content(fd)
        if not data:
            _append(fd, data, {"reading": time.time_ns()})
        return _content(fd)


def seen(note: Path | None, ids: list[str], text: Callable[[str], str], payload: dict) -> list[str]:
    """Record as given each due rule whose words an opened skill has in front of the session, and return their ids."""
    if note is None or not ids:
        return []
    text = functools.cache(text)
    if not _unstarted(_know(_read(note)), ids, text):
        return []
    before = _begun(note)
    found = due_in_front(note, ids, text, payload)
    if not found:
        return []
    with _lock(note) as fd:
        data = _content(fd)
        if not data.startswith(before):
            return []       # emptied while the transcript was read, by a compaction, so what was found may be gone
        # another call may have taken one of them while the transcript was read
        found = [i for i in _unstarted(_know(data), ids, text) if i in found]
        if found:
            _append(fd, data, {"given": {i: _mark(text(i)) for i in found}})
    return found


def unread(note: Path | None, ids: list[str], payload: dict) -> list[str]:
    """The ids among these that were given to another call of the same message, so nobody has read them yet. One
    message can hold several calls, and the refusal of the first is only seen after the last."""
    call = str(payload.get("tool_use_id") or "")
    if not call or not ids:
        return []
    fresh: dict[str, tuple[str, float]] = {}
    for raw in _read(note).split(b"\n"):
        try:
            rec = json.loads(raw)
            if time.time() - rec["at"] < RECENT and isinstance(rec["call"], str):
                fresh |= {i: (rec["call"], rec["at"]) for i in rec["given"] if i in ids}
        except (ValueError, KeyError, TypeError):
            continue
    if not fresh:
        return []
    message = _messages(payload, {call, *(c for c, _ in fresh.values())})
    return [i for i, (first, at) in fresh.items()
            if (message[first] == message[call] if first in message and call in message else time.time() - at < AT_ONCE)]


def _messages(payload: dict, calls: set[str]) -> dict[str, str]:
    """The message each of these calls came in, as far as the end of the transcript holds them."""
    from claude_ops import log_cap

    out: dict[str, str] = {}
    try:
        data = log_cap.tail(Path(str(payload.get("transcript_path") or "")), 1024 * 1024)
    except OSError:
        return out
    for raw in data.split(b"\n"):
        if not any(c.encode() in raw for c in calls):
            continue
        try:
            message = json.loads(raw)["message"]
            out |= {b["id"]: message["id"] for b in message["content"] if b.get("type") == "tool_use" and b.get("id") in calls}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


def once(note: Path | None) -> bool:
    """True the first time for this conversation, and the mark is recorded then."""
    if note is None:
        return True
    with _lock(note) as fd:
        data = _content(fd)
        if _know(data).told:
            return False
        _append(fd, data, {"told": True})
    return True


def forget(note: Path | None) -> None:
    """Empty the file in place, since another call may be waiting for the lock on this very file."""
    if note is None:
        return
    try:
        fd = os.open(note, os.O_RDWR | os.O_APPEND)
    except FileNotFoundError:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def _short_name(payload: dict) -> str | None:
    from claude_ops import log_cap

    path = payload.get("transcript_path")
    if not path:
        return None
    try:
        data = log_cap.tail(Path(str(path)), 256 * 1024)
    except OSError:
        return None
    for raw in reversed(data.split(b"\n")):
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("customTitle"), str) and rec["customTitle"]:
            return rec["customTitle"]
    return None


def log(payload: dict, **what) -> None:
    """One line in the hook's log; it never raises for a missing folder or a transcript it cannot read."""
    from claude_ops import log_cap

    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    name = _short_name(payload)
    if name:
        rec["name"] = name
    rec.update(what)
    line = (json.dumps(rec, default=str) + "\n").encode()
    folder = guide_files.notes("x").parent
    with contextlib.suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "rule-at-act.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        log_cap.cap(path, max_bytes=2**20, keep_bytes=2**18)