"""Reading a Claude Code transcript: its last turn, and the records Claude Code writes about itself.

    delivery_notices(path, offset=0) -> (notices, next_offset)
    last_turn(path) -> the records from the newest message of the user on
    ended_turn(event) -> the same for the turn a Stop hook's event ends, with its final text
    lines_from_end(path) -> the lines, newest first

WHY. One Claude Code session can send a message straight into another (the SendMessage tool). The
receiving session can hold the message for its user, refuse it outright (the setting
`crossSessionInbound: "refuse"`), let it expire or drop it. The receiver then writes nothing about
it. Only the SENDER's transcript gets a short notice, and the sender's Claude may not mention it. A
program that watches several sessions can read these notices to learn which messages never arrived.

THE TEST. A notice is the record that Claude Code's own detector accepts, copied exactly.
  - the record's "type" is "user"
  - its "isMeta" is true
  - it has no "origin" key (a message from another session carries one, {"kind": "peer", ...})
  - its text starts with "[Cross-session delivery notice]", where the text is message.content when
    that is a string, or the "text" of its first element when it is a list
The same words appear in many other records, all of which this leaves out. The SendMessage tool's
own description quotes the marker in the middle of a sentence, a tool result can repeat it, and a
person can paste a notice into a message of their own (that record has no "isMeta"). Nothing is
matched on a substring.

WHAT EACH NOTICE GIVES. A dict with
  key        the record's "uuid", or "@<byte offset of its line>" when it has none
  timestamp  the record's "timestamp" (a string, as written), or None
  text       the notice's whole text
  kind       what happened to the message, read from the wording. A local session gives "held",
             "denied", "expired", "delivered", "refused" or "dropped". A cloud or Remote Control
             session can also give "released", "shown", "taken", "unverified", "rate_limited",
             "duplicate", "loop", "queue_full" or "other". A wording this module does not know
             gives "unknown", and the notice is still returned.
  route      "local" (a session on this machine) or "remote" (a cloud or Remote Control session)
  count      how many messages the notice covers
  recipients the addresses it names (Claude Code lists at most three), or [] when it names none
  msg_ids    the message ids it names (Claude Code lists at most five)
  reason     why a "dropped" notice says the messages were dropped, or None
When the kind is "unknown", route, count, recipients, msg_ids and reason are all None. Nothing is
guessed from a wording that did not match.

READING A LITTLE AT A TIME. A transcript only grows, and can hold gigabytes. `delivery_notices`
reads from `offset` (0, or a value it returned before) to the end of the last complete line, and
returns where that is. A last line still being written has no newline yet, so it is left for the
next call, which reads it whole. Lines that do not hold the marker are not parsed at all.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

MARKER = "[Cross-session delivery notice]"
_MARKER_BYTES = MARKER.encode()

# " (2 recipients: a, b; msg_id: id1, id2)" or " (msg_id: id1)", and Claude Code cuts a long list with ", …"
_SENDS = r" \((?:[^:;()]*\brecipients?: (?P<recipients>[^;()]*); )?msg_id: (?P<ids>[^()]*)\)"
_MESSAGES = r"(?:Your message|(?P<n>\d+) of your messages)"

_LOCAL_KINDS = {
    "held by that session": "held",
    "denied by the recipient user": "denied",
    "not approved before expiry": "expired",
    "approved and released to that session": "delivered",
    "refused": "refused",
}
_LOCAL = re.compile(
    rf" {_MESSAGES} to another session (?:was|were) "
    rf"(?P<phrase>{'|'.join(map(re.escape, _LOCAL_KINDS))})(?:{_SENDS})?[.:]")
_DROPPED = re.compile(
    rf" Do not resend now: (?:one of your messages|(?P<n>\d+) of your messages) to another session "
    rf"(?:was|were) dropped at that session's inbox(?:{_SENDS})? and NOT delivered"
    rf"(?: \((?P<reason>[^()]*)\))?\.")
_REMOTE = re.compile(
    rf" {_MESSAGES} to a cloud or Remote Control session(?:{_SENDS})?"
    rf"(?P<rest>: that session reports that .*| (?:is|are) no longer waiting there.*)", re.S)
# what a cloud or Remote Control session reports, in the words Claude Code uses for each outcome
_REMOTE_KINDS = (
    ("it is holding ", "held"),
    ("it has now accepted ", "released"),
    ("it is no longer holding ", "released"),
    ("its Claude has now been given ", "shown"),
    ("nobody approved ", "expired"),
    ("its user declined ", "denied"),
    ("it does not accept cross-session messages", "refused"),
    ("it takes messages only from verified devices", "unverified"),
    ("messages came faster than it accepts", "rate_limited"),
    ("it had just received the same text", "duplicate"),
    ("it cut a relay loop", "loop"),
    ("its queue of waiting messages was full", "queue_full"),
    ("it dropped ", "other"),
)


def is_notice(record: dict) -> bool:
    """True when `record` is a delivery notice, by the same test Claude Code uses."""
    if record.get("type") != "user" or record.get("isMeta") is not True or "origin" in record:
        return False
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        first = content[0] if content else None
        text = first.get("text") if isinstance(first, dict) else None
    else:
        text = content
    return isinstance(text, str) and text.startswith(MARKER)


def _text(record: dict) -> str:
    content = record["message"]["content"]
    return content[0]["text"] if isinstance(content, list) else content


def _list(s: str | None) -> list[str]:
    if not s:
        return []
    return [x for x in s.split(", ") if x and x != "…"]


def _sends(m: re.Match, count: int) -> dict:
    return {"count": count, "recipients": _list(m.group("recipients")), "msg_ids": _list(m.group("ids"))}


def parse(text: str) -> dict:
    """The parts of a notice's text: kind, route, count, recipients, msg_ids and reason.

    A wording that is not recognised gives kind "unknown" and None for every other part."""
    rest = text[len(MARKER):] if text.startswith(MARKER) else ""
    count = lambda m: int(m.group("n")) if m.group("n") else 1  # noqa: E731
    m = _LOCAL.match(rest)
    if m:
        return {"kind": _LOCAL_KINDS[m.group("phrase")], "route": "local", **_sends(m, count(m)),
                "reason": None}
    m = _DROPPED.match(rest)
    if m:
        return {"kind": "dropped", "route": "local", **_sends(m, count(m)), "reason": m.group("reason")}
    m = _REMOTE.match(rest)
    if m:
        said = m.group("rest")
        kind = None
        if said.startswith(" is no longer waiting") or said.startswith(" are no longer waiting"):
            kind = "taken"
        else:
            reported = said[len(": that session reports that "):]
            kind = next((k for words, k in _REMOTE_KINDS if reported.startswith(words)), None)
        if kind:
            return {"kind": kind, "route": "remote", **_sends(m, count(m)), "reason": None}
    return {"kind": "unknown", "route": None, "count": None, "recipients": None, "msg_ids": None,
            "reason": None}


def lines_from_end(path: Path | str, block: int = 1 << 20, limit: int | None = None, floor_at: int = 0):
    """The file's lines, newest first, read backwards in blocks so a long transcript is not read
    whole to find its last few records. With `limit`, only the last `limit` bytes are read, and with
    `floor_at` nothing before that byte is. A line cut by either edge is not yielded."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end, rest = f.tell(), b""
        floor = max(floor_at, 0 if limit is None else end - limit, 0)
        while end > floor:
            start = max(floor, end - block)
            f.seek(start)
            chunk = f.read(end - start) + rest
            lines = chunk.split(b"\n")
            rest = lines.pop(0) if start > 0 else b""
            for line in reversed(lines):
                if line.strip():
                    yield line.decode("utf-8", "replace")
            end = start


def is_tool_result(record: dict) -> bool:
    """A tool result is stored as a user record, but it is not the user speaking."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def stopped_by_hook(records: list[dict]) -> bool:
    """Whether a hook ended the newest turn in `records` (oldest first) by answering `"continue": false`.

    Such a turn has no last answer of the model. It stops after a tool result, which looks like a session that still
    works, and only the note Claude Code writes beside the result says that it is over. A message of the user after it
    starts a new turn, so the caller first makes sure that the newest message is a tool result."""
    for record in reversed(records):
        if record.get("type") == "assistant":
            return False
        if (record.get("attachment") or {}).get("type") == "hook_stopped_continuation":
            return True
    return False


def last_turn(path: Path | str) -> list[dict]:
    """The transcript's records from the newest message of the user to the end, oldest first, or every record when
    the user said nothing yet.

    Read from the end and only that far, however long the turn is, because a transcript can hold gigabytes and its
    last turn a few hundred kilobytes. A line that is not a whole record (the last one can still be being written)
    is left out."""
    turn: list[dict] = []
    for line in lines_from_end(path):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        turn.append(record)
        if record.get("type") == "user" and not is_tool_result(record):
            break
    turn.reverse()
    return turn


def ended_turn(event: dict) -> list[dict]:
    """The records of the turn that a Stop hook's `event` ends, the final text included.

    Claude Code writes the transcript with a delay, so the final text is often not in the file yet when a Stop hook
    reads it. The event carries that text in `last_assistant_message`, and it is added here as the newest record. An
    event without it (an older Claude Code, or a turn that ended without text) gives what the file holds."""
    turn, said = last_turn(event["transcript_path"]), event.get("last_assistant_message")
    if isinstance(said, str) and said.strip():
        turn.append({"type": "assistant", "message": {"role": "assistant", "content": said}})
    return turn


def delivery_notices(path: Path | str, offset: int = 0) -> tuple[list[dict], int]:
    """Every delivery notice in the transcript at `path` from byte `offset`, and the offset to read
    from next time. `offset` must be 0 or a value this function returned for the same file."""
    notices: list[dict] = []
    with open(path, "rb") as fh:
        fh.seek(offset)
        pos = offset
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # still being written: the next call reads it whole
            start, pos = pos, pos + len(raw)
            if _MARKER_BYTES not in raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(record, dict) or not is_notice(record):
                continue
            text = _text(record)
            notices.append({"key": record.get("uuid") or f"@{start}", "timestamp": record.get("timestamp"),
                            "text": text, **parse(text)})
    return notices, pos
