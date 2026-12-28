"""Ask a program that starts Claude Code for its name, its reason and its price (a UserPromptSubmit hook).

`claude -p` in a script, a scheduled job or a trial with a hundred runs uses the same limit as the sessions a person
opens, and afterwards nobody can say who started it. With this hook such a start says so in its environment:

    CLAUDE_OPS_START_BY="nightly-summary" CLAUDE_OPS_START_WHY="the summary of the day" \\
    CLAUDE_OPS_START_PRICE="0.2 points" claude -p "..."

A start without one of the three is refused (exit 2) before its prompt reaches a model, so it uses nothing. Every
start is one line in `log`: the time, the session, the folder, the three texts and what was missing. The prompt is
never written there. A session that a person types in is not judged and not written down.

    {
      "mode": "refuse",
      "entrypoints": ["sdk-cli", "sdk-py", "sdk-ts"],
      "log": "~/.local/state/claude-ops/starts.jsonl",
      "remedy": "A sentence added to the refusal."
    }

What a start is, is read from `CLAUDE_CODE_ENTRYPOINT`, which Claude Code sets, and `entrypoints` lists the values
that are a program's. With `"mode": "count"` nothing is refused and the lines are still written, so run it that way
first. A start that leaves out the settings file (`--setting-sources`, `--bare`) runs no hook and is not seen here.

The file is `--config`, else `CLAUDE_OPS_NAMED_START_CONFIG`, else `~/.config/claude-ops/named-start.json`. With no
file nothing is written and nothing is refused.

    python3 -P -m claude_ops.hooks.named_start [--config FILE]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys

from . import ending

DEFAULT_CONFIG = "~/.config/claude-ops/named-start.json"
CONFIG_ENV = "CLAUDE_OPS_NAMED_START_CONFIG"
DEFAULT_LOG = "~/.local/state/claude-ops/starts.jsonl"
#: the values of CLAUDE_CODE_ENTRYPOINT that a program's start has
PROGRAMS = ("sdk-cli", "sdk-py", "sdk-ts")
#: what a start says about itself: the key in the log, its variable, and the words a refusal uses
SAYS = (("by", "CLAUDE_OPS_START_BY", "who starts it"), ("why", "CLAUDE_OPS_START_WHY", "why"),
        ("price", "CLAUDE_OPS_START_PRICE", "what it may cost"))
#: how much of each text the log keeps
MOST = 200


def load(path: str) -> dict | None:
    """The settings in this file, None when there are none to read."""
    try:
        with open(path) as f:
            return ending.mapping(json.load(f))
    except Exception as e:  # noqa: BLE001 - no settings, nothing judged
        ending.unread(e, path, DEFAULT_CONFIG)
        return None


def said(env) -> dict[str, str]:
    """What this start says about itself, each text on one line and cut at MOST. "" for what it leaves out."""
    return {key: " ".join(str(env.get(name) or "").split())[:MOST] for key, name, _words in SAYS}


def refusal(missing: list[str], cfg: dict) -> str:
    lacks = [(name, words) for key, name, words in SAYS if key in missing]
    why = (f"a program starts Claude Code here without saying {', '.join(words for _n, words in lacks)}. Set "
           f"{', '.join(name for name, _w in lacks)} in the environment of the start. Nothing was sent to a model.")
    more = " ".join(str(cfg.get("remedy") or "").split())
    return why + (" " + more if more else "")


@ending.ends
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path = argv[1] if argv[:1] == ["--config"] and len(argv) > 1 else os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG
    payload, cfg = json.load(sys.stdin), load(os.path.expanduser(path))
    if cfg is None or os.environ.get("CLAUDE_CODE_ENTRYPOINT") not in (cfg.get("entrypoints") or PROGRAMS):
        return 0
    says = said(os.environ)
    missing = [key for key, text in says.items() if not text]
    refused = bool(missing) and cfg.get("mode") != "count"
    line = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "session": str(payload.get("session_id") or ""), "folder": str(payload.get("cwd") or ""),
            **says, "missing": missing, "refused": refused}
    log = os.path.expanduser(str(cfg.get("log") or DEFAULT_LOG))
    try:
        os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
        with open(log, "a") as f:
            f.write(json.dumps(line) + "\n")
    except OSError as e:
        ending.fault(f"its log cannot be written - {type(e).__name__}")     # the start is judged all the same
    if refused:
        print(f"Blocked: {refusal(missing, cfg)}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
