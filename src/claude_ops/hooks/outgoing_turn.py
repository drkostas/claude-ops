"""Checks of a text that goes out, or of a helper that starts, against what the session did just before.

These are flows of `claude_ops.hooks.flows`, like those of `claude_ops.hooks.outgoing`. They read the newest part of the
conversation (`transcript_path` of the payload), 4 million bytes unless the settings name `bytes`:

- `pictures`: a picture that does not exist, or that the session did not look at since it was last changed. Looking is a
  `Read` of the file, or a tool whose answer showed a picture and whose call names the file.
- `page_seen`: a page that the session stored and now sends, when it saw no picture at all since the page last changed.
- `sourced`: a sentence that says what state a named thing is in ("#12 is merged", "app.py is fixed") while no result,
  call or message of the conversation names that thing, an address that stands nowhere in its newest 40 million bytes, and a sentence that only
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
    "stored": {"tool": "publish", "name": "title", "file": "path", "address": "book://page/"}     for `page_seen`, how a page
                                                       is stored, and the address (or a list) that a text names it by
    "named": {"ask": ["page"]}                             fields that hold the bare name of a page
    "kinds": {"look": {"type": "reader", "model": "haiku"}, "other": {}}     a kind stands before a colon in `description`,
                                                       and the model "*" means that one has to be named.
                                                       `type` may be a list
    "built": ["https://maps.example.org/search?"]          starts of addresses that are made from words, and read nowhere
    "own_model": ["web-reader"]                            types of helpers that bring their model with them
    "asked": {"Workflow": "\\\\brun a workflow\\\\b"}          what the user must have written before this tool starts

When the conversation cannot be read, nothing is known and the call passes as if the check were not there.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import html
import json
import os
import re
import urllib.parse

from claude_ops import transcript
from claude_ops.hooks import flows, outgoing

BYTES = 4_000_000
#: how far back a look at a picture and the user's own words are searched
FAR = 40_000_000
MOST_NAMED = 5

_IMAGE = re.compile(r"\.(?:png|jpe?g|gif|webp|heic|svg)$", re.I)
_SHOWN = re.compile(r"!\[[^\]\n]{0,300}\]\((?:<([^<>\n]{1,1000})>|([^()\s]{1,1000}))[^)\n]{0,200}\)|<img\b[^<>]{0,500}?\bsrc=[\"']([^\"'<>]{1,1000})")
_DONE = r"merged|deployed|released|published|fixed|repaired|deleted|removed|installed|failed"
_STATE = re.compile(
    r"\b(?:is|are|was|were|has been|have been|went|goes|stays?|still)\s+(?:now |already |all |still |not |no longer |finally |fully ){0,2}"
    rf"(?:{_DONE}|live|done|finished|ready|running|up(?! to)|down|open|closed|green|red|broken|failing|passing|gone|working"
    r"|online|offline|paid|sent|approved|waiting|stopped|off|on(?! \w))\b"
    rf"|\b(?:has|have) (?:{_DONE})\b|#\d+ (?:{_DONE})\b|\b(?:{_DONE}) (?:#|PR )\d", re.I)
#: words before a claim, in the same clause, that make it none: a condition, a gap that is named, a denial
_NO_CLAIM = re.compile(r"\b(?:if|once|when|whenever|until|unless|whether|as soon as|did not|have not|has not|could not|cannot tell|unknown)\b"
                       r"|^\W*(?:no|none|nothing|nobody)\b(?!\W+(?:problem|worries|doubt))", re.I)
_THING = re.compile(r"(?<![\w/#.-])(?:#\d{2,}|PR \d{2,}|(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![\w-])"
                    r"|(?!(?:Node|Next|Nuxt|Vue|Three|Express|D3)\.js\b)[\w-]{1,100}\.(?:py|sh|sql|jsonl?|md|toml|ya?ml|[jt]sx?|css|html|txt)\b)")
_ANNOUNCES = re.compile(r"\b(?:let me|I(?:'ll| will| am going to)(?: just| quickly| now)?) (?:check|verify|look (?:at|into)|confirm|investigate)\b"
                        r"(?![^.!?]{0,200}\b(?:by|when|after|until|tomorrow|tonight|next|as soon as|at \d|on (?:\d|(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day))\b)", re.I)
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
#: what holds a digit and counts nothing: an address, a name, a date, a time, a version, a list's own number
_NO_COUNT = re.compile(
    rf"\b\w{{1,20}}://\S+|\b\d{{4}}-\d\d-\d\d\b|\b24/7\b|\b[0-3]?\d/[01]?\d/\d{{2,4}}\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?(?: (?:and|to|or) \d{{1,2}})? {_MONTH}\b(?:\.? \d{{4}})?|\b{_MONTH}\.? \d{{1,2}}\b"
    r"|\b(?:again|back|ready|starts?|begins?|ends?|due|leaves?|later) in (?:about )?\d{1,4} (?:seconds?|minutes?|hours?|days?|weeks?|months?)\b"
    r"|\b(?:19|20)\d\d\b(?![.,]\d)|\b\d{1,2}:\d\d\b|#\d+|\b\d+\.\d+\.\d[\d.]*|(?m:^\s{0,20}\d+[.)] )|\(\d\)|\b\d+(?:st|nd|rd|th)\b"
    r"|(?<![\w.,-])\d+[A-Za-z]+[\w-]*\d[\w-]*|(?<![\w.-])[A-Za-z_][\w.-]*", re.I)
_NUMBER = re.compile(r"(?<!\d)(?:\d{1,3}(?:,\d{3}){1,4}(?:\.\d{1,9})?|\d{1,15}(?:\.\d{1,9})?)(?!\d)")
_THREES = r"\d{1,3}(?:\.\d{3}){1,4}"
#: 1.250,00 and 45,20, and beside a currency also 1.250, are amounts as much of Europe writes them
_AMOUNT = re.compile(rf"(?P<whole>(?<![\d.,])(?:{_THREES}|\d{{1,3}}(?:[ \u00a0\u202f]\d{{3}}){{1,4}}|\d{{1,9}})),(?P<cents>\d{{1,2}})(?![\d,])(?!\.\d)"
                     rf"|(?:€|£|\bEUR)\s{{0,2}}(?P<after>{_THREES})(?![\d]|[.,]\d)"
                     rf"|(?<![\d.,])(?P<before>{_THREES})(?:,-)?(?=(?:\s?(?:to|and|or|-|–)\s?{_THREES})?\**\s{{0,2}}(?:€|£|euros?\b|EUR\b))", re.I)
#: every number of a long text in one quick pass, read by _numbers
_ANY = re.compile(r"\d+(?:[.,]\d+)*")
_PERCENT = re.compile(r"(?<!\b100)(?<!\b100 )(?<=\d)\s?(?:%|percent\b|per cent\b)", re.I)
_BASE = re.compile(r"\b(?:of|from|than|between|by|over|above|below)\b|\b(?:at|to)\s+(?=\d)", re.I)
#: unknown numbers after which a text is judged by what was found so far
MOST_LOOKED = 50
#: addresses of one text that are judged, and the unknown ones among them that are searched far back
MOST_LINKS, MOST_FAR = 1000, 25
#: smaller numbers are counted by eye, and stand in nearly every result anyway
SMALL = 12


def records(call: flows.Call, size: int = BYTES, wanted=None) -> list[dict] | None:
    """The newest records of the conversation, oldest first, or None when nobody can read it. `wanted` says of a line
    whether it is worth reading."""
    given = call.payload.get("records")
    if isinstance(given, list):
        return [r for r in given if isinstance(r, dict)]
    path = call.payload.get("transcript_path")
    if not isinstance(path, str) or not os.path.isfile(path):
        return None
    found = []
    for line in transcript.lines_from_end(path, limit=size):
        if wanted is not None and not wanted(line):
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


#: a colour code, and a line end or a tab as JSON writes it, which would stick to the word beside it
_MARKS = re.compile(r"(?:\x1b|\\u001b)\[[\d;]{0,20}m|\\[nrt]")


def _told(text: str) -> str:
    """What a message to the session says. What it only asks is no reading of anything."""
    return " ".join(x for x in re.split(r"(?<=[.!?])\s+|\n+", text) if not x.rstrip().endswith("?"))


def read_before(found: list[dict], call: flows.Call) -> str:
    """Everything the session was given or asked for: results, messages to it and its other calls. Its own words, this
    call and earlier sends of the same tool are left out, because a claim is no source for itself."""
    parts = []
    for record in found:
        for b in _blocks(record):
            kind = b.get("type")
            if kind == "tool_result":
                # a send that these checks refused gets its own words back
                words = _text(b.get("content"))
                if "nothing you read" not in words or not _refused(b):
                    parts.append(words)
            elif kind == "tool_use" and str(b.get("name")) not in call.settings.get("texts", {}):
                parts.append(json.dumps(b.get("input"), ensure_ascii=False))
            elif kind == "text" and record.get("type") == "user":
                parts.append(_told(str(b.get("text") or "")))
        extra = record.get("attachment")
        if extra:
            parts.append(json.dumps(extra, ensure_ascii=False))
    return _MARKS.sub(" ", "\n".join(parts))


def _said_to_it(record: dict) -> str:
    """A message to the session, from the user or another session, and "" for what a program put there."""
    if record.get("type") != "user" or record.get("isMeta") or record.get("isCompactSummary") or transcript.is_tool_result(record):
        return ""
    text = "\n".join("[Image]" if b.get("type") == "image" else str(b.get("text") or "") for b in _blocks(record)).strip()
    return "" if text.startswith("<") and not text.startswith("<command-") else text


def newest_turn(found: list[dict]) -> list[dict]:
    """The records from the newest message to the session on."""
    for n in range(len(found) - 1, -1, -1):
        if _said_to_it(found[n]):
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
        shown = [a or b or c for a, b, c in _SHOWN.findall(outgoing._CODE.sub(" ", value[:outgoing.MOST_READ]))]
        return [value] if not shown and _IMAGE.search(value) and "\n" not in value and len(value) < 1000 else shown
    if isinstance(value, list):
        return [p for v in value for p in _paths(v)]
    if isinstance(value, dict):
        return [p for v in value.values() for p in _paths(v)]
    return []


def _file(path: str, folder: str) -> str | None:
    """The file that a picture's address names, or None for one that is no file of this machine."""
    if path.startswith("file://"):
        path = path[7:]
    if "://" in path or path.startswith("data:") or "\0" in path:
        return None
    full = os.path.join(folder, os.path.expanduser(path))
    return full if os.path.exists(full) else os.path.join(folder, os.path.expanduser(urllib.parse.unquote(path)))


def _pictures(call: flows.Call) -> list[str]:
    here = str(call.payload.get("cwd") or "")
    found = [_file(p, here) for f in call.settings.get("pictures", {}).get(call.tool, []) for p in _paths(call.input.get(f))]
    page = call.input.get(call.settings.get("pages", {}).get(call.tool, ""))
    if isinstance(page, str) and page.endswith(".md") and (page := _file(page, here)) and os.path.isfile(page):
        with contextlib.suppress(OSError), open(page, encoding="utf-8", errors="replace") as f:
            found += [_file(p, os.path.dirname(page)) for p in _paths(f.read(outgoing.MOST_READ) + "\n")]
    return list(dict.fromkeys(p for p in found if p))


def _looked(found: list[dict], path: str) -> float:
    """When the session last saw this picture, as a time, or 0."""
    real, calls, last = os.path.realpath(path), set(), 0.0
    name = re.compile(r"(?<![\w.-])" + re.escape(os.path.basename(path)) + r"(?![\w.-])")
    for record in found:
        for b in _blocks(record):
            if b.get("type") == "tool_use" and name.search(json.dumps(b.get("input"), ensure_ascii=False)):
                given = b.get("input") if isinstance(b.get("input"), dict) else {}
                if b.get("name") != "Read" or os.path.realpath(os.path.expanduser(str(given.get("file_path") or ""))) == real:
                    calls.add(str(b.get("id")))
            elif b.get("type") == "tool_result" and str(b.get("tool_use_id")) in calls and not b.get("is_error"):
                content = b.get("content")
                if path.endswith(".svg") or isinstance(content, list) and any(isinstance(x, dict) and x.get("type") == "image" for x in content):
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
            names = [os.path.basename(p) for p in paths]
            found = records(call, FAR, lambda line: '"image"' in line or any(n in line for n in names))
            if found is None:
                return None
        seen = _looked(found, path)
        if not seen:
            faults.append(f"You have not looked at {path}. Open it with Read, and see that it shows the right thing and nothing private.")
        elif seen + 1 < os.path.getmtime(path):
            faults.append(f"{path} was changed after you looked at it. Open it again with Read.")
    return _answer(faults)


def _strings_in(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [s for v in (value.values() if isinstance(value, dict) else value if isinstance(value, list) else []) for s in _strings_in(v)]


def _pages_sent(call: flows.Call, stored: dict) -> set[str]:
    """The names of the pages that this call brings to the reader."""
    draft = call.settings.get("drafts", {}).get(call.tool)
    if call.tool == stored["tool"]:
        kept = draft and all(k in call.input and call.input[k] == v for k, v in draft.items())
        return set() if kept else {str(call.input.get(stored["name"]) or "").strip()} - {""}
    forms = stored["address"] if isinstance(stored["address"], list) else [stored["address"]]
    address = re.compile(r"(?:" + "|".join(map(re.escape, forms)) + r")([\w.-]{1,200})")
    found = {m.rstrip("._-") for s in _strings_in(call.input) for m in address.findall(s)}
    return found | {x.strip() for f in call.settings.get("named", {}).get(call.tool, []) if isinstance(x := call.input.get(f), str) and x and "/" not in x}


#: a line with an answer that may say that a tool did not do its work
_MAY_REFUSE = re.compile(r'"is_error":\s*true|ok\\*"\s*:\s*false')


def _refused(result: dict) -> bool:
    """Whether a tool says that it did not do its work, by the outer `ok` of its answer."""
    if result.get("is_error"):
        return True
    words = _text(result.get("content"))
    for _ in range(3):
        try:
            said = json.JSONDecoder().raw_decode(words.lstrip())[0]
        except (ValueError, RecursionError):
            return False
        if not isinstance(said, dict):
            return False
        if "ok" in said:
            return said["ok"] is False
        words = said.get("result")
        if not isinstance(words, str):
            return False
    return False


def _pictured(result: dict) -> bool:
    content = result.get("content")
    return isinstance(content, list) and any(isinstance(x, dict) and x.get("type") == "image" for x in content)


def page_seen(call: flows.Call):
    stored = call.settings.get("stored")
    if not stored:
        return None
    names = _pages_sent(call, stored)
    found = records(call, FAR, lambda line: '"image"' in line or stored["tool"] in line or '"tool_use"' in line or _MAY_REFUSE.search(line)) if names else None
    if found is None:
        return None
    answers = {str(b.get("tool_use_id")): b for record in found for b in _blocks(record) if b.get("type") == "tool_result"}
    back_at = {str(b.get("tool_use_id")): record for record in found for b in _blocks(record) if b.get("type") == "tool_result"}
    given, looks = [(0.0, call.input)] if call.tool == stored["tool"] else [], []
    for record in found:
        for b in _blocks(record):
            if b.get("type") != "tool_use" or not isinstance(b.get("input"), dict):
                continue
            back = answers.get(str(b.get("id")), {})
            if b.get("name") == stored["tool"]:
                if not _refused(back):
                    given.append((_when(record), b["input"]))
            elif not back.get("is_error") and _pictured(back):
                shown = _file(str(b["input"].get("file_path") or ""), "") if b.get("name") == "Read" else None
                # an older picture cannot show the newer page. A look without a time is taken as a good one
                made = os.path.getmtime(shown) if shown and os.path.isfile(shown) else float("inf")
                looks.append(min(_when(back_at.get(str(b.get("id")), record)) or float("inf"), made))
    looked = max(looks, default=0.0)
    changed: dict[str, float] = {}
    for at, page in given:   # a look before the page was stored counts when its text has not changed since
        name = str(page.get(stored["name"]) or "").strip()
        if name in names:
            path = _file(str(page.get(stored["file"]) or "").strip(), str(call.payload.get("cwd") or ""))
            if path and os.path.isfile(path):
                written = os.path.getmtime(path)
                at = min(written, at or written)
            elif looks:   # the file is gone, so nobody can say whether the page changed after the look
                at = 0.0
            changed[name] = max(changed.get(name, 0.0), at)
    if not changed:   # another session stored it, or it was made outside the conversation
        return None
    return _answer([f"You have not looked at the page {n} since it last changed{_since(at, looked)}. Open it in the size of a phone, read the picture, and then send it."
                    for n, at in sorted(changed.items()) if looked < at or not looked])


def _since(changed: float, looked: float) -> str:
    """When a page changed and when the session looked last, as far as both are known."""
    if not changed:
        return ""
    return f" (at {_clock(changed)}, and {f'your last look was at {_clock(looked)}' if looked else 'you have looked at no picture'})"


def _clock(at: float) -> str:
    """A time as a person here reads it. The day stands beside it, because a look can be days old."""
    return f"{dt.datetime.fromtimestamp(at):%H:%M on %Y-%m-%d}"


# -- claims and numbers

def _names(read: str, thing: str) -> bool:
    """Whether what was read names this thing, and not only a longer word or number that holds it."""
    name = re.sub(r"^(?:#|PR )", "", thing)
    part = re.compile(r"\d" if name != thing else r"[0-9a-f]" if re.fullmatch(r"[0-9a-f]+", thing) else r"[\w-]")
    open_end, at = name == thing and "." not in name, read.find(name)   # a short form of a longer id names it
    while at >= 0:
        end = at + len(name)
        if not part.match(read[at - 1:at]) and (open_end or not part.match(read[end:end + 1])):
            return True
        at = read.find(name, at + 1)
    return False


def _opened(read: str, address: str) -> bool:
    """Whether what was read holds this address, with or without its last slash and the place on its page."""
    at = read.find(address)
    bare = "/" not in address
    while at >= 0:
        before, after = read[max(0, at - 4):at], read[at + len(address):at + len(address) + 2]
        whole = before.endswith("://") or before.lower() == "www." or not re.search(r"[\w./-]\Z", before)
        if whole and (re.match(r"(?![\w-]|\.\w)", after + " ") if bare else re.match(r"/?(?![\w/=&%-])", after + " ")):
            return True
        at = read.find(address, at + 1)
    return False


def _spelled(text: str) -> str:
    """Text whose addresses are written in one way, however a tool escaped them."""
    text = text.replace("\\/", "/").replace("\\u0026", "&")
    for _ in range(2):
        text = html.unescape(text)
    # %20 and its like stay, because a space or a comma would end the address there
    text = re.sub(r"(?:%[89A-Fa-f][0-9A-Fa-f])+", lambda m: urllib.parse.unquote(m.group(0)), text)
    text = re.sub(r"://[\w.:@-]*[A-Z][\w.:@-]*", lambda m: m.group(0).lower(), text)
    return re.sub(r"/(?=[#?])", "", text)


def _page(address: str) -> str:
    """An address in that one way, without `https://www.`. The place on its page stays when it names a thing of its own
    (#comment-1234, #inbox/a) and goes when it is a heading or a line (#step-2, #L120)."""
    page, _, place = _spelled(re.sub(r"\A(?:https?://)?(?:www\.)?", "", address, flags=re.I)).partition("#")
    host, slash, rest = page.rstrip("/").partition("/")
    return host.lower() + slash + rest + (f"#{place}" if re.search(r"[/!]|\d{3}", place) and not re.match(r"L\d+(?:-L?\d+)?\Z", place) else "")


def _piece(page: str) -> str:
    """The longest plain word of an address, which stands the same way in every spelling of it, or its host."""
    host, _, rest = page.partition("/")
    return max(re.findall(r"[A-Za-z0-9_-]+", re.sub(r"%\w\w", " ", rest)), key=len, default="") or host


def _claims(s: str, state: re.Match) -> bool:
    """Whether the sentence says that it is so. A question does not, and neither does a condition in front of it."""
    clause = re.split(r"[,;:]", s[:state.start()])[-1]
    return not s.rstrip(" \"'*_)").endswith("?") and not _NO_CLAIM.search(clause)


def sourced(call: flows.Call):
    parts = outgoing.texts(call)
    if not parts:
        return None
    found = records(call)
    if found is None:
        return None
    turn = newest_turn(found) if call.settings.get("turn") else None
    lately, source = ("lately", found) if turn is None else ("in this turn", turn)
    worked = any(transcript.is_tool_result(x) for x in source)
    told = " ".join(_told(_said_to_it(x)) for x in source)
    read, faults, linked, unread = None, [], {}, []
    built = call.settings.get("built")
    built = tuple(x for x in built if isinstance(x, str) and x) if isinstance(built, list) else ()
    for _name, where, text in parts:
        for s in outgoing.sentences(outgoing.own(text)):
            if m := _ANNOUNCES.search(s):
                faults.append(f'{where} announces a check ("{m.group(0)}"). Run it, and write what it showed.')
            state = _STATE.search(s)
            if not state or not _claims(s, state):
                continue
            things = _THING.findall(s)
            if turn is not None and not worked and not things:
                if not re.search(rf"\b{re.escape(state.group(0).split()[-1])}\b", told, re.I):
                    faults.append(f'{where} says how something stands ("{outgoing._shown(s)}"), and you read nothing in this turn. Read it now.')
                continue
            if things and read is None:
                read = read_before(source, call)
            for t in dict.fromkeys(things):
                if len(faults) < MOST_NAMED and not _names(read, t):
                    faults.append(f"{where} says what state {t} is in, and nothing you read {lately} names {t}. Read it now and write what it says.")
        for m in outgoing._URL.finditer(text):
            address = m.group(0).rstrip(".,;:!?*_")
            if len(linked) < MOST_LINKS and not address.startswith(built):
                linked.setdefault(_page(address), (address, where))
    if linked:
        before = read_before(found, call)
        unread = [p for p in linked if not _opened(before, p)]
    if unread:
        before = _spelled(before)
        unread = [p for p in unread if not _opened(before, p)][:MOST_FAR]
    if unread:
        # only now the long way back and every spelling: a page that was read hours ago is still one that was read
        pieces = {_piece(p) for p in unread}
        hosts = [x for x in pieces if x in unread]
        far = _spelled(read_before(records(call, FAR, lambda line: any(x in line for x in pieces) or bool(hosts) and any(
            x in line.lower() for x in hosts)) or [], call))
        faults += [f"{linked[p][1]} has the address {outgoing._shown(linked[p][0], 90)}, which stands in nothing you read. Open it, or take the "
                   "one that a tool gave you." for p in unread if not _opened(far, p)]
    return _answer(faults[:MOST_NAMED])


def _value(number: str) -> float:
    return float(number.replace(",", ""))


def _numbers(read: str) -> tuple[set[float], set[str]]:
    """Every number in what was read, each part of a row of them too, and 388,18 also as much of Europe means it. And the
    forms in which they stood there."""
    known, tokens = set(), set()
    for n in set(_ANY.findall(read)):
        pieces = n.split(",")
        whole, rest = n.rpartition(",")[::2]
        tokens.update(pieces)
        for x in {n.replace(",", ""), *pieces, f"{whole.replace('.', '').replace(',', '')}.{rest}" if whole and len(rest) < 3 else pieces[0]}:
            if len(x) < 40 and x.count(".") < 2:
                known.add(float(x))
    for m in _AMOUNT.finditer(read):
        digits = m["after"] or m["before"] or m["whole"]
        known.add(float(re.sub(r"[.\s]", "", digits) + (f".{m['cents']}" if m["cents"] else "")))
    return known, tokens


def _amounts(text: str) -> tuple[str, list[tuple[str, int, list[float], list[str]]]]:
    """The amounts that are written as in much of Europe, and the text without them. Each has the writer's own form, its
    place, what it can mean, and its parts, because "rows 14,15" are two numbers."""
    found = []
    # a date, an address or a name in front of a comma stays what it is. 1.250.000 looks like a version and is none
    kept = [m.span() for m in _NO_COUNT.finditer(text) if not re.fullmatch(_THREES, m[0])][::-1]

    def take(m: re.Match) -> str:
        group = "whole" if m["whole"] else "after" if m["after"] else "before"
        while kept and kept[-1][1] <= m.start(group):
            kept.pop()
        if kept and kept[-1][0] <= m.start(group):
            return m[0]
        digits, cents = m[group], m["cents"]
        groups = re.split(r"[.\s]", digits)
        values = [float("".join(groups) + (f".{cents}" if cents else ""))]
        if cents and len(groups) > 1 and "." not in digits:
            # "room 12 250,00" are two numbers, and the first is looked at by itself when the whole is unknown
            found.append((f"{digits},{cents}", m.start(group), values, [" ".join(groups[:-1]), groups[-1], cents]))
            return " " * len(m[0])
        if not cents and digits.count(".") == 1:
            values = [float(digits)] if digits.startswith("0") else [*values, float(digits)]   # 1.085 € is a price too
        found.append((f"{digits},{cents}" if cents else digits, m.start(group), values, [digits, cents] if cents else []))
        return " " * len(m[0])

    return _AMOUNT.sub(take, text), found


def _money(text: str, at: int) -> bool:
    return re.search(r"€|£|\b(?:EUR|euros?)\b", text[max(0, at - 6):at + 24], re.I) is not None


#: a currency right after a number, and one right before it that belongs to no number of its own
_CURRENCY_AFTER = re.compile(r"(?:,-)?\**[ \u00a0\u202f]{0,2}(?:€|£|euros?\b(?! coins?\b| notes?\b)|EUR\b)", re.I)
_CURRENCY_BEFORE = re.compile(r"(?<!\d)(?<!\d[ \u00a0\u202f])(?<!\d\*\*[ \u00a0\u202f])(?:[€£]|\bEUR)[ \u00a0\u202f]{0,2}\**\Z", re.I)


def _price(text: str, start: int, end: int) -> bool:
    """Whether a currency stands directly beside the number, so that a small one is no count made by eye."""
    return _CURRENCY_AFTER.match(text, end, end + 20) is not None or _CURRENCY_BEFORE.search(text[max(0, start - 12):start]) is not None


def counted(call: flows.Call):
    parts = outgoing.texts(call)
    if not parts:
        return None
    found = records(call)
    if found is None:
        return None
    known: set[float] | None = None
    tokens: set[str] = set()
    faults, unknown, stated, moment = [], [], set(), False
    for _name, where, text in parts:
        whole = outgoing.own(text)
        rest, numbers = _amounts(whole)
        own = _NO_COUNT.sub(lambda m: " " * len(m.group(0)), rest)   # every number keeps its place in the whole text
        for s in outgoing.sentences(whole):
            if _PERCENT.search(s) and not _BASE.search(s):
                faults.append(f'{where} has a percentage that does not say of what ("{outgoing._shown(s)}").')
        for m in _NUMBER.finditer(own):
            numbers.append((m[0], m.start(), [_value(m[0])], []))
        for form, start, values, pieces in numbers:
            after = whole[start + len(form):start + len(form) + 10]
            if values[0] == 100 and re.match(r"\s?(?:%|percent|per cent)", after):
                continue
            thousands = [values[0] * 1000] if re.match(r"[kK]\b", after) else []
            stated.update(values[:1])
            if max([values[0], *(float(x) for x in pieces if x.count(".") < 2)] if len(pieces) == 2 and "." not in pieces[0] and not _money(whole, start) else values[:1]) <= SMALL \
                    and not (values[0] and _price(whole, start, start + len(form))):
                continue
            moment = True
            if known is None:
                known, tokens = _numbers(read_before(found, call))
            loose = bool(_ABOUT.search(whole[max(0, start - 40):start]))
            if any(_known(v, known, loose or form.endswith("00")) for v in values[:1]) or any(_known(v, known, False) for v in values[1:]) \
                    or any(_known(v, known, True) for v in thousands):
                continue
            # "rows 14,15": each part was read by itself, or is small enough to be counted by eye
            if len(pieces) == 3:
                front = {float(pieces[0].replace(" ", ""))}, {float(x) for x in pieces[0].split()}
                seen = any(all(x <= SMALL or x in known for x in one) for one in front)
                if seen and (_known(float(f"{pieces[1]}.{pieces[2]}"), known, loose) or not _money(whole, start) and {pieces[1], pieces[2]} <= tokens):
                    continue
            elif pieces and not _money(whole, start) and all(x in tokens or x.isdigit() and int(x) <= SMALL and x == str(int(x)) for x in pieces):
                stated.update(float(x) for x in pieces if x.count(".") < 2)
                continue
            unknown.append((form, values[0]))
            if len(unknown) >= MOST_LOOKED:
                break
    if unknown and any(isinstance(x, dict) and x.get("type") == "image" for record in newest_turn(found) for b in _blocks(record)
                       for x in (b.get("content") if isinstance(b.get("content"), list) else [b])):
        unknown = []  # a number that was read from a picture stands in no text
    if unknown:
        sums = _sums({v for v in stated if v <= SMALL or known and v in known})
        unknown = [(form, v) for form, v in unknown if v not in sums]
    if unknown:
        faults.append(f"These numbers stand in nothing you read lately: {', '.join(list(dict.fromkeys(form for form, _v in unknown))[:MOST_NAMED])}. Say what was "
                      "counted and over what, and read it again before you write it.")
    return _answer(faults) if faults or moment else None


_ABOUT = re.compile(r"\b(?:about|around|nearly|almost|roughly|some|over|under|more than|less than|up to|close to)\W+(?:\w+\W+)?$", re.I)


def _sums(read: set[float]) -> set[float]:
    """What the text's own numbers make, two of them or all, when each of those was read."""
    rest = sorted(read)[:60]
    return {f(a, b) for n, a in enumerate(rest) for b in rest[:n] for f in (float.__add__, float.__sub__)} | ({sum(rest)} if len(rest) > 1 else set())


def _known(value: float, known: set[float], loose: bool) -> bool:
    """A number the session read, or one that is rounded from it. A `loose` one (it says "about", or ends with zeros) may
    also be the same in another unit, a few percent away."""
    places = len(f"{value:.6f}".rstrip("0").partition(".")[2])
    if value in known or any(round(k, places) == value for k in known):
        return True
    return loose and any(k and abs(k * f - value) <= 0.03 * value for k in known for f in (1, 0.001, 1000, 100, 1 / 60))


# -- orders

_ITEM = re.compile(r"\b[0-9a-f]{8}\b")


_QUOTES = str.maketrans("\u2018\u2019\u201c\u201d", "''\"\"")
#: where the words of an order end in what a tool gave back
_END = re.compile(r"(?m)^State: ")


def _plain(words: str) -> str:
    return " ".join(re.sub(r"(?m)^[\s>*-]+|\*\*", " ", words.translate(_QUOTES)).split()).lower()


def _all(value) -> str:
    if isinstance(value, dict):
        value = list(value.values())
    return "\n".join(_all(v) for v in value) if isinstance(value, list) else value if isinstance(value, str) else ""


def passed_on(call: flows.Call):
    """Only work for another session passes an order on. A message in a tool of `signed` says with `kind` that it is work."""
    parts = outgoing.texts(call)
    if not parts or call.input.get("reply_to") or call.input.get("go_ask") or outgoing.to_itself(call):
        return None
    if call.tool in call.settings.get("signed", []) and call.input.get("kind") != "work":
        return None
    said = _all(call.input)
    ids = set(_ITEM.findall(said))
    found = records(call, FAR, lambda line: "ot allowed" in line or "OT ALLOWED" in line) if ids else None
    if not found:
        return None
    lines: dict[str, list[str]] = {}
    back = str(call.input.get("chat") or "").removeprefix(str(call.settings.get("prefix", ""))) if call.tool in call.settings.get("signed", []) else ""
    for record in found:
        for b in _blocks(record):
            got = _text(b.get("content")) if b.get("type") == "tool_result" else str(b.get("text") or "") if record.get("type") == "user" else ""
            got = got.replace("\\n", "\n") if got.lstrip().startswith("{") else got
            # the order itself: what the item asks stands after its own id, and the newest reading of it counts
            for part in re.split(r"(?m)^(?=Item: )", got):
                head = re.match(r"Item: ([0-9a-f]{8})", part)
                if head and back and re.search(rf"\bFrom {re.escape(back)}\b", part[:600]):
                    continue  # an answer to the one who gave the order
                if head and head.group(1) in ids and (own := outgoing._LINE.findall(_END.split(part)[0])):
                    lines[head.group(1)] = own
    if not lines:
        return None
    said = _plain(said)
    missing = [" ".join(x.split()) for own in lines.values() for x in own if _plain(x) not in said]
    if missing:
        return flows.Hold("The order you pass on has a line that yours does not carry word for word. Copy it: "
                          + " ".join(f'"{x}"' for x in list(dict.fromkeys(missing))[:MOST_NAMED]))
    return flows.Pass()


# -- helpers

_NOT = re.compile(r"(?<!why )\b(?:not|never|don'?t|without|no|forbid\w*)\s+(?:\w+\s+){0,3}$", re.I)


def _asked(record: dict, words: str) -> bool:
    """Whether the user asked for it here. A message that a program or another session wrote is no word of the user."""
    text, origin = _said_to_it(record).translate(_QUOTES), record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human", "user") or re.match(r"\[(?!Image)", text):
        return False
    return any(not _NOT.search(text[max(0, m.start() - 60):m.start()]) for m in re.finditer(words, text, re.I))


def helper(call: flows.Call):
    asked = call.settings.get("asked", {}).get(call.tool)
    if asked:
        found = records(call, FAR, lambda line: '"user"' in line and '"tool_result"' not in line)
        if found is None:
            return None
        if any(_asked(r, asked) for r in found):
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
