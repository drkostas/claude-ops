"""Write a record as JSON under a length, by shortening its content rather than cutting its text.

A program that logs each run as one line of JSON often keeps the line short with a slice,
`json.dumps(record)[:4000]`. The slice cuts the text wherever the limit falls, so a long line is no longer
JSON, no program can read it back, and its end is lost. The end is usually where the reason and the error
sit, because a record is written in the order its fields were added.

`fit` returns JSON that always parses and is never longer than the limit. When the whole record is too
long, it shortens the content and tries again, a little more each time:

- every number, true, false and null is kept, so counts survive;
- a list keeps its first entries and ends with a note of how many were left out;
- a long text keeps its start and says how many characters were left out;
- the fields named in `whole` (by default "reason" and "error") keep their whole value, a list or an object
  as well as a text, at any depth (inside a list entry or a nested object too, when the entry holding them
  is kept);
- an object with more than 40 keys keeps its numbers, flags, nulls and `whole` fields and its first few other
  keys, and gains "keys_left_out", how many keys it left out;
- a record (a JSON object at the top) gains "shortened_from", the length of the full text. A record that
  already holds "shortened_from" keeps its own value, so a record shortened twice still gives the length of
  its first full text.

The `whole` fields are shortened too, in the same way, when no try that keeps them whole fits with everything
else at its shortest. That covers a `whole` field longer than the limit, and one that fits alone but not beside
the shortest form of the rest. When nothing fits, the answer is a record holding "shortened_from" alone, so the
line still parses.

    from claude_ops.json_line import fit
    print(fit({"status": "held", "files": paths, "reason": why}, 4000))

Lengths are counted in characters, as a slice counts them.
"""
from __future__ import annotations

import json

#: the fields whose text is kept whole unless nothing else fits
WHOLE = ("reason", "error")
#: the key a shortened record gains, holding the length of its full text
SHORTENED = "shortened_from"
#: how many entries a list keeps, tried in this order, longest first
ITEMS = (10, 5, 3, 1, 0)
#: how many characters a long text keeps, tried in this order, longest first
CHARS = (400, 160, 60, 20)
#: an object with more keys than this keeps its numbers, flags, nulls and whole fields, and its first entries
KEYS = 40


def _dump(value, indent, default) -> str:
    return json.dumps(value, indent=indent, default=default)


def _left_out(n: int, what: str = "more") -> str:
    return f"({n} {what} left out)"


def _shorten(value, items: int, chars: int, whole: tuple[str, ...], key: str | None = None):
    """Pure. `value` (already plain JSON data) with every list cut to `items` entries and every long text to
    `chars` characters, keeping numbers, flags, nulls and the whole value of the `whole` fields."""
    if key is not None and key in whole:
        return value
    if isinstance(value, str):
        if len(value) <= chars:
            return value
        return f"{value[:chars]}... {_left_out(len(value) - chars, 'more characters')}"
    if isinstance(value, list):
        kept = [_shorten(v, items, chars, whole) for v in value[:items]]
        rest = len(value) - len(kept)
        return kept + ([_left_out(rest, "more" if kept else "entries")] if rest else [])
    if isinstance(value, dict):
        entries = list(value.items())
        if len(entries) > KEYS:
            chosen = {k for k, v in entries if k in whole or v is None or isinstance(v, (bool, int, float))}
            chosen.update([k for k, _ in entries if k not in chosen][:items])
            out = {k: _shorten(v, items, chars, whole, k) for k, v in entries if k in chosen}
            out["keys_left_out"] = len(entries) - len(chosen)
            return out
        return {k: _shorten(v, items, chars, whole, k) for k, v in entries}
    return value


def fit(record, limit: int = 4000, *, whole: tuple[str, ...] = WHOLE, indent: int | None = None,
        default=str) -> str:
    """`record` as JSON of at most `limit` characters that always parses. Written in full when it fits, and
    otherwise with its content shortened (see the module's text). `indent` and `default` are json.dumps'
    own. A limit too small to hold even {"shortened_from": N} raises ValueError."""
    text = _dump(record, indent, default)
    if len(text) <= limit:
        return text
    plain = json.loads(text)
    tries = [(n, c, tuple(whole)) for n in ITEMS for c in CHARS] + [(0, c, ()) for c in CHARS]
    for items, chars, keep in tries:
        short = _shorten(plain, items, chars, keep)
        if isinstance(short, dict) and SHORTENED not in short:
            short = {**short, SHORTENED: len(text)}
        out = _dump(short, indent, default)
        if len(out) <= limit:
            return out
    last = _dump({SHORTENED: len(text)}, indent, default)
    if len(last) > limit:
        raise ValueError(f"a limit of {limit} characters cannot hold even {last}")
    return last
