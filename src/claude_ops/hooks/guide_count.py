r"""Count how often a session acts without having been shown the whole guide for that act (a PreToolUse hook).

A guide is a file that a session must have read before a certain kind of act. This hook only looks and counts. It
never refuses a call, never changes one and prints nothing, so its numbers show what a check that holds such acts
would do before anybody switches one on.

The settings are those of `claude_ops.hooks.rule_moments`. Each moment names a kind of act and its guides, and the
rules file maps each guide to its file:

    {"rules": "guides.json",
     "moments": [{"name": "chart", "bare": "\\bmake chart\\b", "unless": {"command": "--dry-run"}, "rules": ["charts"]}]}

    {"charts": {"file": "charts.md"}}

    python3 -P -m claude_ops.hooks.guide_count --config FILE

Without `--config` the settings are ~/.config/claude-ops/guide-count.json, and when that file does not exist the hook
does nothing. A call that belongs to no moment costs the matching and nothing else. For every other call the hook adds
a line for each guide to `guide-count.jsonl`, in the folder of `guide_files` (`CLAUDE_OPS_GUIDE_FILES` or
`~/.local/state/claude-ops/guide-files`). A line holds the time (`at`), the `name` of the session, the `moment`, the
`guide`, its `state` with the lines `shown` and `needed` (`claude_ops.hooks.guide_shown`), whether a check `would` let
the act `run` or `hold` it, and `why`:

- `whole`, the session was shown the whole guide
- `row`, the last act of this kind is at most 15 minutes old
- `unknown`, the conversation or the guide cannot be read, reading took too long, or nobody can tell whether there was
  an act of this kind just before, and `reason` says which
- `missing`, the guide was not shown whole, and this is the only one that would hold the act

It also holds whether a `helper` acts, the tokens of the newest `prompt`, and how long the look took in `ms`. A name
or a prompt that is not known is left out. The command, its paths and the text of the conversation are never written.

    python3 -P -m claude_ops.hooks.guide_count --try JSON --config FILE
    python3 -P -m claude_ops.hooks.guide_count --check --config FILE
    python3 -P -m claude_ops.hooks.guide_count --sum [--since ISO]

`--try JSON` prints the lines a call would add. `--check` prints what is wrong in the settings and returns 1 when there
is something. `--sum` prints a table of the guides and the number of acts that would be held in each session. An act
with two guides counts once there. `unknown` in the table counts the state, and `slow` says how many of these took too
long. `unsure` counts the guides that were not whole where nobody can tell whether there was an act just before.
"""
from __future__ import annotations

import json
import os
import sys

from . import ending, rule_moments

#: the settings file when no --config is given
DEFAULT = "~/.config/claude-ops/guide-count.json"
#: the options that a person or a script gives, and never a hook
BY_HAND = ("--try", "--check", "--sum")
LOG = "guide-count.jsonl"
#: the log is cut at this size, and the newer part is kept beside it
LOG_MAX = 8 * 2**20
LOG_KEEP = 4 * 2**20


def _files(rules: rule_moments.Rules, moment: dict) -> dict[str, str]:
    """The file of each guide of this moment."""
    out = {}
    for name in moment.get("rules", []):
        given = rules.texts.get(name)
        if isinstance(given, dict):
            out[name] = os.path.normpath(os.path.join(rules.folder, os.path.expanduser(given["file"])))
        else:
            ending.fault("a guide of a moment has no file")
    return out


def _lines(rules: rule_moments.Rules, payload: dict) -> list[dict]:
    """What is counted for this call, one line for each guide of each moment it belongs to."""
    moments = rule_moments.belongs(rules, payload)
    if not moments:
        return []
    # the hook runs before every call and most calls belong to no moment, so the reader is imported only here
    import time
    from datetime import datetime, timezone

    from . import guide_shown, rule_given

    path = str(payload.get("transcript_path") or "")
    # a pipe is left alone, since opening it would wait for a writer
    name = rule_given._short_name(payload) if os.path.isfile(path) else None
    out = []
    # all lines of one act carry the same time, which is how --sum knows them as one act
    at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    until = time.monotonic() + guide_shown.LIMIT        # for the whole call, however many moments it belongs to
    for moment in moments:
        only = rules._replace(moments=[moment])

        def same(tool: str, given: dict, cwd: str, only=only) -> bool:
            return bool(rule_moments.belongs(only, {"tool_name": tool, "tool_input": given, "cwd": cwd}))

        began = time.monotonic()
        got = guide_shown.look(payload, _files(rules, moment), same=same, until=until)
        ms = round((time.monotonic() - began) * 1000)
        for guide, seen in got.guides.items():
            reason = seen.reason
            if seen.state in ("whole", "unknown"):
                would, why = "run", seen.state
            elif got.last is not None:
                would, why = "run", "row"
            elif got.last_unknown:
                would, why, reason = "run", "unknown", got.last_unknown
            else:
                would, why = "hold", "missing"
            out.append({"at": at}
                       | ({"name": name} if name else {})
                       | {"moment": moment["name"], "guide": guide, "state": seen.state, "shown": seen.shown,
                          "needed": seen.needed, "would": would, "why": why, "helper": bool(payload.get("agent_id"))}
                       | ({"reason": reason} if why == "unknown" else {})
                       | ({"prompt": got.prompt} if got.prompt is not None else {})
                       | {"ms": ms})
    return out


def _log():
    from . import guide_files

    return guide_files.notes("x").with_name(LOG)


def _write(lines: list[dict]) -> None:
    from claude_ops import log_cap

    path = _log()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        # in one write, so that calls at the same time never mix their lines
        os.write(fd, "".join(json.dumps(line) + "\n" for line in lines).encode())
    finally:
        os.close(fd)
    log_cap.cap(path, max_bytes=LOG_MAX, keep_bytes=LOG_KEEP)


def _sum(since: str | None) -> int:
    from datetime import datetime

    def when(text: str) -> datetime:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()

    try:
        start = when(since) if since else None
    except ValueError:
        print("--since needs a time such as 2030-01-31T08:00:00+00:00.", file=sys.stderr)
        return 1
    guides: dict[str, dict] = {}
    acts: dict[tuple, bool] = {}        # each act of each session, and whether it would be held
    path = _log()
    for part in (path.with_name(LOG + ".1"), path):
        try:
            raws = part.read_bytes().split(b"\n")
        except FileNotFoundError:
            continue
        for raw in raws:
            try:
                rec = json.loads(raw)
                if start and when(rec["at"]) < start:
                    continue
                guide, state, held, row, ms = rec["guide"], rec["state"], rec["would"] == "hold", rec["why"] == "row", rec["ms"]
                sums = guides.setdefault(guide, dict.fromkeys(
                    ("acts", "whole", "part", "none", "unknown", "slow", "held", "rows", "unsure", "slowest_ms"), 0))
                sums["slowest_ms"] = max(sums["slowest_ms"], ms)
                sums[state] += 1
            except (ValueError, KeyError, TypeError, AttributeError):
                continue        # a line that was cut or changed by hand
            sums["acts"] += 1
            sums["slow"] += state == "unknown" and rec.get("reason") == "slow"
            sums["held"] += held
            sums["rows"] += row
            sums["unsure"] += rec["why"] == "unknown" and state != "unknown"
            session = str(rec.get("name") or "(no name)")
            act = (session, str(rec["at"]), rec.get("helper") is True)
            acts[act] = acts.get(act, False) or held
    if not guides:
        print("Nothing was counted.")
        return 0
    _table([["guide", *next(iter(guides.values()))], *([g, *s.values()] for g, s in sorted(guides.items()))])
    print()
    sessions: dict[str, int] = {}
    for (session, *_), held in acts.items():
        sessions[session] = sessions.get(session, 0) + held
    _table([["session", "held"], *sorted(sessions.items(), key=lambda s: (-s[1], s[0]))])
    return 0


def _table(rows: list) -> None:
    rows = [[str(cell) for cell in row] for row in rows]
    wide = [max(map(len, column)) for column in zip(*rows)]
    for first, *rest in rows:
        print("  ".join([first.ljust(wide[0]), *(cell.rjust(w) for cell, w in zip(rest, wide[1:]))]))


def _check(rules: rule_moments.Rules) -> int:
    problems = rule_moments.faults(rules)
    problems += [f"the guide {name} is not given as a file" for name, given in rules.texts.items() if not isinstance(given, dict)]
    print("\n".join(problems) or "All guides are in order.")
    return 1 if problems else 0


def _by_hand(a) -> int:
    if a.sum:
        return _sum(a.since)
    payload = None
    if a.trial is not None:
        try:
            payload = json.loads(a.trial)
        except ValueError:
            pass
        if not isinstance(payload, dict):
            print("--try needs the JSON of a call, as an object.", file=sys.stderr)
            return 1
    try:
        rules = rule_moments.read(a.config or DEFAULT)
    except rule_moments.Unreadable as e:
        print(f"{e.path} cannot be read: {e.why}.", file=sys.stderr)
        return 1
    if payload is None:
        return _check(rules)
    lines = _lines(rules, payload)
    print("\n".join(map(json.dumps, lines)) or "The call belongs to no moment.")
    return 0


def _options(words: list[str]):
    import argparse

    ap = argparse.ArgumentParser(prog="guide_count", allow_abbrev=False, description="Count the acts whose guide was not shown whole.")
    ap.add_argument("--config", help=f"the settings file (default: {DEFAULT})")
    ap.add_argument("--try", dest="trial", metavar="JSON", help="the JSON of a call: print the lines it would add")
    ap.add_argument("--check", action="store_true", help="print what is wrong in the settings, and return 1 when there is something")
    ap.add_argument("--sum", action="store_true", help="print what was counted for each guide and each session")
    ap.add_argument("--since", metavar="ISO", help="with --sum, leave out what came before this time")
    return ap.parse_args(words)


@ending.ends(by_hand=BY_HAND)
def main(argv: list[str] | None = None) -> int:
    words = sys.argv[1:] if argv is None else argv
    if len(words) == 2 and words[0] == "--config":
        config = words[1]           # without a parser, because building one costs milliseconds before every call
    else:
        import contextlib
        import io

        # a person or a script gets the parser's text, and a hook prints nothing
        by_hand = any(w in BY_HAND for w in words) or sys.stdin is not None and sys.stdin.isatty()
        try:
            with contextlib.nullcontext() if by_hand else contextlib.redirect_stderr(io.StringIO()):
                a = _options(words)
        except SystemExit as e:
            if not e.code:
                raise           # --help
            # the parser ends with 2, which Claude Code reads as a refusal of the call
            ending.fault("its options cannot be read")
            return 0
        if a.trial is not None or a.check or a.sum:
            return _by_hand(a)
        config = a.config
    payload = json.load(sys.stdin)
    if payload.get("hook_event_name", "PreToolUse") != "PreToolUse":
        return 0
    try:
        rules = rule_moments.read(config or DEFAULT)
    except rule_moments.Unreadable as e:
        if config or e.why != "FileNotFoundError" or os.path.exists(os.path.expanduser(DEFAULT)):
            ending.fault(f"its settings cannot be read - {e.why}")
        return 0
    lines = _lines(rules, payload)
    if lines:
        _write(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
