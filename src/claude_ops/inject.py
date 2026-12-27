"""Send a message into a Claude Code chat that is already running, in iTerm2 or tmux.

A chat is found by its iTerm2 session id, by part of its tab name, or by its tmux session name. The
iTerm2 session id is the stable handle: Claude Code rewrites the tab name, so a long-lived watcher
should hold the id. Multi-line text is sent as one bracketed paste, because typed newlines are Enter
and would submit each line as its own message.

Before sending, the target must look like it is running Claude Code. Sending into a plain shell
would run the text as a command. The check fails closed: when unsure, nothing is sent.

It must also show Claude's empty input line. A paste joins whatever is already typed there, and the
Enter that follows sends both as one message; a question on screen would take the Enter as its
answer. The screen is read before every send, and anything but an empty input line (a suggested
next prompt counts as empty) answers "not-ready" and sends nothing, so a watcher can try again.

Every attempt is written to an append-only log BEFORE sending, and the delivery result after, as a
second line with the same correlation id. A crash in between leaves an attempt with no result,
which is honest. The log is a record, not a lock: anything running as your user can type into a
terminal without going through here.

Senders that do go through here take turns on each chat's input line (`input_lock`). A paste and its
Enter are two steps, and a second sender's paste landing between them joins the first message: a
`/compact` pasted there arrived as plain words at the end of another message, and nothing compacted.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

NO_SESSION = 3
NOT_CLAUDE = 4
NOT_READY = 5
LOG = Path(os.environ.get("CLAUDE_OPS_INJECT_LOG", Path.home() / ".local" / "state" / "claude-ops" / "inject.jsonl"))
TMUX = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
OSASCRIPT = "/usr/bin/osascript"
#: one lock file per chat, shared by every process that sends through this module
LOCKS = Path(os.environ.get("CLAUDE_OPS_INPUT_LOCKS", Path.home() / ".local" / "state" / "claude-ops" / "input-locks"))
#: how long a send waits for another sender to finish with the same chat before it gives up
LOCK_WAIT = 30.0
#: how long a tmux list (its sessions, a session's clients) may take, in seconds: the server answers
#: from memory in milliseconds, so a list still missing after this means the server is stuck
TMUX_READ_S = 10.0

# The text is an argument, never part of the script, so quotes and backslashes need no escaping.
#
# Every loop takes `(get ...)` first. A loop over the bare `windows` collection makes the loop
# variable a position ("item 1 of every session of item 2 of every tab of item 3 of every window")
# that iTerm2 looks up again on every use, so a window that closes, or a tab that moves, between
# the id check and the write sends the text, or the Enter half a second later, to another session.
# `(get sessions of t)` is a fixed list of "session id ..." references: the write reaches that
# session or fails.
ITERM_SEND = """on run argv
  set wanted to item 1 of argv
  set payload to item 2 of argv
  set wantEnter to item 3 of argv
  with timeout of 30 seconds
    tell application "iTerm2"
      repeat with w in (get windows)
        set found to false
        -- a window iTerm2 keeps after it closed has tabs that cannot be read: skip it, but an
        -- error once the session is found (the write itself) is raised, never taken for "absent"
        try
          repeat with t in (get tabs of w)
            repeat with s in (get sessions of t)
              if (id of s) is wanted then
                set found to true
                tell s to write text payload newline NO
                if wantEnter is "1" then
                  delay 0.5
                  tell s to write text "" newline YES
                end if
                return "sent"
              end if
            end repeat
          end repeat
        on error e
          if found then error e
        end try
      end repeat
      return "no-session"
    end tell
  end timeout
end run
"""

ITERM_LIST = """with timeout of 20 seconds
 tell application "iTerm2"
  set out to ""
  repeat with w in (get windows)
   -- a window iTerm2 keeps after it closed has tabs that cannot be read: skip it, never fail
   try
    repeat with t in (get tabs of w)
     repeat with s in (get sessions of t)
      set out to out & (id of s) & (ASCII character 9) & (name of s) & linefeed
     end repeat
    end repeat
   end try
  end repeat
  return out
 end tell
end timeout"""


def iterm_running(*, env: Mapping[str, str] | None = None) -> bool:
    # Asking iTerm2 itself would launch it when it is closed, so ask System Events.
    r = subprocess.run([OSASCRIPT, "-e", 'tell application "System Events" to return (name of processes) contains "iTerm2"'],
                       capture_output=True, text=True, env=env)
    return r.returncode == 0 and r.stdout.strip() == "true"


def iterm_sessions(*, env: Mapping[str, str] | None = None) -> dict[str, dict]:
    """{session id: {"name": tab name}}. Empty when iTerm2 is not running, which is not an error."""
    if not iterm_running(env=env):
        return {}
    r = subprocess.run([OSASCRIPT, "-e", ITERM_LIST], capture_output=True, text=True, env=env)
    out = {}
    for line in r.stdout.splitlines():
        if "\t" in line:
            sid, name = line.split("\t", 1)
            if sid.strip():
                out[sid.strip()] = {"name": name.strip()}
    return out


def tmux_sessions(*, env: Mapping[str, str] | None = None) -> dict[str, dict]:
    """{session name: {...}}. Empty when no tmux server runs, which is normal.

    Raises OSError when tmux cannot be run, and TimeoutError, which is an OSError too, when the
    server has not answered within TMUX_READ_S. A stuck server is never answered as "no sessions",
    because a caller would then start a session that exists or report one gone that is not."""
    try:
        r = subprocess.run([TMUX, "-u", "list-sessions", "-F", "#{session_name}\t#{pane_current_command}\t#{session_attached}"],
                           capture_output=True, text=True, env=env, timeout=TMUX_READ_S)
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"tmux list-sessions did not answer within {TMUX_READ_S:g} seconds") from e
    if r.returncode != 0:
        return {}
    out = {}
    for line in r.stdout.strip().splitlines():
        name, cmd, attached = (line.split("\t") + ["", ""])[:3]
        out[name] = {"name": name, "command": cmd, "attached": attached != "0"}
    return out


def looks_like_claude(transport: str, session: dict) -> bool:
    """Whether the session's foreground program is Claude Code (a node process). Fails closed."""
    if transport == "tmux":
        return _is_claude_command(str(session.get("command") or ""))
    name = str(session.get("name") or "")
    if "(" not in name:
        return False  # iTerm2 shows the foreground job in brackets, e.g. "my-chat (node)"
    return _is_claude_command(name.rsplit("(", 1)[-1].rstrip(")").strip().lstrip("-"))


def _is_claude_command(cmd: str) -> bool:
    # Claude Code names its process after its version, so tmux reports e.g. "2.1.286"
    return cmd in ("node", "claude") or bool(re.fullmatch(r"\d+\.\d+\.\d+", cmd))


def resolve(target: str, live: dict, transport: str) -> str:
    if target in live:
        return target
    if transport == "iterm":
        return next((k for k in sorted(live) if target in live[k].get("name", "")), "")
    return ""


#: the holds this process has, by (thread, target): a hold nests only inside the thread that took it
_held: dict[tuple[int, str], tuple[int, int]] = {}
_held_guard = threading.Lock()


def _lock_path(target: str) -> Path:
    return LOCKS / (re.sub(r"[^A-Za-z0-9_.-]", "_", target) or "_")


@contextmanager
def input_lock(target: str, *, wait: float | None = None) -> Iterator[bool]:
    """Hold one chat's input line while you read its screen and send, so no other sender types into
    it in between. Yields True once held, or False when another process still held it after `wait`
    seconds (LOCK_WAIT by default); with False, send nothing and try again later.

    `send_tmux` and `send_iterm` take it themselves around the paste and its Enter. Take it yourself
    around the screen check as well, so the line you found empty is still empty when you paste: a
    second sender queued behind the lock pastes after the first message's Enter, when the chat is
    already at work. The lock is an `flock` on a file under LOCKS, so it ends with the process that
    held it. The thread that holds it may take it again (nested holds count). Another thread of the same
process opens its own descriptor, and an flock on a second open file conflicts with the first even
inside one process, so that thread waits like any other sender."""
    key = (threading.get_ident(), target)
    with _held_guard:
        if key in _held:
            fd, n = _held[key]
            _held[key] = (fd, n + 1)
            nested = True
        else:
            nested = False
    if nested:
        try:
            yield True
        finally:
            with _held_guard:
                fd, n = _held[key]
                _held[key] = (fd, n - 1)
        return
    path = _lock_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + (LOCK_WAIT if wait is None else wait)
    got = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        if not got:
            yield False
            return
        with _held_guard:
            _held[key] = (fd, 1)
        try:
            yield True
        finally:
            with _held_guard:
                _held.pop(key, None)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


HELD = "another sender is still typing into this chat"


def bracketed(text: str) -> str:
    return f"\x1b[200~{text}\x1b[201~" if "\n" in text else text


def send_iterm(session_id: str, text: str, enter: bool, *, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    with input_lock(session_id) as held:
        if not held:
            return False, HELD
        return _send_iterm(session_id, text, enter, env=env)


def _send_iterm(session_id: str, text: str, enter: bool, *, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    r = subprocess.run([OSASCRIPT, "-", session_id, bracketed(text), "1" if enter else "0"],
                       input=ITERM_SEND, capture_output=True, text=True, env=env)
    ok = r.returncode == 0 and r.stdout.strip() == "sent"
    return ok, (r.stderr or r.stdout).strip()[:300]


def send_tmux(name: str, text: str, enter: bool, *, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    with input_lock(name) as held:
        if not held:
            return False, HELD
        return _send_tmux(name, text, enter, env=env)


def _send_tmux(name: str, text: str, enter: bool, *, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    buf = f"claude-ops-{uuid.uuid4().hex[:10]}"
    # load-buffer reads the text from stdin: set-buffer takes it as one command argument, and tmux
    # refuses a command longer than about 16 KB ("command too long"), so a long message never arrived
    r = subprocess.run([TMUX, "-u", "load-buffer", "-b", buf, "-"], input=text, capture_output=True, text=True, env=env)
    if r.returncode == 0:
        # -p pastes with the bracketed-paste markers when the program asked for them, which Claude Code does
        r = subprocess.run([TMUX, "-u", "paste-buffer", "-p", "-d", "-b", buf, "-t", name], capture_output=True, text=True, env=env)
    if r.returncode == 0 and enter:
        time.sleep(0.3)  # the paste must be processed before Enter, or Enter lands inside it
        r = subprocess.run([TMUX, "-u", "send-keys", "-t", name, "Enter"], capture_output=True, text=True, env=env)
    return r.returncode == 0, r.stderr.strip()[:300]


def input_age(name: str, *, now: float | None = None, env: Mapping[str, str] | None = None,
              run=subprocess.run) -> float | None:
    """Seconds since a key last reached tmux session `name` from any client attached to it (tmux's
    `client_activity`, which a key, a mouse event or a focus change sets), or None when no client is
    attached or tmux cannot say, which includes a server that has not answered within TMUX_READ_S.

    A sender that pastes only onto an empty input line reads the screen first, and a key typed
    between that reading and the paste joins the pasted text. Waiting while this is a few seconds
    closes most of that gap, because a person who has just touched the pane is likely to type next."""
    try:
        r = run([TMUX, "-u", "list-clients", "-t", name, "-F", "#{client_activity}"],
                capture_output=True, text=True, env=env, timeout=TMUX_READ_S)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    times = [int(t) for t in (r.stdout or "").split() if t.isdigit()]
    if not times:
        return None
    return max(0.0, (time.time() if now is None else now) - max(times))


#: the keys `press` sends, by their tmux names, and PasteEnd, the bracketed-paste end marker
#: Up and Down move a menu's cursor, which `update.answer_account_menu` does before it reads the
#: cursor again and presses Enter. No key that types text is here
KEYS = ("Escape", "Enter", "PasteEnd", "Up", "Down")
#: what PasteEnd types: the sequence a terminal sends at the end of a bracketed paste
PASTE_END = "\x1b[201~"


def press(target: str, key: str, *, transport: str = "tmux",
          env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Press one key in a tmux session: Up or Down, to move a menu's cursor, Escape, to close a menu without choosing anything in it
    (`update.rc_menu`), or Enter, to send a paste of your own that the session still holds in its
    input line (`update.held_paste`), or PasteEnd, to close a bracketed paste the session is still
    inside. A paste whose end marker never arrived keeps the session reading every later key as part
    of the paste, so an Enter becomes a newline in it and nothing is sent. One end marker closes it,
    and the input, with any Enter pressed meanwhile, is taken as usual. Outside a paste Claude Code
    ignores the marker: nothing is typed and nothing is sent. Nothing is logged, since a key carries
    no text. Look at the screen first: in a session at work Escape stops its turn, and Enter sends
    whatever the input line holds."""
    if key not in KEYS:
        raise ValueError(f"press sends {', '.join(KEYS)}, not {key!r}")
    if transport != "tmux":
        raise ValueError(f"press reaches tmux sessions only, not {transport}")
    keys = ["-l", PASTE_END] if key == "PasteEnd" else [key]
    r = subprocess.run([TMUX, "-u", "send-keys", "-t", target, *keys], capture_output=True, text=True, env=env)
    return r.returncode == 0, r.stderr.strip()[:300]


def _log(entry: dict, log: Path) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def inject(target: str, text: str, *, transport: str = "iterm", enter: bool = True, force: bool = False,
           keep_text: bool = False, log: Path = LOG, sessions=None, send=None, screen=None,
           env: Mapping[str, str] | None = None) -> dict:
    """Send `text` to a running chat. Returns {"result": "sent" | "no-session" | "not-claude" | "not-ready" |
    "failed", ...}. `screen(transport, session)` gives the text on the chat's screen (update.screen_of)."""
    live = sessions() if sessions else (iterm_sessions(env=env) if transport == "iterm" else tmux_sessions(env=env))
    matched = resolve(target, live, transport)
    if not matched:
        return {"result": "no-session", "target": target, "open": sorted(v.get("name", k) for k, v in live.items())}
    if not force and not looks_like_claude(transport, live[matched]):
        return {"result": "not-claude", "target": target, "session": live[matched]}
    # the screen check and the send happen under one hold of the chat's input line, so the empty line
    # read here is still empty when the paste arrives
    with input_lock(matched) as held:
        if not held:
            return {"result": "not-ready", "target": target, "session": matched, "why": HELD}
        if not force:
            from . import update  # noqa: PLC0415 - update imports this module
            read = screen or (lambda t, m: update.screen_of(t, m, env=env))
            ok, why = update.empty_prompt(read(transport, matched))
            if not ok:
                return {"result": "not-ready", "target": target, "session": matched, "why": why}
        corr = uuid.uuid4().hex
        entry = {"at": datetime.now(timezone.utc).isoformat(), "correlation": corr, "event": "attempt",
                 "transport": transport, "target": target, "session": matched, "name": live[matched].get("name"),
                 "bytes": len(text.encode()), "sha256": hashlib.sha256(text.encode()).hexdigest(), "enter": enter,
                 "caller_pid": os.getpid(), "caller_ppid": os.getppid()}
        if keep_text:
            entry["text"] = text
        _log(entry, log)
        if send is None:
            base = send_iterm if transport == "iterm" else send_tmux
            send = lambda m, t, e: base(m, t, e, env=env)
        ok, detail = send(matched, text, enter)
        _log({"at": datetime.now(timezone.utc).isoformat(), "correlation": corr, "event": "delivered" if ok else "failed",
              "detail": detail}, log)
        return {"result": "sent" if ok else "failed", "session": matched, "name": live[matched].get("name"),
                "correlation": corr, "detail": detail}
