"""Checks of a text that goes out, or of a helper that starts, against what the session did just before.

These are flows of `claude_ops.hooks.flows`, like those of `claude_ops.hooks.outgoing`. They read the newest part of the
conversation (`transcript_path` of the payload), 4 million bytes unless the settings name `bytes`:

- `pictures`: a picture that does not exist, or that the session did not look at since it was last changed. Looking is a
  `Read` of the file, or a tool whose answer showed a picture and whose call names the file.
- `sourced`: a sentence that says what state a named thing is in ("#12 is merged", "app.py is fixed") while no result,
  call or message of the conversation names that thing, an address that stands nowhere in it, and a sentence that only
  announces a check.
  With `turn` in its settings a state needs a reading since the newest message to the session.
- `counted`: a number that stands nowhere in the conversation, and a percentage that does not say of what.
- `passed_on`: an order that names an order the session received, and does not carry its line `Not allowed:` word for word.
- `helper`: a helper without its kind, or with a type or model that its kind does not have, and a tool that only starts
  after the user asked for it.

`texts`, `inside` and `opens` are read as `outgoing` reads them. More settings:

    "pictures": {"send": ["pictures", "questions"]}        fields that hold pictures (a path, or an object with `path`/`picture`)
    "pages": {"publish": "path"}                           a field with the path of a markdown file whose pictures go out
    "drafts": {"publish": {"show": false}}                 input that only stores a page, so that the session can look at it
    "kinds": {"look": {"type": "reader", "model": "haiku"}, "other": {}}     a kind stands before a colon in `description`,
                                                       and the model "*" means that one has to be named.
                                                       `type` may be a list
    "own_model": ["web-reader"]                            types of helpers that bring their model with them
    "asked": {"Workflow": "\\\\brun a workflow\\\\b"}          what the user must have written before this tool starts

When the conversation cannot be read, nothing is known and the call passes as if the check were not there.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re

from claude_ops import transcript
from claude_ops.hooks import flows, outgoing

BYTES = 4_000_000
#: how far back a look at a picture and the user's own words are searched
FAR = 40_000_000
MOST_NAMED = 5

_IMAGE = re.compile(r"\.(?:png|jpe?g|gif|webp|heic)$", re.I)
_SHOWN = re.compile(r"!\[[^\]\n]{0,300}\]\(([^()\s]{1,1000})[^)\n]{0,200}\)")
_STATE = re.compile(
    r"\b(?:is|are|was|were|has been|have been|went|goes|stays?|still)\s+(?:now |already |all |still |not |no longer |finally |fully ){0,2}"
    r"(?:live|merged|deployed|released|published|fixed|repaired|done|finished|ready|running|up|down|open|closed|green|red|broken|gone"
    r"|deleted|removed|installed|working|online|offline|paid|sent|approved|waiting|stopped|off|on)\b", re.I)
_THING = re.compile(r"(?<![\w/#.-])(?:#\d{2,}|(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![\w-])"
                    r"|[\w-]+\.(?:py|sh|sql|json|jsonl|md|toml|ya?ml|tsx?|css)\b)")
_ANNOUNCES = re.compile(r"\b(?:let me|I(?:'ll| will| am going to)(?: just| quickly| now)?) (?:check|verify|look (?:at|into)|confirm|investigate)\b", re.I)
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
#: what holds a digit and counts nothing: an address, a name, a date, a time, a version, a list's own number
_NO_COUNT = re.compile(
    rf"\b\w+://\S+|\b\d{{1,2}}(?:st|nd|rd|th)?(?: (?:and|to|or) \d{{1,2}})? {_MONTH}\b(?: \d{{4}})?|\b{_MONTH} \d{{1,2}}\b"
    r"|\b(?:19|20)\d\d\b|\b\d{1,2}:\d\d\b|#\d+|\b\d+\.\d+\.\d+\b|(?m:^\s*\d+[.)] )|\(\d\)|\b\d+[A-Za-z]\w*|\b[A-Za-z][\w.-]*\d[\w.-]*", re.I)
_NUMBER = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
#: 388,18 as much of Europe writes it
_COMMA = re.compile(r"(?<![\d,.])(\d{1,6}),(\d{1,2})(?![\d,])")
_PERCENT = re.compile(r"\d\s?(?:%|percent\b|per cent\b)", re.I)
_BASE = re.compile(r"\b(?:of|from|than|between|by|over|above|below|under|at|to)\b", re.I)
#: smaller numbers are counted by eye, and stand in nearly every result anyway
SMALL = 12


def records(call: flows.Call, size: int = BYTES, word: str | None = None) -> list[dict] | None:
    """The newest records of the conversation, oldest first, or None when nobody can read it. With `word` only the lines
    that hold it are read."""
    given = call.payload.get("records")
    if isinstance(given, list):
        return given
    path = call.payload.get("transcript_path")
    if not path or not os.path.exists(path):
        return None
    found = []
    for line in transcript.lines_from_end(path, limit=size):
        if word is not None and word not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            found.append(record)
    return found[::-1]


def _blocks(record: dict) -> list[dict]:
    content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def read_before(found: list[dict], call: flows.Call) -> str:
    """Everything the session was given or asked for: results, messages to it and its other calls. Its own words, this
    call and earlier sends of the same tool are left out, because a claim is no source for itself."""
    parts = []
    for record in found:
        for b in _blocks(record):
            kind = b.get("type")
            if kind == "tool_result":
                parts.append(_text(b.get("content")))
            elif kind == "tool_use" and b.get("name") not in call.settings.get("texts", {}):
                parts.append(json.dumps(b.get("input"), ensure_ascii=False))
            elif kind == "text" and record.get("type") == "user":
                parts.append(str(b.get("text") or ""))
        extra = record.get("attachment")
        if extra:
            parts.append(json.dumps(extra, ensure_ascii=False))
    return "\n".join(parts)


def newest_turn(found: list[dict]) -> list[dict]:
    """The records from the newest message to the session on."""
    for n in range(len(found) - 1, -1, -1):
        if found[n].get("type") == "user" and not found[n].get("isMeta") and not transcript.is_tool_result(found[n]):
            return found[n:]
    return found


def _when(record: dict) -> float:
    try:
        return dt.datetime.fromisoformat(str(record.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _answer(faults: list[str]):
    return flows.Hold(" ".join(dict.fromkeys(faults))) if faults else flows.Pass()


# -- pictures

def _paths(value) -> list[str]:
    if isinstance(value, str):
        shown = [m.group(1) for m in _SHOWN.finditer(value[:outgoing.MOST_READ])]
        return [value] if _IMAGE.search(value) and "\n" not in value and not shown else shown
    if isinstance(value, list):
        return [p for v in value for p in _paths(v)]
    if isinstance(value, dict):
        return [p for v in value.values() for p in _paths(v)]
    return []


def _pictures(call: flows.Call) -> list[str]:
    found = [p for f in call.settings.get("pictures", {}).get(call.tool, []) for p in _paths(call.input.get(f))]
    page = call.input.get(call.settings.get("pages", {}).get(call.tool, ""))
    if isinstance(page, str) and page.endswith(".md"):
        page = os.path.expanduser(page)
        try:
            with open(page, encoding="utf-8", errors="replace") as f:
                text = f.read(outgoing.MOST_READ)
        except OSError:
            text = ""
        found += [os.path.join(os.path.dirname(page), os.path.expanduser(p)) for p in _paths(text + "\n")]
    return list(dict.fromkeys(os.path.expanduser(p) for p in found if "://" not in p and not p.startswith("data:")))


def _looked(found: list[dict], path: str) -> float:
    """When the session last saw this picture, as a time, or 0."""
    name, real, calls, last = os.path.basename(path), os.path.realpath(path), {}, 0.0
    for record in found:
        for b in _blocks(record):
            if b.get("type") == "tool_use" and name in json.dumps(b.get("input"), ensure_ascii=False):
                given = b.get("input") or {}
                file = str(given.get("file_path") or "")
                if b.get("name") == "Read" and os.path.realpath(os.path.expanduser(file)) != real:
                    continue
                calls[b.get("id")] = b.get("name")
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls and not b.get("is_error"):
                content = b.get("content")
                if calls[b["tool_use_id"]] == "Read" or isinstance(content, list) and any(
                        isinstance(x, dict) and x.get("type") == "image" for x in content):
                    last = max(last, _when(record))
    return last


def pictures(call: flows.Call):
    draft = call.settings.get("drafts", {}).get(call.tool)
    if draft and all(k in call.input and call.input[k] == v for k, v in draft.items()):
        return None
    paths = _pictures(call)
    if not paths:
        return None
    faults, found = [], None
    for path in paths:
        if not os.path.exists(path):
            faults.append(f"The picture {path} does not exist.")
            continue
        if found is None:
            found = records(call, FAR)
            if found is None:
                return None
        seen = _looked(found, path)
        if not seen:
            faults.append(f"You have not looked at {path}. Open it with Read, and see that it shows the right thing and nothing private.")
        elif seen + 1 < os.path.getmtime(path):
            faults.append(f"{path} was changed after you looked at it. Open it again with Read.")
    return _answer(faults)


# -- claims and numbers

def sourced(call: flows.Call):
    parts = outgoing.texts(call)
    if not parts:
        return None
    found = records(call)
    if found is None:
        return None
    before, faults = None, []
    turn = newest_turn(found) if call.settings.get("turn") else None
    lately = "in this turn" if turn is not None else "lately"
    for _name, where, text in parts:
        for s in outgoing.sentences(outgoing.own(text)):
            if m := _ANNOUNCES.search(s):
                faults.append(f'{where} announces a check ("{m.group(0)}"). Run it, and write what it showed.')
            state = _STATE.search(s)
            if not state:
                continue
            if turn is not None and not any(transcript.is_tool_result(x) for x in turn):
                faults.append(f'{where} says how something stands ("{outgoing._shown(s)}"), and you read nothing in this turn. Read it now.')
                continue
            things = _THING.findall(s)
            read = read_before(found if turn is None else turn, call) if things else ""
            for t in things:
                if t.lstrip("#") not in read:
                    faults.append(f"{where} says what state {t} is in, and nothing you read {lately} names {t}. Read it now and write what it says.")
        for m in outgoing._URL.finditer(text):
            address = m.group(0).rstrip(".,;:!?*_")
            before = read_before(found, call) if before is None else before
            if address not in before:
                faults.append(f"{where} has the address {outgoing._shown(address, 90)}, which stands in nothing you read lately. Open it, or "
                              "take the one that a tool gave you.")
    return _answer(faults[:MOST_NAMED])


def _value(number: str) -> float:
    return float(number.replace(",", ""))


def counted(call: flows.Call):
    parts = outgoing.texts(call)
    if not parts:
        return None
    found = records(call)
    if found is None:
        return None
    known: set[float] | None = None
    faults, unknown, moment = [], [], False
    for _name, where, text in parts:
        own = _NO_COUNT.sub(" ", outgoing.own(text))
        for s in outgoing.sentences(outgoing.own(text)):
            if _PERCENT.search(s) and not _BASE.search(s):
                faults.append(f'{where} has a percentage that does not say of what ("{outgoing._shown(s)}").')
        for m in _NUMBER.finditer(own):
            n = m.group(0)
            value = _value(n)
            if value <= SMALL:
                continue
            moment = True
            if known is None:
                read = read_before(found, call)
                known = {_value(x) for x in _NUMBER.findall(read)} | {float(f"{a}.{b}") for a, b in _COMMA.findall(read)}
            if not _known(value, known, n.endswith("00") or bool(_ABOUT.search(own[max(0, m.start() - 40):m.start()]))):
                unknown.append(n)
    if unknown:
        faults.append(f"These numbers stand in nothing you read lately: {', '.join(list(dict.fromkeys(unknown))[:MOST_NAMED])}. Say what was "
                      "counted and over what, and read it again before you write it.")
    return _answer(faults) if faults or moment else None


_ABOUT = re.compile(r"\b(?:about|around|nearly|almost|roughly|some|over|under|more than|less than|up to|close to)\W+(?:\w+\W+)?$", re.I)


def _known(value: float, known: set[float], loose: bool) -> bool:
    """A number the session read, or one that is rounded from it. A `loose` one (it says "about", or ends with zeros) may
    also be the same in another unit, a few percent away."""
    if value in known or any(round(k, 1 if value != int(value) else 0) == value for k in known):
        return True
    return loose and any(k and abs(k * f - value) <= 0.03 * value for k in known for f in (1, 0.001, 1000, 100, 1 / 60))


# -- orders

_ITEM = re.compile(r"\b[0-9a-f]{8}\b")


def _plain(words: str) -> str:
    return " ".join(words.replace("**", "").split()).lower()


def passed_on(call: flows.Call):
    parts = outgoing.texts(call)
    if not parts or call.input.get("reply_to") or outgoing.to_itself(call):
        return None
    text = "\n".join(t for _n, _w, t in parts)
    ids = set(_ITEM.findall(text)) | set(_ITEM.findall(str(call.input.get("items") or "")))
    if not ids or call.input.get("kind") not in (None, "", "work") or call.input.get("go_ask"):
        return None
    found = records(call, FAR, "ot allowed")
    if found is None:
        return None
    said, missing, moment = _plain(text), [], False
    for record in found:
        for b in _blocks(record):
            got = _text(b.get("content")) if b.get("type") == "tool_result" else b.get("text") if record.get("type") == "user" else ""
            # the order itself: what the item asks stands after its own id, and the lines beside it belong to it
            for part in re.split(r"(?m)^(?=Item: )", str(got or "")):
                head = re.match(r"Item: ([0-9a-f]{8})", part)
                if not head or head.group(1) not in ids:
                    continue
                for line in outgoing._LINE.findall(part):
                    moment = True
                    if _plain(line) not in said:
                        missing.append(" ".join(line.split()))
    if missing:
        return flows.Hold("The order you pass on has a line that yours does not carry word for word. Copy it: "
                          + " ".join(f'"{x}"' for x in list(dict.fromkeys(missing))[:MOST_NAMED]))
    return flows.Pass() if moment else None


# -- helpers

def _typed(record: dict) -> str:
    """What the user wrote, without what a program put into the conversation."""
    if record.get("type") != "user" or record.get("isMeta") or transcript.is_tool_result(record):
        return ""
    text = "\n".join(str(b.get("text") or "") for b in _blocks(record) if b.get("type") == "text")
    return "" if text.lstrip().startswith(("<", "[")) else text


def helper(call: flows.Call):
    asked = call.settings.get("asked", {}).get(call.tool)
    if asked:
        found = records(call, FAR, '"user"')
        if found is None:
            return None
        if any(re.search(asked, _typed(r), re.I) for r in found):
            return flows.Pass()
        return flows.Hold(f"{call.tool} starts only after the user asked for it in their own words. Use single helpers, or ask first.")
    kinds = call.settings.get("kinds")
    if not kinds or "description" not in call.input:
        return None
    kind, colon, _rest = str(call.input.get("description") or "").partition(":")
    wanted = kinds.get(kind.strip().lower()) if colon else None
    if wanted is None:
        return flows.Hold("Begin the description with the kind of work and a colon, one of " + ", ".join(f"{k}:" for k in kinds) + ".")
    faults, given = [], call.input.get("subagent_type")
    types = [wanted["type"]] if isinstance(wanted.get("type"), str) else wanted.get("type") or []
    if types and given not in types:
        faults.append(f"A helper of the kind {kind}: has subagent_type {' or '.join(types)}.")
    if given in call.settings.get("own_model", []):
        return _answer(faults)
    model = wanted.get("model")
    if model == "*" and not call.input.get("model"):
        faults.append(f"A helper of the kind {kind}: names its model, so that nobody gets the costliest one by chance.")
    elif (m := model) and m != "*" and call.input.get("model") != m:
        faults.append(f'A helper of the kind {kind}: has model "{m}".')
    return _answer(faults)
