"""Stop hook. What a session wants a person to know goes to their app, and the chat keeps one short line.

A person who follows a session from an app (a task list, a message, a page) does not read the terminal, so a long
final text reaches nobody. This hook keeps the turn going when the final text is longer than the config allows, and
tells the session to put it in the app and end with one short line. A second list of moments, printed by a command of
the setup's own, holds the turn for things that had to be written down and were not (work begun without a note, a
finished request the person was never told about).

Two guards keep it from looping. Each thing is held at most `holds` times (2 by default), then the turn may end and
`gave_up` is told. And when `available` fails, the app cannot be reached, so the text stays in the chat and nothing
is held.

It answers through `ask_what_you_need.feedback`, and fails open on anything unexpected. It reads this JSON file, from
`CLAUDE_OPS_REPLY_GATE_CONFIG` or `~/.config/claude-ops/reply-gate.json`. With no file nothing is held.

    {
      "max_chars": 200,
      "max_lines": 1,
      "holds": 2,
      "count_only": false,
      "app_tools": ["mcp__service__tell", "mcp__service__note"],
      "how": "Put it there with tell, comment, note or a page.",
      "available": ["app", "ping"],
      "moments": ["app", "missing-notes"],
      "gave_up": ["app", "report-to-a-coordinator"],
      "text_exempt": ["app", "writes-for-another-session"],
      "skip_entrypoints": ["sdk-cli", "sdk-py", "sdk-ts"]
    }

`moments` gets the session id, the time the turn began (ISO 8601) and the transcript's path as three more arguments
and prints one JSON object a line, {"key": "...", "text": "..."}: the key names the thing, so it is held at most
`holds` times however the turn's words change, and the text says what to do and why. A moment with "count": true is
only written to `holds.jsonl`, never held, so that a new one can be counted beside others that hold. All that holds a
turn is said in one list, and one turn is held at most `holds` times in all, whatever the keys. `gave_up` gets the session id, the key and the text as
three more arguments. `text_exempt` gets the session id, and when it exits 0 the length of the text is not checked,
for a session whose text is read by another session and not by a person. Every hold is a line in `holds.jsonl` beside
the counts (time, session, key, which hold), so that a setup can count what the hook costs it. A headless session (`claude -p`, the SDKs) is never held, because its final text is the answer a
program reads.

With `count_only` true nothing is held. Every hold that would have happened is still a line in `holds.jsonl`, marked
`"counted": true`, so that a setup can see what the hook would cost before it switches it on.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from ..transcript import ended_turn, is_tool_result

DEFAULT_CONFIG = "~/.config/claude-ops/reply-gate.json"
CONFIG_ENV = "CLAUDE_OPS_REPLY_GATE_CONFIG"
COMMAND_TIMEOUT_S = 8
HEADLESS = ("sdk-cli", "sdk-py", "sdk-ts")
#: how long the count of a held thing is kept
KEEP_S = 7 * 24 * 3600
_LINK = re.compile(r"\[([^\]]*)\]\([^)\s]*\)")


class Config:
    def __init__(self, data: dict):
        def words(key: str) -> tuple[str, ...]:
            v = data.get(key) or ()
            return tuple(str(x) for x in v) if isinstance(v, (list, tuple)) else ()

        def number(key: str, default: int) -> int:
            v = data.get(key)
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else default

        self.max_chars = number("max_chars", 200)
        self.max_lines = number("max_lines", 1)
        self.holds = number("holds", 2)
        self.app_tools = words("app_tools")
        self.how = str(data.get("how") or "")
        self.available = words("available")
        self.moments = words("moments")
        self.gave_up = words("gave_up")
        self.count_only = data.get("count_only") is True
        self.text_exempt = words("text_exempt")
        self.skip_entrypoints = words("skip_entrypoints") or HEADLESS


def load(path: str | None = None) -> Config | None:
    path = os.path.expanduser(path or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return Config(data) if isinstance(data, dict) else None


def state_folder() -> Path:
    return Path(os.environ.get("CLAUDE_OPS_REPLY_STATE") or Path.home() / ".local" / "state" / "claude-ops" / "reply-gate")


def _counts(session: str, folder: Path) -> tuple[Path, dict] | None:
    """The file and the counts of `session`, or None when there is no place to count (then nothing may be held)."""
    if not session or "/" in session or session.startswith("."):
        return None
    path = folder / f"{session}.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    now = time.time()
    return path, {k: v for k, v in data.items() if isinstance(v, list) and len(v) == 2 and now - v[1] < KEEP_S}


def _save(path: Path, counts: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(counts))
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def _run(argv: tuple[str, ...], *more: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run([*(os.path.expanduser(a) for a in argv), *more], capture_output=True, text=True,
                              timeout=COMMAND_TIMEOUT_S, check=False, stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def app_answers(cfg: Config) -> bool:
    if not cfg.available:
        return True
    done = _run(cfg.available)
    return done is not None and done.returncode == 0


def _turn_start(records: list[dict]) -> int:
    for i in range(len(records) - 1, -1, -1):
        if records[i].get("type") == "user" and not is_tool_result(records[i]):
            return i
    return 0


def read_turn(records: list[dict], app_tools: tuple[str, ...]) -> tuple[str, bool]:
    """The final text of the turn, and whether a call of an app tool succeeded in it."""
    text, calls, used = "", set(), False
    for rec in records[_turn_start(records):]:
        content = (rec.get("message") or {}).get("content")
        if rec.get("type") == "assistant" and isinstance(content, str):
            text = content
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and rec.get("type") == "assistant":
                text = b.get("text") or text
            elif b.get("type") == "tool_use" and b.get("name") in app_tools:
                calls.add(b.get("id"))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls and not b.get("is_error"):
                used = True
    return text, used


def length(text: str) -> tuple[int, int]:
    """The letters and the lines a person sees: a markdown link counts by its words, an empty line not at all."""
    lines = [line.strip() for line in _LINK.sub(r"\1", text).splitlines() if line.strip()]
    return sum(len(line) for line in lines), len(lines)


def long_text(records: list[dict], cfg: Config) -> str | None:
    """Why the final text is too long for the chat, or None."""
    text, used = read_turn(records, cfg.app_tools)
    chars, lines = length(text)
    if chars <= cfg.max_chars and lines <= cfg.max_lines:
        return None
    first = ("What they should know is not in the app yet: nothing you called this turn puts it there. Put it there "
             "first, then" if not used else "You did put something in the app this turn. Make sure all of this is "
             "there, then")
    return (f"From the reply-gate hook. Your last text has {chars} letters on {lines} line(s), and the chat keeps "
            f"at most {cfg.max_chars} letters on {cfg.max_lines} line(s). The person reads their app, not the "
            f"terminal, so a long text here reaches nobody. {first} end with one short line that says what was done. "
            f"{cfg.how}".rstrip())


def missing(cfg: Config, session: str, since: str, transcript: str = "") -> list[tuple[str, str, bool]]:
    """(key, text, only counted) for each moment the setup's command says was not written down."""
    if not (cfg.moments and session and since):
        return []
    done = _run(cfg.moments, session, since, transcript)
    if done is None or done.returncode != 0:
        return []
    found = []
    for line in done.stdout.splitlines():
        try:
            one = json.loads(line)
            found.append((str(one["key"]), str(one["text"]), one.get("count") is True))
        except (ValueError, KeyError, TypeError):
            continue
    return found


def _exempt(cfg: Config, session: str) -> bool:
    done = _run(cfg.text_exempt, session) if cfg.text_exempt else None
    return done is not None and done.returncode == 0


def _log(folder: Path, session: str, key: str, n: int, counted: bool) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(folder / "holds.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": round(time.time()), "session": session, "key": key, "hold": n,
                                 **({"counted": True} if counted else {})}) + "\n")
    except OSError:
        pass


def check(event: dict, cfg: Config, folder: Path | None = None, records: list[dict] | None = None) -> str | None:
    """Why this turn may not end yet, or None when it may. It counts each hold, so it is called once a Stop."""
    session = str(event.get("session_id") or "")
    if records is None:
        records = ended_turn(event)
    if not records:
        return None
    start = records[_turn_start(records)]
    if any(r.get("entrypoint") in cfg.skip_entrypoints for r in records):
        return None
    kept = _counts(session, folder or state_folder())
    if kept is None:
        return None
    path, counts = kept
    turn = f"turn:{start.get('uuid') or start.get('timestamp')}"
    wanted: list[tuple[str, str, bool]] = []
    if (why := long_text(records, cfg)) and not _exempt(cfg, session):
        wanted.append((f"text:{start.get('uuid') or start.get('timestamp')}", why, False))
    wanted += missing(cfg, session, str(start.get("timestamp") or ""), str(event.get("transcript_path") or ""))
    if not wanted or not app_answers(cfg):
        return None
    held, now = [], time.time()
    turn_holds = counts.get(turn, [0, now])[0]
    for key, why, only_count in wanted:
        silent = cfg.count_only or only_count
        # a turn that was held `holds` times goes, and what it did not do stays for a later turn
        times = counts.get(key, [0, now])[0]
        if not silent and times < cfg.holds and turn_holds >= cfg.holds:
            continue
        if times < cfg.holds:
            counts[key] = [times + 1, now]
            _log(folder or state_folder(), session, key.partition(":")[0], times + 1, silent)
            if not silent:
                held.append(why)
        elif times == cfg.holds:
            counts[key] = [times + 1, now]
            if cfg.gave_up and not silent:
                _run(cfg.gave_up, session, key, why)
    if held:
        counts[turn] = [turn_holds + 1, now]
    # a count that cannot be kept cannot end a loop, so nothing is held then
    return "\n\n".join(held) if _save(path, counts) and held else None


def main(argv: list[str] | None = None) -> int:
    from .ask_what_you_need import feedback
    try:
        argv = sys.argv[1:] if argv is None else argv
        cfg = load(argv[argv.index("--config") + 1] if "--config" in argv else None)
        if cfg is None:
            return 0
        reason = check(json.load(sys.stdin), cfg)
    except Exception:  # noqa: BLE001 - fail open
        return 0
    if reason:
        print(json.dumps(feedback(reason)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
