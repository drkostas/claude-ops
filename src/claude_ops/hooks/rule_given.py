"""The rules each conversation was given, cut into parts, and the log of the rule_at_act hook."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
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
#: after this many losses of one rule it no longer refuses a call. The form of the conversation file may have changed,
#: and then every delivery looks lost, so every call would be refused for ever
LOSSES = 5
#: the sentence every refusal with rules begins with. An answer without it holds the words of another hook
OPENING = "these rules belong to what you are about to do"
#: the same as LOSSES when the answer held another hook's words. Such a call did not run, so refusing the next one costs
#: next to nothing. An end is still needed in case every refusal is one day replaced by a fixed sentence
HIDDEN = 20
#: how often a rule comes again when nothing says whether it was shown. A file that is only late has its answer by
#: then, and a file that never answers must not hold the session for ever
UNSEEN = 2
#: how often the conversation is looked at again when the record grew meanwhile. Calls at the same time write a few
#: lines at most, and one more look than that must not be needed to end
AGAIN = 3
#: seconds by which the line of a prompt's rules may be older than the record of them, since two clocks' marks differ
EARLIER = 5


class _Known:
    def __init__(self):
        self.asked = []
        self.had = {}         # a rule that came whole, and the mark of the text that came
        self.progress = {}    # a rule that came in part, how far, and the mark of its text
        self.last = None
        self.told = False
        self.by = {}          # the deliveries that carried a rule since its first letter
        self.prior = {}       # how far a rule had come before one delivery
        self.lost = {}        # how often the answer showed a rule only in part or wrong
        self.hidden = {}      # how often the answer held none of the hook's words
        self.unknown = {}     # how often a rule came again because nothing said whether it was shown
        self.context = {}     # a worn out rule that went out once as added context, with that call and time

    def worn(self, rule_id: str) -> int:
        """The limit of losses this rule has reached, or 0."""
        if self.lost.get(rule_id, 0) >= LOSSES:
            return LOSSES
        return HIDDEN if self.hidden.get(rule_id, 0) >= HIDDEN else 0


def _key(rec: dict) -> str | None:
    """The name of a delivery whose words are looked for later: the id of its call, or the time of a prompt."""
    call = rec.get("call")
    if isinstance(call, str) and call:
        return call
    return f"prompt {rec.get('at')}" if rec.get("prompt") is True else None


def _named(part: object) -> tuple[str, list[str]]:
    """The delivery and the rules that a lost, unknown or unseen line names."""
    if not isinstance(part, dict):
        return "", []
    call, rules = part.get("call"), part.get("rules")
    if not isinstance(call, str) or not isinstance(rules, list):
        return "", []
    return call, [i for i in rules if isinstance(i, str)]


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
            key = _key(rec)
            for i, v in given.items():
                mark = v if isinstance(v, str) else v[1] if isinstance(v, list) and len(v) == 2 else None
                before = k.progress.get(i)
                k.prior[key, i] = before
                # a next part keeps the deliveries of the parts before it, and anything else starts a new row
                carried = k.by.get(i, set()) if before and before[1] == mark else set()
                k.by[i] = carried | ({key} if key else set())
                k.context.pop(i, None)
                if isinstance(v, str):
                    k.had[i] = v
                    k.progress.pop(i, None)
                elif isinstance(v, list) and len(v) == 2 and type(v[0]) is int and isinstance(v[1], str):
                    k.had.pop(i, None)
                    k.progress[i] = (v[0], v[1])
        sent = rec.get("context")
        if isinstance(sent, dict) and isinstance(sent.get("rules"), list):
            call, at = sent.get("call"), sent.get("at")
            by = (call if isinstance(call, str) else "", at if isinstance(at, (int, float)) else 0)
            k.context.update({i: by for i in sent["rules"] if isinstance(i, str)})
        call, rules = _named(rec.get("lost"))
        for i in rules:
            count = k.hidden if rec.get("hidden") is True else k.lost
            count[i] = count.get(i, 0) + 1
            # a rule that was given again from its first letter meanwhile stays given
            if call in k.by.get(i, ()):
                k.had.pop(i, None)
                k.progress.pop(i, None)
                k.by.pop(i)
                k.last = None
        call, rules = _named(rec.get("unknown"))
        for i in rules:
            k.unknown[i] = k.unknown.get(i, 0) + 1
            if call in k.by.get(i, ()):
                # only the letters of that delivery come again
                k.had.pop(i, None)
                k.progress.pop(i, None)
                if k.prior.get((call, i)):
                    k.progress[i] = k.prior[call, i]
                k.by[i].discard(call)
                k.last = None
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
    due_ids = [i for i in _due(k, ids, text) if not k.worn(i)]
    if not due_ids:
        return None
    parts = _pack(due_ids, k.progress, text, limit)
    first = parts[0]
    part = k.last[0] + 1 if k.last and k.last[0] < k.last[1] else 1
    of = part - 1 + len(parts)
    given: dict[str, str | list] = {}
    pieces: dict[str, list] = {}
    for s in first:
        done = s.start + len(s.text)
        mark = _mark(text(s.id))
        given[s.id] = mark if done == s.size else [done, mark]
        words = _words(s.text)
        pieces[s.id] = [s.start, done, s.size, len(words), _mark(words)]
    rec = {"asked": list(dict.fromkeys(ids)), "given": given, "pieces": pieces, "part": part, "of": of}
    return Delivery(first, part, of), rec


def _tidy(folder: Path) -> None:
    with contextlib.suppress(OSError):
        for old in folder.glob("*.rules"):
            with contextlib.suppress(OSError):
                if old.is_file() and time.time() - old.stat().st_mtime > 60 * 86400:
                    old.unlink(missing_ok=True)


def due(note: Path | None, ids: list[str], text: Callable[[str], str], payload: dict | None = None) -> list[str]:
    """The ids that take would work on, in its order, read without writing anything. With the payload of a tool call,
    what `check_shown` would record counts too."""
    data = _read(note)
    if payload is not None:
        data += b"".join(b"\n" + json.dumps(rec).encode() for rec in _settle(data, payload, ids))
    return _due(_know(data), ids, text)


def take(note: Path | None, ids: list[str], text: Callable[[str], str], limit: int, call: str = "",
         prompt: bool = False) -> Delivery | None:
    """The first part of what is due now, recorded so that the next call goes on where it stopped. `call` is the id of
    the refused tool call, and `prompt` says that the rules go with a prompt. With either, `check_shown` looks later
    whether the session got the words."""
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
        elif prompt:
            rec |= {"prompt": True, "at": time.time()}
        _append(fd, data, rec)
    _tidy(note.parent)
    return delivery


def give_up(note: Path | None, ids: list[str], text: Callable[[str], str], payload: dict) -> tuple[list[Slice], dict[str, int]]:
    """The due rules that were lost too often, whole, to go with one call as added context, and for those that go out
    for the first time the limit they reached. Another hook can refuse that call and throw the words away, so a rule
    counts as given only after it went out with two messages. It is never looked for again."""
    if note is None:
        return [], {}
    k = _know(_read(note))
    if not k.lost and not k.hidden:
        return [], {}
    with _lock(note) as fd:
        data = _content(fd)
        k = _know(data)
        # a second send within the message of the first is thrown away or read together with it, so it does not count.
        # Asked under the lock, since another call of the message can send while this one waits for it
        held = _held(payload, {call: at for call, at in k.context.values() if call})
        out = [Slice(i, text(i), 0, len(text(i))) for i in _due(k, ids, text) if k.worn(i)]
        first = [s.id for s in out if s.id not in k.context]
        given = {s.id: _mark(s.text) for s in out if s.id in k.context and k.context[s.id][0] not in held}
        if first or given:
            sent = {"rules": first, "call": str(payload.get("tool_use_id") or ""), "at": time.time()}
            _append(fd, data, {"context": sent, "given": given})
    return out, {i: k.worn(i) for i in first}


def _piece(rule_id: str, piece: tuple) -> tuple:
    """What makes two deliveries carry the same piece of a rule: where it begins and ends, and its words."""
    start, end, _, _, mark = piece
    return rule_id, start, end, mark


def _pending(data: bytes) -> dict[str, dict]:
    """The deliveries whose words were not yet found or given up, oldest first. Each holds for each of its rules where
    the piece begins and ends, the size of the rule, and how many letters of words it has and their mark. A delivery
    that does not say this is not looked at, so its rules stay given."""
    out: dict[str, dict] = {}

    def drop(gone: set[tuple]) -> None:
        for key in list(out):
            rules = out[key]["rules"]
            for i, piece in list(rules.items()):
                if _piece(i, piece) in gone:
                    del rules[i]
            if not rules:
                del out[key]

    for raw in data.split(b"\n"):
        try:
            rec = json.loads(raw)
            if isinstance(rec.get("given"), dict):
                key, at = _key(rec), rec.get("at")
                rules = {i: tuple(v) for i, v in rec.get("pieces", {}).items()
                         if [type(x) for x in v] == [int, int, int, int, str]}
                if key and rules:
                    out[key] = {"at": at if isinstance(at, (int, float)) else 0, "prompt": rec.get("prompt") is True,
                                "rules": rules}
                continue
            if "shown" in rec:
                drop({_piece(i, v) for i, v in out.pop(rec["shown"], {"rules": {}})["rules"].items()})
            for word in ("lost", "unseen"):
                if word in rec:
                    call, ids = _named(rec[word])
                    found = out[call]["rules"] if call in out else {}
                    # the same piece in another delivery needs no look any more
                    drop({_piece(i, v) for i, v in found.items() if i in ids or i in rec.get("confirmed", ())})
                    if word == "lost":
                        out.pop(call, None)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


def _conversation(payload: dict) -> Path | None:
    """The conversation file of the session, or the helper's own file for a helper."""
    path = str(payload.get("transcript_path") or "")
    if not path:
        return None
    agent = str(payload.get("agent_id") or "")
    if not agent:
        return Path(path)
    return Path(path).parent / str(payload.get("session_id")) / "subagents" / f"agent-{agent}.jsonl"


def _when(rec: dict) -> float:
    try:
        return datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, TypeError, AttributeError):
        return 0


def _joined(content: object) -> str | None:
    """The words of a content that is a string, a list of strings or a list of text blocks."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    found = [b if isinstance(b, str) else b.get("text") for b in content if isinstance(b, (str, dict))]
    return "\n".join(t for t in found if isinstance(t, str))


def _answers(path: Path, pending: dict[str, dict]) -> tuple[dict[str, str], float] | None:
    """The words the session got for each delivery, as far as the end of the conversation file holds them, and for a
    prompt also the time of the session's last own line. None when the file cannot be read."""
    from claude_ops import log_cap

    try:
        # anything but a plain file is left alone, since opening a pipe would wait for a writer
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        data = log_cap.tail(path, FRONT_BYTES)
    except (OSError, ValueError):
        return None
    calls = {key for key, d in pending.items() if not d["prompt"]}
    prompts = {key: d for key, d in pending.items() if d["prompt"]}
    wanted = [c.encode("utf-8", "surrogatepass") for c in calls]
    if prompts:
        wanted.append(b"hook_additional_context")
    texts: dict[str, str] = {}
    lines = data.split(b"\n")
    for raw in lines:
        if not any(w in raw for w in wanted):
            continue
        try:
            rec = json.loads(raw)
            if rec["type"] == "user":
                for block in rec["message"]["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                        words = _joined(block.get("content"))
                        if words is not None:
                            texts[block["tool_use_id"]] = words
            elif rec["type"] == "attachment" and rec["attachment"]["type"] == "hook_additional_context":
                words = _joined(rec["attachment"]["content"])
                for key, d in prompts.items():
                    if words is not None and _when(rec) >= d["at"] - EARLIER:
                        texts[key] = f"{texts.get(key, '')}\n{words}"
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    said = 0.0
    if prompts:
        for raw in reversed(lines):
            if b'"assistant"' not in raw:
                continue
            try:
                rec = json.loads(raw)
                if rec["type"] == "assistant" and _when(rec):
                    said = _when(rec)        # a line without a time says nothing about before or after
                    break
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
    return texts, said


def _shows(rule_id: str, piece: tuple, answer: str) -> bool:
    """Whether these words hold this piece of a rule: its exact heading on a line of its own, as the hook writes it, and
    then all of its words. A heading alone says nothing, because the text after it can be cut off or another one."""
    start, end, size, letters, mark = piece
    part = "" if start == 0 and end == size else f", letters {start + 1} to {end} of {size}"
    heading = f"^{re.escape(f'=== rule {rule_id}{part} ===')}$"
    return any(_mark(_words(answer[m.end():])[:letters]) == mark for m in re.finditer(heading, answer, re.MULTILINE))


def _settle(data: bytes, payload: dict, ids: list[str]) -> list[dict]:
    """The lines that say what the conversation file shows about the open deliveries. Nothing is written here."""
    pending = _pending(data)
    path = _conversation(payload)
    if not pending or path is None:
        return []         # with no file named by the call there is nothing to look in
    read = _answers(path, pending)
    texts, said = read or ({}, 0.0)
    k = _know(data)
    needed = set(ids) | {i for i in k.asked if i not in k.had}
    newest = {_piece(i, v): key for key, d in pending.items() for i, v in d["rules"].items()}
    shown = {key: [i for i, v in d["rules"].items() if _shows(i, v, texts[key])]
             for key, d in pending.items() if key in texts}
    confirmed = {_piece(i, d["rules"][i]) for key, d in pending.items() for i in shown.get(key, ())}
    held = _held(payload, {key: d["at"] for key, d in pending.items() if not d["prompt"] and key not in texts})
    out: list[dict] = []
    again: dict[str, str] = {}
    given_up: dict[str, list[str]] = {}
    for key, d in pending.items():
        slices = [_piece(i, v) for i, v in d["rules"].items()]
        open_ = [piece[0] for piece in slices if piece not in confirmed and newest[piece] == key]
        if d["prompt"]:
            answered = key in texts and len(shown[key]) == len(slices) or said > d["at"]
        else:
            answered = key in texts
        if answered:
            if len(shown.get(key, ())) == len(slices):
                out.append({"shown": key})
            else:
                some = {"confirmed": shown[key]} if shown.get(key) else {}
                if OPENING not in texts.get(key, "").lower():
                    some["hidden"] = True
                out.append({"lost": {"call": key, "rules": open_}} | some)
            continue
        if key in held:
            continue
        for i in open_:
            if i not in needed or key not in k.by.get(i, ()):
                continue          # not needed, or already taken back and waiting to be sent
            if k.unknown.get(i, 0) >= UNSEEN:
                given_up.setdefault(key, []).append(i)
            else:
                again.setdefault(i, key)      # from the oldest delivery, whose letters come first
    for key in dict.fromkeys(again.values()):
        out.append({"unknown": {"call": key, "rules": [i for i in again if again[i] == key]}})
    out += [{"unseen": {"call": key, "rules": rules}} for key, rules in given_up.items()]
    return out


def check_shown(note: Path | None, payload: dict, ids: list[str] = ()) -> list[str]:
    """Look in the conversation whether the session got the words of the deliveries, and record what it shows. A
    refusal stays unseen when another hook refuses the same call later. `ids` are the rules this call needs, which
    come again when nothing says whether they were shown. Returns the ids recorded as lost."""
    before = _read(note)
    lost: list[str] = []
    unseen: list[str] = []
    for look in range(AGAIN + 1):
        found = _settle(before, payload, ids)
        if not found:
            return []
        with _lock(note) as fd:
            data = _content(fd)
            if data == before or look == AGAIN:
                for rec in found:
                    word = next(w for w in ("shown", "lost", "unknown", "unseen") if w in rec)
                    key = rec[word] if word == "shown" else rec[word]["call"]
                    # another call may have settled it, or a compaction may have emptied the record
                    if key not in _pending(data):
                        continue
                    _append(fd, data, rec)
                    data = _content(fd)
                    if word == "lost":
                        lost += rec[word]["rules"]
                    elif word == "unseen":
                        unseen += rec[word]["rules"]
                break
        before = data      # another call wrote meanwhile, and what it wrote changes what is to be found
    if unseen:
        log(payload, fault="it cannot be seen whether the rules were shown", rules=list(dict.fromkeys(unseen)))
    return list(dict.fromkeys(lost))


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
            if "lost" in rec:
                first, gone = _named(rec["lost"])
                fresh = {i: got for i, got in fresh.items() if i not in gone or got[0] != first}
                continue
            if time.time() - rec["at"] < RECENT and isinstance(rec["call"], str):
                fresh |= {i: (rec["call"], rec["at"]) for i in rec["given"] if i in ids}
        except (ValueError, KeyError, TypeError):
            continue
    held = _held(payload, {first: at for first, at in fresh.values()})
    return [i for i, (first, _) in fresh.items() if first in held]


def _held(payload: dict, calls: dict[str, float]) -> set[str]:
    """Those of these refused calls, each with its time, whose words the call of this payload cannot have read: it is
    of the same message, or the two cannot be told apart yet."""
    call = str(payload.get("tool_use_id") or "")
    now = time.time()
    calls = {first: at for first, at in calls.items() if now - at < RECENT}
    if not call or not calls:
        return set()
    message = _messages(payload, {call, *calls})
    return {first for first, at in calls.items()
            if (message[first] == message[call] if first in message and call in message else now - at < AT_ONCE)}


def _messages(payload: dict, calls: set[str]) -> dict[str, str]:
    """The message each of these calls came in, as far as the end of the transcript holds them."""
    from claude_ops import log_cap

    out: dict[str, str] = {}
    path = _conversation(payload)
    if path is None:
        return out
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return out
        data = log_cap.tail(path, 1024 * 1024)
    except (OSError, ValueError):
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