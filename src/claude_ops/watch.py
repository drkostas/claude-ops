"""Building blocks for watchers that wake a Claude chat only when something new happened.

The pattern (proven over months of use): a scheduler (launchd, cron, systemd) runs a short script
every few minutes. The script checks a source (a repo, an inbox, an API) for items it has not seen,
and only when there is something new does it send one prompt into a named, running Claude chat.
Nothing is sent when nothing changed, and the user is not notified separately.

Rules this module enforces, each learned from a watcher that went wrong:
- The seen-set advances only after the prompt was delivered. If the chat is closed or the send
  fails, the same items are offered again next run, so nothing is dropped.
- The first run records what is already there and sends nothing, so history is not replayed.
- A lock stops two scheduled runs from both firing.
- A source that keeps failing (expired token, blocked IP) raises one alert into the chat after a
  few runs, instead of going silent.

`remind` is the same discipline for a job that fires on a calendar and has no source to read: one
message per period, and the period counts as done only after the message was handed over.
`remind_until_confirmed` is for an obligation such as a payment: the period stays open, and is asked
about again every two days, until `confirm` records what shows it was done.

`stall` is the other kind of watch: it waits on a session's transcript (often a subagent's) and
says whether the session finished its turn, stopped on an error, or stalled, so whoever started it
hears about a session that stopped moving instead of waiting for it for ever.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from . import proclist
from .inject import inject
from .transcript import last_turn, stopped_by_hook
from .update import last_message


class State:
    """Per-watcher state in one JSON file: the seen ids per source, and failure counts."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {"seen": {}, "fails": {}, "alerted": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        os.replace(tmp, self.path)

    def first_run(self, source: str) -> bool:
        return source not in self.data["seen"]

    def new_items(self, source: str, ids: list[str]) -> list[str]:
        seen = set(self.data["seen"].get(source, []))
        return [i for i in ids if i not in seen]

    def mark_seen(self, source: str, ids: list[str], keep: int = 5000) -> None:
        merged = list(dict.fromkeys(self.data["seen"].get(source, []) + list(ids)))
        self.data["seen"][source] = merged[-keep:]


@contextmanager
def lock(path: Path):
    """An exclusive lock directory with the owner's pid. A stale lock (dead pid) is taken over."""
    path = Path(path)
    try:
        path.mkdir(parents=True)
    except FileExistsError:
        try:
            held = proclist.alive(int((path / "pid").read_text())) is not False
        except (OSError, ValueError):
            held = False                        # it says no owner
        if held:
            yield False
            return
    (path / "pid").write_text(str(os.getpid()))
    try:
        yield True
    finally:
        (path / "pid").unlink(missing_ok=True)
        try:
            path.rmdir()
        except OSError:
            pass


def run_source(state: State, source: str, fetch, describe, target: str, *, transport: str = "iterm",
               alert_after: int = 5, send=inject) -> dict:
    """Check one source and wake the chat if it has new items.

    fetch() returns a list of item ids (or raises). describe(new_ids) returns the prompt text.
    send(target, text, transport=...) carries the prompt and returns {"result": "sent"} once it is
    handed over: the default pastes it into the chat (inject); pass your own to hand it to a message
    queue the chats read from, which keeps it until the chat is free and sends one copy of the same
    text while it is open. The seen-set advances only on "sent".
    """
    try:
        ids = list(fetch())
    except Exception as e:  # noqa: BLE001 - any failure of the source is counted
        n = state.data["fails"].get(source, 0) + 1
        state.data["fails"][source] = n
        if n >= alert_after and not state.data["alerted"].get(source):
            r = send(target, f"[watcher] {source} has failed {n} runs in a row: {type(e).__name__}: {e}", transport=transport)
            if r.get("result") == "sent":
                state.data["alerted"][source] = True
        state.save()
        return {"source": source, "result": "fetch-failed", "fails": n}
    state.data["fails"][source] = 0
    state.data["alerted"][source] = False
    if state.first_run(source):
        state.mark_seen(source, ids)
        state.save()
        return {"source": source, "result": "baseline", "items": len(ids)}
    new = state.new_items(source, ids)
    if not new:
        state.save()
        return {"source": source, "result": "nothing-new"}
    r = send(target, describe(new), transport=transport)
    if r.get("result") == "sent":
        state.mark_seen(source, new)
    state.save()
    return {"source": source, "result": r.get("result"), "new": len(new)}


#: the exit code of `claude-ops stall` for each result of `stall`
STALL_EXIT = {"finished": 0, "done": 0, "gone": 0, "stalled": 1, "error": 1, "timeout": 2}


def remind(state_file: Path, period: str, text: str, target: str, *, transport: str = "iterm",
           send=inject) -> dict:
    """Send one message for one period (a week, a month, a day), for a job that reminds on a calendar.

    A scheduler fires such a job more than once in a period, so that a closed chat or a sleeping
    machine gets another chance. The first shot that is handed over ends the period, and later shots
    send nothing. The message opens with its period, "[2026-W45] text", so a queue that joins identical
    open messages keeps a new week apart from last week's message that is still open.

    Returns {"period", "result"}, for the caller's log line. The result is "sent", "already-done", or
    what `send` said instead, which is the reason nothing was delivered. A state file that cannot be
    read counts as no state, since a second reminder costs less than a lost one.
    """
    path = Path(state_file)
    try:
        done = json.loads(path.read_text()).get("done")
    except (OSError, ValueError, AttributeError):
        done = None
    if done == period:
        return {"period": period, "result": "already-done"}
    result = send(target, f"[{period}] {text}", transport=transport).get("result")
    if result == "sent":
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"done": period, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}))
        os.replace(tmp, path)
    return {"period": period, "result": result}


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))
    os.replace(tmp, path)


def _stamp(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t))


def remind_until_confirmed(state_file: Path, key: str, period: str, text: str, target: str, *,
                           every_s: float = 2 * 86400, now: float | None = None,
                           transport: str = "iterm", send=inject) -> dict:
    """Remind about one thing in one period until somebody confirms it was done.

    `remind` ends a period once the message is handed over, which suits a nudge. It does not suit an
    obligation such as a payment, where a delivered reminder says nothing about whether it was paid,
    and a reminder that counts as done the moment it is sent lets a missed payment go quiet. This one
    keeps the period open until `confirm` records it, and sends again every `every_s` seconds (two
    days by default) while it is open.

    One state file holds many keys, so a list of obligations shares it, each kept as
    "<key>|<period>". The message opens with "[<key> <period>]" and says which ask it is, so a queue
    keeps each ask apart. Only a delivered ask starts the wait for the next, so a closed chat is
    tried again at the next shot.

    Returns {"key", "period", "result", "asks"}. The result is "confirmed", "waiting" (asked less
    than `every_s` ago), "sent", or what `send` said instead. A state file that cannot be read counts
    as no state, since one ask too many costs less than a missed one.
    """
    now = time.time() if now is None else now
    path = Path(state_file)
    data = _read_json(path)
    slot = data.get(f"{key}|{period}") if isinstance(data.get(f"{key}|{period}"), dict) else {}
    asks = [a for a in slot.get("asks", []) if isinstance(a, (int, float))]
    out = {"key": key, "period": period, "asks": len(asks)}
    if slot.get("confirmed"):
        return {**out, "result": "confirmed"}
    if asks and now - max(asks) < every_s:
        return {**out, "result": "waiting"}
    nth = "" if not asks else f" (ask {len(asks) + 1}, not confirmed yet)"
    result = send(target, f"[{key} {period}] {text}{nth}", transport=transport).get("result")
    if result == "sent":
        data = _read_json(path)  # read again, so a confirm written meanwhile is kept
        slot = data.setdefault(f"{key}|{period}", {})
        slot["asks"] = asks + [now]
        _write_json(path, data)
        out["asks"] = len(asks) + 1
    return {**out, "result": result}


def confirm(state_file: Path, key: str, period: str, evidence: str, *,
            now: float | None = None) -> dict:
    """Record that `key` was done for `period`, with what shows it, and stop its reminders.

    Refuses an empty `evidence`, because a confirmation nobody can check later is the same as none.
    Confirming twice keeps the first record. Returns the record.
    """
    if not str(evidence).strip():
        raise ValueError("confirm needs evidence: what shows it was done")
    now = time.time() if now is None else now
    path = Path(state_file)
    data = _read_json(path)
    slot = data.setdefault(f"{key}|{period}", {})
    if not slot.get("confirmed"):
        slot["confirmed"] = {"at": _stamp(now), "evidence": str(evidence).strip()}
        _write_json(path, data)
    return {"key": key, "period": period, **slot["confirmed"]}


def confirmation(state_file: Path, key: str, period: str) -> dict | None:
    """The record `confirm` wrote for `key` in `period`, or None while it is open."""
    slot = _read_json(Path(state_file)).get(f"{key}|{period}")
    return slot.get("confirmed") if isinstance(slot, dict) else None


def _content(d: dict) -> list:
    c = (d.get("message") or {}).get("content")
    return c if isinstance(c, list) else []


def turn_state(transcript: Path) -> str | None:
    """Where the session in this transcript stands, from its newest message record.

    "ended" (an assistant message with stop_reason end_turn, or a tool's result after which a hook
    ended the turn), "error" (Claude Code's own record of an API error, such as a usage limit, after which the session waits), "tool call" (an assistant
    message that asked for a tool, with no result yet), "tool result" (a tool answered and the
    model has not), "answer" (assistant text with no end of turn recorded), "message" (a user
    message with no answer yet), or None when the transcript holds no message."""
    d = last_message(transcript)
    if d is None:
        return None
    kinds = {c.get("type") for c in _content(d) if isinstance(c, dict)}
    if d.get("type") == "assistant":
        if d.get("isApiErrorMessage"):
            return "error"
        if "tool_use" in kinds:
            return "tool call"
        stop = (d.get("message") or {}).get("stop_reason")
        return "ended" if stop == "end_turn" else "answer"
    if d.get("type") == "user" and "tool_result" in kinds:
        return "ended" if stopped_by_hook(last_turn(transcript)) else "tool result"
    return "message"


def _error_text(transcript: Path) -> str:
    d = last_message(transcript) or {}
    text = " ".join(str(c.get("text", "")) for c in _content(d) if isinstance(c, dict)).strip()
    return " ".join(text.split())[:160]


def _transcripts(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(p for p in path.rglob("*.jsonl") if p.is_file())
    return [path] if path.suffix == ".jsonl" else []


def _newest_change(path: Path) -> float | None:
    """The newest modification time of the file, or of any file under the folder (the folder's own
    when it holds none), or None when it cannot be read."""
    try:
        if not path.is_dir():
            return path.stat().st_mtime
        times = []
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    times.append(p.stat().st_mtime)
            except OSError:
                continue
        return max(times) if times else path.stat().st_mtime
    except OSError:
        return None


_WAITING_ON = {"tool call": "a tool call with no result", "tool result": "a tool result with no answer",
               "answer": "an answer with no end of turn", "message": "a message with no answer"}


def stall_check(path: Path, minutes: float = 30, done_file: Path | None = None,
                now: float | None = None) -> dict | None:
    """One look at a transcript, or a folder of them: a result as `stall` gives it, or None while
    the session is still moving.

    In this order: the done file exists and is not empty ("done"), the path is gone ("gone"), the
    transcript ended its turn ("finished", and for a folder every transcript in it did), the
    transcript stopped on an API error ("error", and for a folder one did and none is still
    working), and nothing under the path changed for `minutes` ("stalled")."""
    path = Path(path)
    now = time.time() if now is None else now
    if done_file is not None:
        try:
            if Path(done_file).stat().st_size > 0:
                return {"result": "done", "path": str(path), "line": f"done: {done_file} is written"}
        except OSError:
            pass
    if not path.exists():
        return {"result": "gone", "path": str(path), "line": f"gone: {path} no longer exists"}
    states = {t: turn_state(t) for t in _transcripts(path)}
    states = {t: s for t, s in states.items() if s is not None}
    if states and all(s == "ended" for s in states.values()):
        line = (f"finished: all {len(states)} transcripts in {path} ended their turn" if path.is_dir()
                else f"finished: {path} ended its turn")
        return {"result": "finished", "path": str(path), "line": line}
    failed = [t for t, s in states.items() if s == "error"]
    if failed and all(s in ("ended", "error") for s in states.values()):
        where = failed[0] if not path.is_dir() else f"{failed[0].name} in {path}"
        return {"result": "error", "path": str(path),
                "line": f"stopped on an error: {where}: {_error_text(failed[0])}"}
    changed = _newest_change(path)
    if changed is None:
        return {"result": "gone", "path": str(path), "line": f"gone: {path} can no longer be read"}
    age = now - changed
    if age < minutes * 60:
        return None
    line = f"STALLED: {path} unchanged for {int(age // 60)} minutes"
    if not path.is_dir() and states.get(path) in _WAITING_ON:
        line += f", its last record is {_WAITING_ON[states[path]]}"
    elif path.is_dir() and states:
        working = sum(1 for s in states.values() if s not in ("ended", "error"))
        line += f", {working} of {len(states)} transcripts have not ended their turn"
    return {"result": "stalled", "path": str(path), "line": line}


def stall(path: Path, minutes: float = 30, max_hours: float = 12, done_file: Path | None = None,
          poll_s: float = 60, *, now: Callable[[], float] = time.time,
          sleep: Callable[[float], None] = time.sleep) -> dict:
    """Wait on a session's transcript until it finishes, stops, or stalls.

    `path` is a transcript (`.jsonl`), a folder of them (a session's `subagents` folder, say), or
    any file or folder a job keeps writing. It is checked every `poll_s` seconds with `stall_check`,
    and the answer is a dict with "result" (finished, done, gone, error, stalled or timeout), "path"
    and "line", one line of text that says what happened. "timeout" means it was still changing
    after `max_hours`. `done_file`, when given, is a file the job writes when it is done, which ends
    the wait as soon as it is not empty. `now` and `sleep` are the clock, replaceable in tests.
    `STALL_EXIT` maps each result to the command's exit code."""
    deadline = now() + max_hours * 3600
    while True:
        r = stall_check(path, minutes, done_file, now())
        if r is not None:
            return r
        if now() >= deadline:
            return {"result": "timeout", "path": str(path),
                    "line": f"still changing after {max_hours:g} hours: {path}"}
        sleep(poll_s)
