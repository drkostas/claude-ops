"""What an old tool answer said that a new, shorter one no longer says.

    used = set()
    for old, new in situations:
        assert missing(old, new, dropped, reworded, used) == []
    assert unused(used, dropped, reworded) == []

Two JSON objects or lists are compared by field path: "a.b" is a key, "a[]" an item of the list "a",
and a key holding a dot or a bracket is written ["a.b"]. Each old value must be at the same path in
new; new may hold more. A list may be reordered: every old item needs a new item of its own that
holds all of it, so two equal old items need two. Anything else is compared as text, and so is each
string inside JSON: every old sentence must be a whole sentence of new, whatever its order or number
of repeats. A sentence ends at a line break, or at a "." or "!" when a blank and a capital letter
follow. It goes on after a number, a single letter or a common abbreviation ("1. Stop", "No. A5",
"e.g. Linux") and after a "?", so that a number keeps its step and a question its answer. Only
an abbreviation that is not in the list `_SHORT` still ends one before a capital letter. Runs of blanks and a final period do not
count, but a period that is an argument or ends a path ("git add .", "build/.") does.

Order is not compared, and in text neither is the number of repeats. So three losses are not seen: a
line that moved under another heading, a pair [5, 10] that became [10, 5], and a repeated line of
text that is there only once in new.

`dropped` is {path: why it may go}; a path also covers everything under it. `reworded` is
{old sentence with {name} places: new sentence}; both have the same names, and each must stand in the
new one with the same value. A dropped path may also stay with another value.
"""

from __future__ import annotations

import functools
import json
import re
from decimal import Decimal

_END = re.compile(r"(?<=[.!])\s+(?=[\"'`(\[*]*(\w))")
# a word whose period does not end a sentence: a number, single letters, an abbreviation
_SHORT = re.compile(r"""["'`(\[*]*(?:[\d.]+|(?:[^\W\d_]\.)+|(?:no|nos|vs|dr|mr|mrs|ms|prof|st|jr|sr|etc|cf|al|approx|ca
                        |fig|eq|sec|ch|vol|ver|pp|max|min|inc|ltd|co|corp|dept|est|ext|ref)\.)""", re.I | re.X)
_FINAL = re.compile(r"(?<=[^\s./\\*~])\.$")
_PLACE = re.compile(r"\{([A-Za-z_]\w*)\}")
_GONE = object()


def missing(old: str, new: str, dropped=None, reworded=None, used=None) -> list[str]:
    """The problems, one line each; [] when nothing was lost.

    Give the same set as `used` to every call, then ask `unused` which entries never excused a loss.
    Raises ValueError for a template that is not one sentence or whose two sides differ in names.
    """
    rules = (dropped or {}, [_rule(a, b) for a, b in (reworded or {}).items()])
    trees = _json(old), _json(new)
    if _GONE in trees:
        found, marks = _text(old, new, "", rules)
    else:
        found, marks = _walk(*trees, "", rules)
    if used is not None:
        used |= marks
    return found


def unused(used, dropped=None, reworded=None) -> list[str]:
    """The entries of `dropped` and `reworded` that no call of `missing` with this `used` needed."""
    return ([f"unused dropped entry: {p}" for p in dropped or {} if ("dropped", p) not in used]
            + [f"unused reworded entry: {t}" for t in reworded or {} if ("reworded", t) not in used])


def _pairs(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key twice")  # parsing would hide the first value: compare as text
    return found


def _json(text):
    try:
        value = json.loads(text, parse_float=Decimal, object_pairs_hook=_pairs)
    except ValueError:
        return _GONE
    return value if isinstance(value, (dict, list)) else _GONE


def _sentences(text):
    out = []
    for line in text.split("\n"):
        start = 0
        for end in _END.finditer(line):
            if end[1].isupper() and not _SHORT.fullmatch(line[start:end.start()].split()[-1]):
                out.append(line[start:end.start()])
                start = end.end()
        out.append(line[start:])
    return [s for s in (_FINAL.sub("", " ".join(part.split())) for part in out) if s]


def _pattern(template, values):
    """A regex for a whole sentence; a name in `values` stands for exactly that text."""
    seen, parts = set(), []
    for i, part in enumerate(_PLACE.split(template)):
        if i % 2 == 0:
            parts.append(re.escape(part))
        elif part in values:
            parts.append(re.escape(values[part]))
        elif part in seen:
            parts.append(f"(?P={part})")
        else:
            seen.add(part)
            parts.append(f"(?P<{part}>.+?)")
    return re.compile("".join(parts))


def _rule(old, new):
    before, after = _sentences(old), _sentences(new)
    if len(before) != 1 or len(after) != 1:
        raise ValueError(f"a reworded template is one sentence: {old!r} -> {new!r}")
    odd = set(_PLACE.findall(before[0])) ^ set(_PLACE.findall(after[0]))
    if odd:  # a name only in the new one would match any text
        raise ValueError(f"only one side of the template has {sorted(odd)}: {old!r} -> {new!r}")
    return old, _pattern(before[0], {}), after[0]


def _text(old, new, path, rules):
    found, marks = [], set()
    have = _sentences(new)
    for sentence in dict.fromkeys(_sentences(old)):
        if sentence in have:
            continue
        for key, before, after in rules[1]:
            match = before.fullmatch(sentence)
            if match:
                wanted = _pattern(after, match.groupdict())
                if any(wanted.fullmatch(s) for s in have):
                    marks.add(("reworded", key))
                    break
        else:
            found.append(f"{path + ': ' if path else ''}lost sentence {sentence!r}")
    return found, marks


def _show(value):
    if value == {} and isinstance(value, dict):
        return "{}"
    if isinstance(value, (dict, list)):
        return "a list" if isinstance(value, list) and value else "an object" if value else "[]"
    return str(value) if isinstance(value, Decimal) else json.dumps(value, ensure_ascii=False)


def _join(path, key):
    if not key or any(c in key for c in ".[]"):
        return f"{path}[{json.dumps(key, ensure_ascii=False)}]"
    return f"{path}.{key}" if path else key


def _walk(old, new, path, rules):
    """(problems, entries used) for the value at `path`."""
    found, marks = _compare(old, new, path, rules)
    if found and path in rules[0]:
        return [], {("dropped", path)}
    return found, marks


def _compare(old, new, path, rules):
    name = path or "the answer"
    if isinstance(old, dict) and old:
        there = new if isinstance(new, dict) else {}
        return _all(_walk(v, there.get(k, _GONE), _join(path, k), rules) for k, v in old.items())
    if isinstance(old, list) and old:
        return _list(old, new if isinstance(new, list) else [], path + "[]", rules)
    if new is _GONE:
        return [f"{name}: gone (was {_show(old)})"], set()
    if isinstance(old, str) and isinstance(new, str):
        if _sentences(old):
            return _text(old, new, name, rules)
        same = old == new
    elif isinstance(old, (dict, list)) or isinstance(old, bool) or old is None:
        same = type(old) is type(new) and old == new
    else:
        numbers = (int, float, Decimal)
        same = (isinstance(old, numbers) and isinstance(new, numbers) and not isinstance(new, bool)
                and (old == new or (old != old and new != new)))  # the second: NaN
    return ([] if same else [f"{name}: {_show(old)} became {_show(new)}"]), set()


def _all(results):
    found, marks = [], set()
    for f, m in results:
        found += f
        marks |= m
    return found, marks


def _list(old, new, path, rules):
    """Give every old item a new item of its own (bipartite matching, by augmenting paths)."""
    trial = functools.lru_cache(maxsize=None)(lambda i, j: _walk(old[i], new[j], path, rules))
    owner = {}  # new index -> old index

    def candidates(i):
        # the same position first, so that an unchanged list costs one comparison per item;
        # then a plain match before one that needs an entry
        if i < len(new) and trial(i, i) == ([], set()):
            yield i
        yield from sorted((j for j in range(len(new)) if not trial(i, j)[0]), key=lambda j: len(trial(i, j)[1]))

    def place(i, tried):
        for j in candidates(i):
            if j in tried:
                continue
            tried.add(j)
            if j not in owner or place(owner[j], tried):
                owner[j] = i
                return True
        return False

    left = [i for i in range(len(old)) if not place(i, set())]
    marks = set()
    for j, i in owner.items():
        marks |= trial(i, j)[1]
    found = []
    for i in left:
        if path in rules[0]:
            marks.add(("dropped", path))
            continue
        spare = [trial(i, j) for j in range(len(new)) if j not in owner]
        if spare:
            why = "; ".join(min(spare, key=lambda t: len(t[0]))[0])
        else:
            why = "; ".join(_walk(old[i], _GONE, path, rules)[0]) or "no new item is left for it"
        found.append(f"{path}: old item {i} is not in the new list ({why})")
    return found, marks
