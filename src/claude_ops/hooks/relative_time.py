"""Refuse a time word that is true only on the day it is written (a PreToolUse hook).

A note, a ticket or a commit message is read later than it is written, often days later. Words such as
"today", "yesterday", "this morning", "tonight" and "an hour ago" are true only at the moment of writing,
so a reader a week later is told the wrong day, and nothing in the text says so. "The deploy broke at 15:48
today" reads as an emergency for as long as the text exists. This hook refuses text that holds such a word
with no date in the same sentence (exit 2, with one line sent back to the model that names the word and
today's date), so the session writes the date it means.

These are left alone:

- a word with a date in the same sentence, before or after it (`today, 9 Mar`, `yesterday (2026-03-08)`,
  `on Mar 9, this morning`), since the reader can then tell which day it was;
- text in code (fenced, indented or inline) and in quotes, which is usually a log line, a name or a
  message quoted as it was written;
- a placeholder in braces (`{today}`), which a tool fills in when it stores the text, and any string in
  `placeholders` within the same sentence, which counts as a date for that reason;
- a word inside a longer name (`run_today`, `todays_count`);
- what an `allow` pattern matches.

A sentence ends at `.`, `!`, `?` or `;` followed by a space, and at the end of a line, so a date in the
next sentence does not date this one.

What it reads, from a JSON file. `tools`, `commands`, `messages`, `files` and `allow` mean what they mean
for clock-ahead, and the texts are read the same way:

    {
      "tools": {"mcp__notes__add": ["text", "subject"]},
      "commands": [{"program": "notes.sh", "flags": ["--text"]}],
      "messages": true,
      "files": ["~/notes/*.md"],
      "words": ["today", "yesterday", "this morning"],
      "ago": true,
      "placeholders": ["{today}", "{when}"],
      "remedy": "Or write {today} or {when}, which the notes tool fills in from the clock.",
      "allow": ["\\\\bthe today view\\\\b"]
    }

`words` lists the words and phrases judged (DEFAULT_WORDS when it is missing). With `ago` (true unless
set false) an amount of time followed by "ago" is judged too ("an hour ago", "3 days ago", "5m ago").
`placeholders` are strings that count as a date in their sentence. `remedy` is a sentence added to the
refusal, for the way a setup prefers dates to be written.

With `--stamp` the hook does not refuse a call whose words all stand in a field that `stamp_fields` names for that
tool (`{"mcp__notes__add": ["text"]}`, the body of a note, and not a subject with a length limit). It adds one line at
the end of each such field that says on which day it was written, `(Written on 9 Mar 2026.)`, through an
`updatedInput`, and tells the session so. That line is true whatever the sentence means, so nothing in the text has to
be understood or changed. It is never done in a shell command or a file, and it gives no permission decision. Any
other call is refused as without the flag, and a text that holds such a line already is judged like any other.

The file is `--config`, else `CLAUDE_OPS_RELATIVE_TIME_CONFIG`, else `~/.config/claude-ops/relative-time.json`.
With no file nothing is read and nothing is refused. On anything unexpected the call goes through: a
broken hook must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`).

    claude-ops hook relative-time          # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.relative_time [--config FILE] [--stamp]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

from . import clock_ahead, commandline, ending

DEFAULT_CONFIG = "~/.config/claude-ops/relative-time.json"
CONFIG_ENV = "CLAUDE_OPS_RELATIVE_TIME_CONFIG"
DEFAULT_WORDS = ("today", "tonight", "yesterday", "tomorrow", "this morning", "this afternoon",
                 "this evening", "last night", "this week", "last week", "next week")

#: an amount of time and then "ago": "an hour ago", "a few minutes ago", "3 days ago", "5m ago"
_AGO = re.compile(r"(?<![\w-])(?:(?:an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|several|"
                  r"some|\d+(?:\.\d+)?)\s*)?(?:(?:few|couple\s+of)\s+)?(?:secs?|seconds?|m|mins?|minutes?|h|hrs?|"
                  r"hours?|d|days?|wks?|weeks?|months?)\s+ago\b", re.I)
#: a placeholder a tool fills in when it stores the text, never a word to judge
_PLACEHOLDER = re.compile(r"\{\w+\}")
_SENTENCE_END = re.compile(r"[.!?;](?=\s)|\n")
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
#: a date written out: 2026-03-09, 9 Mar, 9 March 2026, Mar 9
DATE = re.compile(rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b\d{{1,2}}\s+{_MONTH}\b\.?|\b{_MONTH}\.?\s+\d{{1,2}}\b", re.I)



class Config:
    def __init__(self, data: dict | None = None):
        d = data if isinstance(data, dict) else {}
        # the texts are read exactly as clock-ahead reads them, from the same keys
        base = clock_ahead.Config(d)
        self.tools, self.commands, self.messages, self.files = base.tools, base.commands, base.messages, base.files
        self.allow = base.allow
        self.words = [str(w).strip() for w in (d["words"] if "words" in d else DEFAULT_WORDS) if str(w).strip()]
        self.ago = bool(d.get("ago", True))
        self.placeholders = [str(p) for p in d.get("placeholders") or [] if str(p)]
        self.stamp_fields = {str(tool): [str(f) for f in fields or []]
                             for tool, fields in (d.get("stamp_fields") or {}).items()}
        self.remedy = str(d.get("remedy") or "").strip()
        alternatives = "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in sorted(self.words, key=len, reverse=True))
        self.words_re = re.compile(rf"(?<![\w-])(?:{alternatives})(?!\w)", re.I) if alternatives else None

    @property
    def empty(self) -> bool:
        return not (self.tools or self.commands or self.messages or self.files)


def config_path(argv_path: str | None = None) -> str:
    return os.path.expanduser(argv_path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG)


def load(path: str) -> Config:
    """The configuration in this file. A missing or unreadable file reads nothing."""
    try:
        with open(path) as f:
            return Config(ending.mapping(json.load(f)))
    except Exception as e:  # noqa: BLE001 - no configuration, nothing read
        ending.unread(e, path, DEFAULT_CONFIG)
        return Config()


def _sentence(clean: str, start: int, end: int) -> tuple[int, int]:
    """Where the sentence around [start, end) begins and ends in `clean`."""
    ends = list(_SENTENCE_END.finditer(clean, 0, start))
    first = ends[-1].end() if ends else 0
    after = _SENTENCE_END.search(clean, end)
    return first, after.start() if after else len(clean)


def found(text: str, cfg: Config) -> list[str]:
    """Each relative time word in `text`, as written, that has no date in its sentence, with what is left
    alone (see the module's words) taken out first."""
    clean = _PLACEHOLDER.sub(clock_ahead._blank, clock_ahead.prose(text, cfg))
    hits = []
    for rx in (cfg.words_re, _AGO if cfg.ago else None):
        if rx is not None:
            hits += list(rx.finditer(clean))
    out = []
    for m in sorted(hits, key=lambda m: m.start()):
        first, last = _sentence(clean, m.start(), m.end())
        # the date may sit in code or in quotes beside the word ("today (`2026-03-09`)"), so it is looked for
        # in the text as written, inside the sentence the cleaned text bounds
        sentence = text[first:last]
        if DATE.search(sentence) or any(p in sentence for p in cfg.placeholders):
            continue
        out.append(" ".join(m.group(0).split()))
    return out


def check(payload: dict, cfg: Config, today: dt.date | None = None) -> str | None:
    """Why this tool call is refused, or None."""
    if cfg.empty:
        return None
    today = today or dt.date.today()
    words, sources = [], []
    for text, source in clock_ahead.sourced_texts(payload, cfg):
        got = found(text, cfg)
        words += got
        sources += [source] if got else []
    if not words:
        return None
    one = len(set(words)) == 1
    why = (commandline.named([f'"{w}"' for w in words])
           + (" is true only on the day it is written" if one else " are true only on the day they are written")
           + f", and this text is read later. Write the date {'it means' if one else 'each of them means'} (today is "
             f"{today:%a} {today.day} {today:%b %Y}), or put the word in quotes when it is quoted from somewhere.")
    if cfg.remedy:
        why += " " + cfg.remedy
    return why + commandline.read_notes(sources, payload)


def stamped(payload: dict, cfg: Config, today: dt.date | None = None) -> str | None:
    """The hook's JSON answer with the day of writing at the end of each field that needs it, or None when a word
    stands anywhere else."""
    today = today or dt.date.today()
    given, tool = payload.get("tool_input"), str(payload.get("tool_name", ""))
    if tool in ("Bash", "Write", "Edit", "MultiEdit") or not isinstance(given, dict):
        return None
    texts = {f: given[f] for f in cfg.stamp_fields.get(tool, []) if isinstance(given.get(f), str) and found(given[f], cfg)}
    if not texts or check({**payload, "tool_input": {**given, **dict.fromkeys(texts, "")}}, cfg, today) is not None:
        return None
    line = f"(Written on {today.day} {clock_ahead._MONTHS[today.month - 1].title()} {today.year}.)"
    changed = {**given, **{f: f"{text.rstrip()}\n\n{line}" for f, text in texts.items()}}
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": changed,
        "additionalContext": f"The hook added \"{line}\" at the end of {commandline.named(list(texts))}, because a word "
                             "such as today is true only on the day it is written."}})


@ending.ends
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path, stamp = None, "--stamp" in argv
    argv = [a for a in argv if a != "--stamp"]
    if argv[:1] == ["--config"] and len(argv) > 1:
        path = argv[1]
    payload, cfg = json.load(sys.stdin), load(config_path(path))
    why = check(payload, cfg)
    note = None if why else clock_ahead.say_unread(payload, cfg, "words such as today")
    if why and stamp:
        try:
            answer = stamped(payload, cfg)
        except Exception:  # noqa: BLE001 - a repair that breaks leaves the refusal as it was
            answer = None
        if answer and not ending.faulted():  # an answer beside a fault would be dropped, and the bare call would run
            print(answer)
            return 0
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    if note:
        print(note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
