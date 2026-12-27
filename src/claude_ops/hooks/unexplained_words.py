"""Ask for a project's own word to be explained in a message to a person (a PreToolUse hook).

A project builds up words of its own, and a session that works in it all day uses them as if every reader
knew them. The person who gets the message, on a phone or in an email, has nothing around it that says what
they mean. This hook reads the text a configured tool or command sends to a person. When the text holds a
word of the configured glossary and nowhere explains it, the call is refused (exit 2) with the word and its
plain meaning, so the sender writes the plain thing or explains the word and sends again.

A word counts as explained when one of its uses in the same message says what it is:

- brackets, a dash or a comma with "which", "that is", "meaning", "or" or an article right after it
  (`the relay (the program that passes calls on)`, `the relay, which passes calls on`);
- "is", "are" or "means" with an article or "what" right after it (`a relay is a program that ...`), or a
  colon (`Relay: a program that ...`);
- the word itself in brackets, after the plain words (`the program that passes calls on (the relay)`);
- a phrase of the word's `explained_by` anywhere in the message.

A word in code, in a path, an address or a longer name (`relay.py`, `relay-2`), and what an `allow` pattern
matches are left alone. Quotes are read, since a person reads them too.

    {
      "tools": {"mcp__messages__send": ["subject", "text"]},
      "commands": [{"program": "send.sh", "flags": ["--text"]}],
      "glossary": {
        "relay": "the program that passes calls on",
        "canary": {"meaning": "the one server that gets a change first", "forms": ["canaries"],
                   "explained_by": ["first server"]}
      },
      "mode": "refuse",
      "remedy": "A sentence added to the refusal.",
      "allow": []
    }

`tools`, `commands` and `allow` are read as `clock-ahead` reads them. A `program` may name a subcommand
(`send.sh tell`), and then only those calls are read. With `"mode": "count"` nothing is
refused. Each message that would have been is one line in `log` (default
`~/.local/state/claude-ops/unexplained-words.jsonl`): the time, the tool and the glossary words, never the
text. Run it that way first, to see how often it would refuse.

The file is `--config`, else `CLAUDE_OPS_UNEXPLAINED_WORDS_CONFIG`, else
`~/.config/claude-ops/unexplained-words.json`. With no file nothing is read and nothing is refused.

    claude-ops hook unexplained-words    # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.unexplained_words [--config FILE]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

from . import clock_ahead, ending

DEFAULT_CONFIG = "~/.config/claude-ops/unexplained-words.json"
CONFIG_ENV = "CLAUDE_OPS_UNEXPLAINED_WORDS_CONFIG"
DEFAULT_LOG = "~/.local/state/claude-ops/unexplained-words.jsonl"
#: how many words one refusal names
NAMED = 4

_CODE = re.compile(r"^\s{0,3}(```|~~~).*?^\s{0,3}\1[^\n]*$|`[^`\n]*`", re.S | re.M)
_ARTICLE = r"(?:an?|the|one|what|where|when|how|your|our|my|its?)\b"
#: what follows a word that the sentence goes on to explain
_AFTER = re.compile(rf"[\"'”*_]*(?:\s*\((?!\w{{0,2}}\))|\s*:\s+{_ARTICLE}|\s+[-\u2013\u2014]\s+{_ARTICLE}"
                    rf"|,\s+(?:which|that is|i\.e\.|meaning|or|in other words)\b|,\s+{_ARTICLE}"
                    rf"|\s+(?:is|are|was|were|means|mean)\s+(?:just |only |simply )?{_ARTICLE}|\s+means?\b)", re.I)
#: brackets that hold the word alone, or with an article: the plain words came first
_BRACKET_OPEN = re.compile(r"\((?:(?:called|named|so-called|our|the|an?)\s+){0,2}[\"'“*_]*$", re.I)


class Word:
    def __init__(self, name: str, data):
        d = data if isinstance(data, dict) else {"meaning": data}
        self.name, self.meaning = name, str(d.get("meaning") or "").strip()
        forms = [name, *(str(f) for f in d.get("forms") or [])]
        alternatives = "|".join(re.escape(f).replace(r"\ ", r"\s+") for f in sorted(forms, key=len, reverse=True))
        # never inside a path, an address, a file name or a longer name. A dot ends a sentence, so only one with
        # a letter after it makes a longer name
        self.rx = re.compile(rf"(?<![\w/.@#-])(?:{alternatives})(?![\w/@-]|\.\w)", re.I)
        self.explained_by = [str(p).lower() for p in d.get("explained_by") or [] if str(p).strip()]


class Config:
    def __init__(self, data: dict | None = None):
        d = data if isinstance(data, dict) else {}
        # the calls are read as clock-ahead reads them. A commit message and a file are no message to a person
        self.base = clock_ahead.Config({k: d[k] for k in ("tools", "commands", "allow") if k in d})
        self.words = [Word(str(k), v) for k, v in (d.get("glossary") or {}).items() if str(k).strip()]
        self.counting = str(d.get("mode") or "refuse") == "count"
        self.log = os.path.expanduser(str(d.get("log") or DEFAULT_LOG))
        self.remedy = str(d.get("remedy") or "").strip()

    @property
    def empty(self) -> bool:
        return self.base.empty or not self.words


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


def _explained(clean: str, m: re.Match) -> bool:
    if _AFTER.match(clean, m.end()):
        return True
    return bool(_BRACKET_OPEN.search(clean, max(0, m.start() - 30), m.start())) and clean[m.end():m.end() + 3].lstrip("\"'”*_")[:1] == ")"


def found(text: str, cfg: Config) -> list[Word]:
    """The glossary words that `text` uses and nowhere explains, in the order they first appear."""
    clean = _CODE.sub(clock_ahead._blank, text)
    for a in cfg.base.allow:
        clean = a.sub(clock_ahead._blank, clean)
    low, out = clean.lower(), []
    for word in cfg.words:
        uses = list(word.rx.finditer(clean))
        if uses and not any(p in low for p in word.explained_by) and not any(_explained(clean, m) for m in uses):
            out.append((uses[0].start(), word))
    return [w for _at, w in sorted(out, key=lambda x: x[0])]


def unexplained(payload: dict, cfg: Config) -> list[Word]:
    """The same for a whole call: its texts are one message, so a word explained in one is explained in all."""
    if cfg.empty:
        return []
    return found("\n\n".join(clock_ahead.texts(payload, cfg.base)), cfg)


def refusal(words: list[Word], cfg: Config) -> str:
    said = [f'"{w.name}"' + (f" ({w.meaning})" if w.meaning else "") for w in words[:NAMED]]
    more = f", and {len(words) - NAMED} more" if len(words) > NAMED else ""
    why = (f"the person who reads this may not know {', '.join(said)}{more}, and the message does not say what "
           f"{'it is' if len(words) == 1 else 'they are'}. Write the plain thing, or explain the word where it "
           "first stands, for example in brackets after it.")
    return why + (" " + cfg.remedy if cfg.remedy else "")


def count(payload: dict, words: list[Word], cfg: Config) -> None:
    """One line in the log: the time, the tool and the glossary words, never the text."""
    line = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "tool": str(payload.get("tool_name", "")), "words": [w.name for w in words]}
    os.makedirs(os.path.dirname(cfg.log) or ".", exist_ok=True)
    with open(cfg.log, "a") as f:
        f.write(json.dumps(line) + "\n")


@ending.ends
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path = argv[1] if argv[:1] == ["--config"] and len(argv) > 1 else None
    payload, cfg = json.load(sys.stdin), load(config_path(path))
    words = unexplained(payload, cfg)
    if not words:
        return 0
    if cfg.counting:
        count(payload, words, cfg)
        return 0
    print(f"Blocked: {refusal(words, cfg)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
