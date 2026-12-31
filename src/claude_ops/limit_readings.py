"""How much of a Claude limit is used, in tenths of a point, asked of Claude Code itself and kept beside the tokens.

A status line and `/usage` show whole points. When a point is worth many dollars of use, that is too coarse to learn what a piece
of work costs. Claude Code's own answer to its `get_usage` request also holds `utilization_precise`, which moves in steps of 0.1.
This starts Claude Code for that one request, which uses no model and so none of the limit, and keeps the answer in the meter's
store (`claude_ops.meter`), where the tokens of each minute already are.

    claude-ops meter limits                      # one reading, kept and printed
    claude-ops meter serve --limits-every 90     # the collector keeps one every 90 seconds as well

⛔ THE REQUEST ALWAYS SAYS skip_behaviors. Without it Claude Code also reads every transcript of the machine to say what the use
went to. On a Mac with many of them that took 30 seconds of processor time for one answer, against 0.4 with it.

The sign-in stays Claude Code's own business. Nothing here reads it, and nothing here speaks to Anthropic. So an answer is about
the account Claude Code is signed in to, and another account cannot be asked without switching to it. The account's id comes from
Claude Code's config file, read before and after, and a reading during which it changed is not kept, because nobody can tell
whose it is.

⚠️ That does not catch every switch. A tool that changes the sign-in and only then the config leaves a moment in which the old
account's name stands beside the new account's numbers. So whoever switches accounts leaves out the rows from a minute before a
switch to a minute after it. A wrong row also shows by itself, because each account's limit resets at its own time (`resets_at`).

The request is Claude Code's own and is not documented, so any version may change it. An answer without the fields is a failed
reading with its reason and never a zero. After a failure the collector waits ten minutes, so that a refused request is not
repeated into a longer refusal. After its own start it waits a minute, so that a collector that is started again and again does
not ask each time.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import time
from pathlib import Path

from claude_ops import accounts, meter

#: how long the collector waits after a reading that failed
AFTER_A_FAILURE_S = 600.0
#: the shortest pause between two readings. Anthropic's own figure moves about once a minute
SHORTEST_S = 60.0
TIMEOUT_S = 60.0
ARGS = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
        "--strict-mcp-config", "--settings", json.dumps({"disableAllHooks": True}))
ASK = json.dumps({"type": "control_request", "request_id": "limits",
                  "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n"


class NoReading(RuntimeError):
    """Claude Code gave no limit in tenths, with the reason in words."""


def _seconds(text) -> "float | None":
    try:
        return dt.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def program() -> str:
    """Claude Code's program. Its own installer puts it into ~/.local/bin, which the PATH of a background service often lacks."""
    return shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")


def ask(*, claude: "str | None" = None, env: "dict | None" = None, folder: "Path | str | None" = None, run=None,
        timeout: float = TIMEOUT_S) -> dict:
    """The `rate_limits` block of Claude Code's own answer. `env` needs HOME and USER, or Claude Code finds no sign-in."""
    try:
        got = (run or subprocess.run)([claude or program(), *ARGS], input=ASK, cwd=str(folder or Path.home()), env=env, capture_output=True,
                                      text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise NoReading(f"Claude Code did not answer ({type(e).__name__})") from e
    for line in (got.stdout or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "control_response":
            continue
        answer = d.get("response") or {}
        if answer.get("subtype") == "error":
            raise NoReading(f"Claude Code refused the question ({str(answer.get('error'))[:200]})")
        limits = (answer.get("response") or {}).get("rate_limits")
        if not isinstance(limits, dict):
            raise NoReading("Claude Code answered without its limits, which it does when Anthropic did not give them")
        return limits
    raise NoReading(f"Claude Code ended with {got.returncode} and gave no answer")


def tenths(limits: dict) -> list[tuple[str, float, "float | None"]]:
    """Each limit that has a figure in tenths, as (name, percent, when it resets). A limit for one model is `model:<name>`.
    A plan without some limit has nothing there, and it is left out."""
    named = [(k, v) for k, v in limits.items() if isinstance(v, dict)]
    named += [(f"model:{m['display_name']}", m) for m in limits.get("model_scoped") or []
              if isinstance(m, dict) and isinstance(m.get("display_name"), str)]
    out = []
    for name, limit in named:
        percent = limit.get("utilization_precise")
        if isinstance(percent, (int, float)) and not isinstance(percent, bool):
            out.append((name, float(percent), _seconds(limit.get("resets_at"))))
    return out


def _account(config) -> "str | None":
    return (accounts.read_account(config) or {}).get("accountUuid")


def take(*, db: "Path | str | None" = None, config=accounts.CLAUDE_JSON, now=time.time, **how) -> dict:
    """One reading, kept in the store and returned. Raises NoReading, and then nothing is kept."""
    before = _account(config)
    limits = ask(**how)
    found = tenths(limits)
    if not found:
        raise NoReading("Claude Code's answer holds no limit in tenths, so this version words it differently or the plan has none")
    if before is None or before != _account(config):
        raise NoReading("which account this is about cannot be told, because Claude Code names none or it changed meanwhile")
    at, as_of = now(), _seconds((limits.get("seven_day_breakdown") or {}).get("as_of"))
    conn = meter.connect(db)
    try:
        conn.executemany("INSERT OR REPLACE INTO limits(at, account, name, percent, resets_at, as_of) VALUES (?, ?, ?, ?, ?, ?)",
                         [(at, before, name, percent, resets, as_of) for name, percent, resets in found])
        conn.commit()
    finally:
        conn.close()
    return {"at": at, "account": before, "as_of": as_of, "limits": {name: percent for name, percent, _ in found}}


def keep_taking(every: float, *, say, wait=time.sleep, stop=lambda: False, take=take, **how) -> None:
    """One reading every `every` seconds until `stop` says so, the first of them a minute after the start. The first failure of a run of them is said, and the reading that
    ends it, so an outage makes two lines."""
    every, failed = max(SHORTEST_S, every), None
    wait(SHORTEST_S)
    while not stop():
        began = time.monotonic()
        try:
            take(**how)
            pause = every
            if failed:
                say("the limits are read again")
            failed = None
        except Exception as e:   # noqa: BLE001 - a thread that ends would stop the readings without a word
            pause, why = max(every, AFTER_A_FAILURE_S), str(e) or type(e).__name__
            if failed != why:
                say(f"no reading of the limits: {why}. Asked again in {pause / 60:.0f} minutes")
            failed = why
        wait(max(1.0, pause - (time.monotonic() - began)))
