"""Checks of a text before it goes out to a person or to another session, as flows of `claude_ops.hooks.flows`.

Three small functions read only the text of the call. Each one names every fault it finds in one answer, so the sender
repairs the text once:

- `form`: a bare web address, a link whose words say nothing, a name for the file (an id, a commit, a path) where the
  first sentence has to explain, a row of such names in one sentence, a very long sentence, too many sentences, and the
  phrases of the settings.
- `doubt`: a hedge word ("probably", "it seems") with no word beside it about what was checked.
- `order`: work for another session that forbids something and has no line `Not allowed:`, such a line that does not
  say who can lift it, and a message that does not begin with its sender or does not point at the message it answers.

In the settings of the frame each tool names the fields whose text goes out. A field may hold a list or an object, and
then the texts under `inside` are read:

    "form": {"function": "claude_ops.hooks.outgoing:form", "tools": "send|ask", "mode": "counts",
             "settings": {"texts": {"send": ["subject", "body"], "ask": ["questions"]},
                          "inside": ["text", "title", "choices"], "opens": ["body"],
                          "most_sentences": {"send.body": 2}, "most_words": 40,
                          "phrases": [{"regex": "\\\\blol\\\\b", "say": "..."}]}}

With `only_phrases` true nothing but the phrases is looked at, so that one of them can be counted apart.

A field in `opens` holds a text with sections, and only what stands before its first `## ` heading is read. Words in
quotation marks, in code and in lines that begin with `>` are somebody's exact words, so only a bare address is looked
for in them.

`order` reads the session that sends from `call.payload["facts"]["chat"]`, with `prefix` of the settings taken off both
names. The tools in `signed` are messages with a receiver in `chat`, and those in `starts` always give work.
With `forbids` false it does not look for words that forbid, which a text can hold without giving an order.
"""
from __future__ import annotations

import re

from claude_ops.hooks import flows

INSIDE = ("text", "title", "choices")
MOST_WORDS = 40
ROW = 3
#: the letters of one text that are read, so that a strange text cannot keep a tool server busy
MOST_READ = 100_000
#: faults of one kind that are named for one text
MOST_NAMED = 5

# every part that repeats has a limit, or stops where the next candidate begins, so that no text takes long
_LINK = re.compile(r"!?\[([^\[\]\n]{0,300})\]\(((?:[^()\[\s]|\[\w{0,30}\]){0,2000}(?:\([^()\[\s]{0,200}\)[^()\[\s]{0,300})?)[^)\[\n]{0,200}\)")
_URL = re.compile(r"\bhttps?://[^\s)\]>\"'`]{1,2000}|\bwww\.[^\s)\]>\"'`]{3,300}"
                  r"|(?<![\w@/.-])(?:[\w-]{1,60}\.){1,5}(?:com|org|net|dev|io|eu|app)/[^\s)\]>\"'`]{1,300}", re.I)
#: words of a link that do not say what opens
_EMPTY = re.compile(r"\W*(?:(?:click |see |open )?(?:here|this|link|this link|the link|this page))?\W*", re.I)
_CODE = re.compile(r"^ {0,3}(```|~~~).*?^ {0,3}\1[^\n]*$|`[^`\n]*`", re.S | re.M)
_SAID = re.compile(r"^[ \t]*>[^\n]*$|\"[^\"\n]+\"|\u201c[^\u201c\u201d\n]{1,2000}\u201d", re.M)
#: the marks around a hidden note, and the name in front of it. The words in it are read
_NOTE = re.compile(r"<!--\s{0,5}(?:\w{1,30}:)?|-->")
#: what names a thing only for the one who made it
_NAME = re.compile(r"(?<![\w/#.-])(?:#\d{2,}"
                   r"|(?i:commit )[0-9a-f]{7,40}(?![\w-])"
                   r"|(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![\w-])"
                   r"|(?:~|\.{1,2})?/[\w.@+-]+(?:/[\w.@+-]+)+"
                   r"|(?:[\w.-]{1,60}/){0,8}[\w-]+\.(?:py|sh|sql|json|jsonl|md|toml|ya?ml|tsx?|css)\b)")
#: a full stop inside these ends no sentence
_SHORT = re.compile(r"\b(?:e\.g|i\.e|etc|Mr|Mrs|Ms|Dr|St|No|vs|approx|a\.m|p\.m)\.|(?-i:\b(?:[A-Z]\.)+(?=\s+[A-Z]))", re.I)
_END = re.compile(r"(?<=[.!?])[\"')\]*_]*\s+(?=[^a-z\s])|\n[ \t]*\n|\n(?=[ \t]*(?:[-*]|\d+[.)])\s)")

_HEDGE = re.compile(
    r"\b(?:(?<!\byou )might|probably|presumably|apparently|supposedly|seems?|seemingly|appears? to|most likely|(?:is|are|was|were) likely"
    r"|I (?:think|believe|assume|suspect|guess|expect(?! you\b))|I(?:'d| would) guess|it(?:'s| is) possible that|in theory"
    r"|if I (?:recall|remember)(?: correctly)?|afaik|afaict)\b", re.I)
#: "you may" gives leave, "how large it may be" is a limit and "May 5" is a month, so only these forms count
_MAY = re.compile(r"(?<!\byou )(?<!\bI )(?<!\bwe )(?<!\bnobody )(?<!\bone )\bmay (?:have|not have|already|still)\b", re.I)
#: what would happen in a case is a risk and no claim about what is true now
_IF = re.compile(r"\b(?:if|unless|whether|in case)\b", re.I)
_CHECKED = re.compile(
    r"\b(?:(?:have |has |had )?(?:not |never )?(?:checked|looked|read|measured|tried|tested|verified|searched|asked|seen|counted)"
    r"|(?:did|do|does|could|can|cannot|can't|couldn't|didn't)(?: not)? (?:\w+ )?(?:check|look|read|measure|try|test|verify|search|ask|see|find|know|tell)"
    r"|unknown|unchecked|no (?:record|answer|reading) )\b", re.I)

_FORBIDS = re.compile(
    r"(?:^|[.:;!?]\s{1,5}|,\s(?:but |and )?|\n[ \t]*(?:[-*]|\d+[.)])?[ \t]*)(?:please )?"
    r"(?:(?:do not|don't|never)\b(?! (?:worry|mind|hesitate|know|see|have|need)\b)|you (?:may|must) not\b|must not\b|only [^.\n]{1,40}? may\b)", re.I)
_LINE = re.compile(r"^[ \t>*-]*not allowed\b[^\n]*", re.I | re.M)
_LIFTS = re.compile(r"\b(?:can|may) lift (?!\d)|\blifts (?:it|that|this|them)\b|\blifted (?:only )?by\b", re.I)
_ABOUT = re.compile(r"\A[^\n]{0,80}?\babout (?:your )?item ([0-9a-f]{8})\b", re.I)


def _strings(value, inside) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v, inside)]
    if isinstance(value, dict):
        return [s for k in inside if k in value for s in _strings(value[k], inside)]
    return []


def _cut(text: str) -> str:
    """The part of a very long text that is read. It ends at a word, so no address is cut in two."""
    if len(text) <= MOST_READ:
        return text
    return re.split(r"\s(?=\S*\Z)", text[:MOST_READ])[0]


def texts(call: flows.Call) -> list[tuple[str, str, str]]:
    """(field, where, text) of everything in this call that goes out, in the order of the settings. `where` is the field,
    with a number when the field is a list of several objects."""
    found = []
    for field in call.settings.get("texts", {}).get(call.tool, []):
        value, inside = call.input.get(field), call.settings.get("inside", INSIDE)
        several = isinstance(value, list) and len(value) > 1 and isinstance(value[0], dict)
        for n, part in enumerate(value if several else [value], 1):
            for text in _strings(part, inside):
                text = _cut(text).replace("\u2019", "'")
                if field in call.settings.get("opens", []):
                    text = re.split(r"^## ", text, maxsplit=1, flags=re.M)[0]
                if text.strip():
                    found.append((field, f"{field} {n}" if several else field, text))
    return found


def own(text: str) -> str:
    """The sender's own words: without code, exact words of others and the targets of links."""
    return _SAID.sub(" ", _LINK.sub(r"\1", _NOTE.sub(" ", _CODE.sub(" ", text))))


def sentences(text: str) -> list[str]:
    kept = _SHORT.sub(lambda m: m.group(0).replace(".", "\0"), text)
    return [s.replace("\0", ".").strip() for s in _END.split(kept) if s and re.search(r"\w", s)]


def _shown(words: str, most: int = 60) -> str:
    words = " ".join(words.split())
    return words if len(words) <= most else words[:most].rsplit(" ", 1)[0] + " ..."


def _answer(faults: list[str]):
    return flows.Hold(" ".join(dict.fromkeys(faults))) if faults else flows.Pass()


def _shape(call: flows.Call, name: str, field: str, text: str) -> list[str]:
    settings, faults = call.settings, []
    prose = _CODE.sub(" ", text)
    for m in list(_URL.finditer(_LINK.sub(" ", prose)))[:MOST_NAMED]:
        faults.append(f"{field} has a bare web address ({_shown(m.group(0))}). Write it as [words that say what it is](address).")
    for m in _LINK.finditer(prose):
        if not m.group(0).startswith("!") and (_EMPTY.fullmatch(m.group(1)) or _URL.fullmatch(m.group(1).strip())):
            faults.append(f'{field} has a link whose words do not say what opens ("{_shown(m.group(1))}").')
    said = sentences(own(text))
    if said and (first := _NAME.search(said[0])):
        faults.append(f"{field} begins with a name that the reader does not know ({_shown(first.group(0))}). Say first what happened "
                      "in plain words, and put the id or the path at the end.")
    for s in [s for s in said if len(_NAME.findall(s)) >= ROW][:MOST_NAMED]:
        faults.append(f'{field} has a row of ids or paths in place of an explanation ("{_shown(s)}").')
    most = int(settings.get("most_words", MOST_WORDS))
    for s in [s for s in said if len(s.split()) > most][:MOST_NAMED]:
        faults.append(f'{field} has a sentence of {len(s.split())} words ("{_shown(s)}"). One sentence holds one step, so split it.')
    limit = settings.get("most_sentences", {}).get(f"{call.tool}.{name}")
    if limit and len(said) > limit:
        faults.append(f"{field} has {len(said)} sentences and {limit} is the most. Put the rest under words that open, or on a page.")
    return faults


def form(call: flows.Call):
    parts = texts(call)
    if not parts:
        return None
    settings, faults = call.settings, []
    for name, field, text in parts:
        if not settings.get("only_phrases"):
            faults += _shape(call, name, field, text)
        for p in settings.get("phrases", []):
            for m in list(re.finditer(p["regex"], own(text)))[:MOST_NAMED]:
                faults.append(f'{field} has "{_shown(m.group(0))}". {p["say"]}')
    return _answer(faults)


def doubt(call: flows.Call):
    parts = texts(call)
    if not parts:
        return None
    faults = []
    for _name, field, text in parts:
        said, named = sentences(own(text)), 0
        for i, s in enumerate(said):
            m = _HEDGE.search(s) or _MAY.search(s)
            if m and not _IF.search(s) and not _CHECKED.search(" ".join(said[max(0, i - 1):i + 2])):
                if (named := named + 1) > MOST_NAMED:
                    break
                faults.append(f'{field} says "{_shown(s)}" ("{m.group(0)}") and does not say what was checked. Check it and write the '
                              "result, or name the check you ran and why it did not settle it.")
    return _answer(faults)


def to_itself(call: flows.Call) -> bool:
    """Whether a message of a tool in `signed` is no message to another session: it names no receiver (a report), the
    sender is the receiver (a reminder), or nobody knows who sends."""
    if call.tool not in call.settings.get("signed", []):
        return False
    prefix, facts = str(call.settings.get("prefix", "")), call.payload.get("facts")
    facts = facts if isinstance(facts, dict) else {}
    receiver, sender = (str(x or "").removeprefix(prefix) for x in (call.input.get("chat"), facts.get("chat")))
    return not receiver or receiver == sender or ("chat" in facts and not sender)


def order(call: flows.Call):
    parts = texts(call)
    given = call.input
    if not parts or not call.settings:
        return None
    signed = call.tool in call.settings.get("signed", [])
    if signed and to_itself(call):
        return None
    whole = "\n".join(t for _n, _w, t in parts)
    faults = []
    lines = _LINE.findall(whole)
    gives_work = call.tool in call.settings.get("starts", []) or (given.get("kind") == "work" and not given.get("reply_to"))
    if call.settings.get("forbids", True) and gives_work and not lines and _FORBIDS.search(own(whole)):
        faults.append('The order forbids something and has no line that begins with "Not allowed:". Write there what must not be done '
                      "and who can lift it.")
    if lines and not _LIFTS.search(whole):
        faults.append('The line "Not allowed" does not say who can lift it.')
    if signed:
        text = str(given.get("text") or "").lstrip()
        if not re.match(r"\[?from\b", text, re.I):
            faults.append('A message to another session begins with "From <your name>:".')
        if (m := _ABOUT.search(text)) and not given.get("reply_to"):
            faults.append(f"The text answers item {m.group(1)}, so give reply_to={m.group(1)} as well.")
        if bool(given.get("subject")) != bool(given.get("kind")):
            faults.append("Give subject and kind together.")
    return _answer(faults)
