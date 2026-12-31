"""Keep a closed conversation in Anthropic's prompt cache, so that opening it again does not pay for all of it.

What a session has sent stays cached for a while after its last answer, an hour on a subscription. A conversation that is
opened later is written to the cache again whole, which costs far more than reading it. `touch` reads it once in between:

    touched = touch.touch(chat.resume_command("build", chat_id, mode, model="claude-opus-5-6"), folder)
    touched.read, touched.loaded     # tokens that came from the cache, and tokens that were written to it

It starts Claude Code itself with the line that would open the conversation, as a copy that is not kept (`--fork-session
--no-session-persistence`), and ends it when the first event of the answer says what was read. So the conversation's file does
not change, no hook runs, no MCP server starts and no answer is written. One touch takes a few seconds.

Only a prompt that is the same from its first word is found in the cache. So the model and the instruction files have to be
those that the conversation will be opened with, and `line_of` keeps them. A caller has to know three things by itself:

- A touch after the cache has run out pays for the whole conversation. Look at the time of the last answer first.
- Another account has a cache of its own, so a touch after a change of the login pays for everything too.
- A touch that `found_nothing` has paid already. Another one an hour later only pays again.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path

SAY = "Reply with the one word ok."
#: how long Claude Code may take until the answer begins, on a machine that is busy
WAIT_S = 90
#: the flags that decide what the prompt begins with. The number says how many words follow
KEEP = {"--resume": 1, "--model": 1, "--effort": 1, "--append-system-prompt-file": 1, "--append-system-prompt": 1,
        "--exclude-dynamic-system-prompt-sections": 0}
#: and those that only matter to a session that somebody works in. ⛔ The permission mode is among them: a touch asks for no
#: tool, and in Claude Code's own mode one that the model asked for all the same would be refused
LEAVE = {"-n": 1, "--name": 1, "--remote-control": 1, "--permission-mode": 1, "--mcp-config": 1, "--strict-mcp-config": 0,
         "--dangerously-skip-permissions": 0, "--allow-dangerously-skip-permissions": 0}
#: settings that send the session somewhere else, where this cache is not
ELSEWHERE = ("env", "apiKeyHelper", "model")
QUIET = {"disableAllHooks": True, "remoteControlAtStartup": False, "idleCompaction": False}


@dataclasses.dataclass(frozen=True)
class Touched:
    """What one touch found. `why` says why nothing is known, and is None when the answer began."""
    read: int | None = None
    loaded: int | None = None
    model: str | None = None
    seconds: float = 0.0
    why: str | None = None

    @property
    def found_nothing(self) -> bool:
        """Whether more was written than read, so the conversation was not cached any more (or its beginning is another one)."""
        return self.read is not None and (self.loaded or 0) > self.read


def _settings(given: str | None) -> str:
    """The settings of the line without its hooks. Raises for settings that send the session to another place."""
    s = {}
    if given:
        s = json.loads(given if given.lstrip().startswith("{") else Path(given).expanduser().read_text(encoding="utf-8"))
        if not isinstance(s, dict):
            raise ValueError("the settings of this session are no object")
        if other := [k for k in ELSEWHERE if k in s]:
            raise ValueError(f"the settings of this session name {other[0]}, so its prompt may be cached somewhere else")
        s.pop("hooks", None)
    return json.dumps({**s, **QUIET})


def line_of(resume: str) -> list[str]:
    """The words of the touch for a line that opens the conversation (`chat.resume_command`). A flag that this does not know
    raises, because it could change how the prompt begins, and the touch would then pay for all of it."""
    words = shlex.split(resume)
    if not words or Path(words[0]).name != "claude":
        raise ValueError("this line does not start claude")
    out, settings, i = [], None, 1
    while i < len(words):
        flag, eq, value = words[i].partition("=")
        if flag != "--settings" and flag not in KEEP and flag not in LEAVE:
            raise ValueError(f"{flag} is not a flag that a touch knows")
        n = 1 if flag == "--settings" else KEEP.get(flag, LEAVE.get(flag, 0))
        given = [value] if eq else words[i + 1:i + 1 + n]
        if len(given) < n:
            raise ValueError(f"{flag} has no value")
        i += 1 if eq else 1 + n
        if flag == "--settings":
            settings = given[0]
        elif flag in KEEP:
            out += [flag, *given]
    if "--resume" not in out:
        raise ValueError("this line opens no conversation (--resume)")
    # --mcp-config takes every word behind it, so a flag has to follow
    return [words[0], "-p", *out, "--settings", _settings(settings), "--mcp-config", '{"mcpServers":{}}', "--strict-mcp-config",
            "--fork-session", "--no-session-persistence", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--max-turns", "1", SAY]


def _end(p: subprocess.Popen) -> None:
    """End it with everything it started. It runs in a group of its own."""
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            p.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def touch(resume: str, folder: Path | str, *, env: Mapping[str, str] | None = None, wait: float = WAIT_S) -> Touched:
    """Read the conversation that `resume` opens once, from `folder`, the one it was started in."""
    t0, late, said = time.monotonic(), threading.Event(), ""
    p = subprocess.Popen(line_of(resume), cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)

    def stop() -> None:
        late.set()
        _end(p)

    timer = threading.Timer(wait, stop)
    timer.start()
    try:
        for line in p.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                said = line.strip() or said
                continue
            if not isinstance(d, dict):
                continue
            e = d.get("event") if d.get("type") == "stream_event" else None
            if isinstance(e, dict) and e.get("type") == "message_start":
                m = e.get("message") or {}
                u = m.get("usage") or {}
                return Touched(u.get("cache_read_input_tokens") or 0, (u.get("cache_creation_input_tokens") or 0)
                               + (u.get("input_tokens") or 0), m.get("model"), round(time.monotonic() - t0, 1))
            if d.get("type") == "result" and d.get("result"):
                said = str(d["result"])
        why = f"no answer began within {wait:.0f} s" if late.is_set() else f"claude ended without an answer: {said[-200:] or 'it said nothing'}"
        return Touched(seconds=round(time.monotonic() - t0, 1), why=why)
    finally:
        timer.cancel()
        _end(p)
        p.stdout.close()
