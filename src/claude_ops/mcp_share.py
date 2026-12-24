"""One copy of a stdio MCP server for every session on a machine, started when it is first used.

Claude Code starts its own copy of every stdio server in every session, used or not. With many sessions
open that is many copies of the same program, and most of them never answer a call. This runs one copy
behind an HTTP address that all sessions share:

    claude-ops mcp-share --listen 127.0.0.1:8770 -- node /path/to/server.js

    {"type": "http", "url": "http://127.0.0.1:8770/mcp"}

The server is started at the first request that needs it and stopped after `--idle` seconds without one
(15 minutes by default), so a server nobody uses holds no memory. What it said about itself and its tools
is kept, and so are its prompts and resources, so a new session that only connects starts nothing. They are
asked for again each time the server starts, and when it says that they changed.

What it suits: a server that offers tools and answers each call by itself. Every session talks to the same
copy, with the environment and the folder this command was started with, so a server that must know which
session is calling, or that asks the session something back, needs a copy of its own.

`--token-file` names a file holding a token that each request must carry (`"headers": {"Authorization":
"Bearer ..."}` in the entry). Use it when the tools can read private data: other users of the machine, and
containers, may be able to reach its loopback address. The file must be readable by its owner alone, and is
made with a new random token when it does not exist. In the entry, `headersHelper` can read the token from
that file, so the entry itself holds no secret.

`--plugin name@marketplace` is for a server a Claude Code plugin brings. `${CLAUDE_PLUGIN_ROOT}` in the
command is then that plugin's folder, looked up at each start, since an update moves a plugin to a new one.

`--path-in path=/folder` refuses a tool call whose argument `path` names a file outside that folder. Use it
when a tool opens any file it is given: in a session of its own it could read no more than the session, but
behind an address it would read it for whoever reaches the address.

`--config FILE` runs several servers behind one address, each started, stopped and ended by itself as above, so a
fault in one leaves the others alone. The file is JSON:

    {"listen": "127.0.0.1:8771", "token_file": "~/.config/shared-servers/token",
     "servers": {"notes": {"command": "node", "args": ["/path/to/notes.js"], "idle": 900},
                 "search": {"definition": "search-stdio"}}}

Each is at `http://127.0.0.1:8771/<name>/mcp`. `definition` names one that `claude-ops mcp-park` keeps in its file,
so its keys stay in that one place. It is read again at each start of the server, so a changed key needs no restart
here. The other settings of an entry are the options of this command: `idle`, `call`, `stuck`, `warm`, `plugin`,
`path_in` (an object) and `token_file`. An entry that is wrong answers each session with what is wrong, and the others
run. `--check` says what is wrong in the file and starts nothing.

One copy for all sessions also means that one copy can hold all of them up. A server that still runs and does
nothing is ended after `--stuck` seconds (2 minutes by default, on macOS), each call that waits on it is answered with an
error that says so, and the next call starts it again. A slow server is left alone: see `Shared.stop_if_stuck`.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from claude_ops import __version__, config, mcp_http, mcp_park, proclist

PROTOCOL = "2025-06-18"
LISTEN = "127.0.0.1:8770"
IDLE_S = 15 * 60
#: how long one call may take. A first call may load a model or wait on a busy disk
CALL_S = 10 * 60
#: how long a call may wait on a server that shows no sign of life
STUCK_S = 2 * 60
#: how long a server has to end by itself before it is killed
STOP_S = 5
#: how many times in `stuck_s` it is looked at
LOOKS = 8
#: what a session asks when it connects, by the capability that offers it. Each is asked of the server when it
#: starts and answered from that, so that a session which only connects starts nothing
LISTS = {"tools": ("tools/list",), "prompts": ("prompts/list",), "resources": ("resources/list", "resources/templates/list")}
KEPT = ("initialize", *(m for methods in LISTS.values() for m in methods))
#: a newer way for a client to ask who the server is. It is refused here, and the client goes on with initialize
DISCOVER = "server/discover"


def _signal_group(group: int, sig: int) -> bool:
    """Send `sig` to a process group. False when nothing is left in it."""
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        return False
    except PermissionError:                      # what macOS answers for a group whose processes have all ended
        return False
    return True


def work_done(group: int) -> dict[int, float] | None:
    """The processor time of each process of a server, by pid. None when it cannot be told: off macOS, and when
    one of them cannot be read."""
    from claude_ops import heavy  # only a call that waits long needs it
    rows = proclist.listing()
    if rows is None:
        return None
    members, outside = heavy.job_tree(group, {pid: (row.ppid, row.pgid, "") for pid, row in rows.items() if not row.ended})
    used = {pid: proclist.processor_seconds(pid) for pid in (*members, *outside)}
    return None if not used or None in used.values() else used


def _ended(proc: subprocess.Popen) -> bool:
    """True when the process ended. It is not reaped here where the system allows that (os.waitid, which
    Python has on macOS since 3.13), so its number stays its own until _end has ended its group."""
    if proc.returncode is not None:
        return True
    if not hasattr(os, "waitid"):
        return proc.poll() is not None
    try:
        said = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        return said is not None and said.si_code in (os.CLD_EXITED, os.CLD_KILLED, os.CLD_DUMPED)    # macOS says a paused one too
    except ChildProcessError:                    # reaped just now, by _end in another thread
        return True


class Ended(Exception):
    """The server ended, or could not be started, while a request waited for it."""


def _stuck(proc: subprocess.Popen) -> str | None:
    """Why the server was ended while it still ran, or None."""
    return getattr(proc, "stuck", None)


class Shared:
    """One stdio MCP server, run while it is used. `answer(message)` may be called from many threads."""

    def __init__(self, command: list[str] | Callable[[], list[str] | tuple[list[str], dict]], *, idle_s: float = IDLE_S,
                 call_s: float = CALL_S, env: dict | None = None, clock: Callable[[], float] = time.monotonic,
                 path_in: dict[str, str] | None = None, stuck_s: float = STUCK_S,
                 work: Callable[[int], object | None] = work_done):
        #: a tool argument that is a path, and the folder it has to be in
        self.path_in = {name: os.path.realpath(os.path.expanduser(folder)) for name, folder in (path_in or {}).items()}
        #: the server's command, or a function that says it at each start, alone or with the environment (in one answer,
        #: so a file that is written meanwhile never gives a new command and old keys)
        self.command, self.idle_s, self.call_s, self.env = command, idle_s, call_s, env
        #: how long it may show no sign of life, and what reads the work its processes did
        self.stuck_s, self._work = stuck_s, work
        self._clock, self._ids = clock, itertools.count(1)
        self._lock = threading.Lock()            # the process, what waits on it, and what it said
        self._start = threading.Lock()           # held by the one request that starts it
        self._write = threading.Lock()
        self._ending = threading.Lock()          # one thread ends a group, and it is ended once
        self._proc: subprocess.Popen | None = None
        self._waiting: dict[int, dict] = {}
        self._kept: dict[str, dict] = {}
        self._used = clock()
        self._closed = False
        self._alive = clock()                    # its last sign of life while a call waits
        self._did: object | None = None          # the work its processes had done when that was last read
        self._asked: float | None = None         # when it was asked whether it is there, if it wrote nothing since

    def warm(self) -> str | None:
        """Start the server now, so the first session to connect does not wait for it. What went wrong, or None:
        the next request tries again, so nothing is lost by it."""
        try:
            self._running()
        except (Ended, TimeoutError) as e:
            return str(e)
        return None

    # -- the process ------------------------------------------------------------------------------

    @property
    def pid(self) -> int | None:
        with self._lock:
            return self._proc.pid if self._proc and not _ended(self._proc) else None

    def _running(self) -> subprocess.Popen:
        """The server, started and introduced when it is not running."""
        with self._start:
            if self._closed:
                raise Ended("the shared server is being stopped")
            with self._lock:
                proc = self._proc
                if proc and not _ended(proc) and not _stuck(proc):
                    self._used = self._clock()       # so it is not stopped between here and the question
                    return proc
            if proc:
                self._end(proc)                  # it ended by itself, and a wrapper may have left its server
            try:
                said = self.command() if callable(self.command) else self.command
                command, env = said if isinstance(said, tuple) else (said, self.env)
                proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
                                        start_new_session=True)     # a group of its own, so _end ends all of it
            except (OSError, ValueError) as e:
                raise Ended(f"the server could not be started: {e}") from e
            with self._lock:
                self._proc, self._kept = proc, {}
            if self._closed:                     # closed since the look above, by one that saw no server to end
                self._end(proc)
                raise Ended("the shared server is being stopped")
            threading.Thread(target=self._read, args=(proc,), daemon=True).start()
            try:
                said = self._ask(proc, "initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                                      "clientInfo": {"name": "claude-ops", "version": __version__}})
                if "error" in said:
                    raise Ended(f"the server refused to start: {said['error'].get('message')}")
                self._send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            except Ended:
                self._end(proc)
                raise
            # no event stream is offered, so nothing can be announced to a session later
            for offer in (said["result"].get("capabilities") or {}).values():
                if isinstance(offer, dict):
                    offer.pop("listChanged", None)
                    offer.pop("subscribe", None)
            with self._lock:
                self._kept["initialize"] = {"result": said["result"]}
            for method in [m for offer in (said["result"].get("capabilities") or {}) for m in LISTS.get(offer, ())]:
                listed = self._ask(proc, method, {})
                if "result" in listed:
                    with self._lock:
                        self._kept[method] = listed
            return proc

    def _send(self, proc: subprocess.Popen, msg: dict) -> None:
        line = json.dumps(msg).encode() + b"\n"     # before the lock, which is for the writing alone
        try:
            with self._write:
                proc.stdin.write(line)
                proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise Ended("the server ended before it could be asked") from e

    def _ask(self, proc: subprocess.Popen, method: str, params: dict | None) -> dict:
        """One request under an id of our own, since two sessions may use the same one."""
        mine, slot = next(self._ids), {"done": threading.Event(), "proc": proc}
        with self._lock:
            if not any(other["proc"] is proc for other in self._waiting.values()):
                self._alive, self._did, self._asked = self._clock(), None, None    # its silence counts from now
            self._waiting[mine] = slot
        try:
            msg = {"jsonrpc": "2.0", "id": mine, "method": method}
            if params is not None:
                msg["params"] = params
            self._send(proc, msg)
            if _ended(proc) and not slot["done"].wait(1):
                self._end(proc)
                raise Ended(f"the server ended (exit {proc.returncode})")
            if not slot["done"].wait(self.call_s):
                raise TimeoutError(f"the server gave no answer within {self.call_s:.0f} s")
        finally:
            with self._lock:
                self._waiting.pop(mine, None)
                self._used = self._clock()
        if "said" not in slot:
            raise Ended(_stuck(proc) or f"the server ended (exit {proc.returncode}) before it answered")
        return slot["said"]

    def _read(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            with self._lock:
                self._alive, self._asked = self._clock(), None
            try:
                msg = json.loads(line)
            except ValueError:
                continue                         # a line a server prints beside the protocol
            if not isinstance(msg, dict):
                continue
            if "method" in msg:
                changed = str(msg["method"]).split("/")       # notifications/tools/list_changed
                if changed[0] == "notifications" and changed[-1] == "list_changed":
                    with self._lock:
                        for method in LISTS.get(changed[1], ()):
                            self._kept.pop(method, None)
                elif "id" in msg:                # it asks the session something, and no session can be told apart
                    try:
                        self._send(proc, {"jsonrpc": "2.0", "id": msg["id"], "error": {
                            "code": -32601, "message": "a shared server cannot ask a session"}})
                    except Ended:
                        pass
                continue
            mine = msg.get("id")
            with self._lock:
                slot = self._waiting.get(mine) if isinstance(mine, int) else None
            if slot and slot["proc"] is proc:
                slot["said"] = {k: v for k, v in msg.items() if k in ("result", "error")}
                slot["done"].set()
        self._end(proc)                          # nothing more can be read from it, so end what is left of it now
        with self._lock:                         # it ended: nobody waits for an answer that cannot come
            for slot in self._waiting.values():
                if slot["proc"] is proc:
                    slot["done"].set()

    def _end(self, proc: subprocess.Popen) -> None:
        """End the server and everything it started: a command may be a wrapper (sh, npx) around the server.

        ⛔ A group is ended once, and its process is reaped only here. A number is the group's own while one of
        its processes is left or not yet reaped. After that the system may give it to something else, which a
        later signal would end."""
        with self._ending:
            if getattr(proc, "group_ended", False):
                return
            until = time.monotonic() + STOP_S
            alive = _signal_group(proc.pid, signal.SIGTERM)
            while alive and time.monotonic() < until:
                proc.poll()                      # a process that ended is in its group until it is reaped
                time.sleep(0.02)
                alive = _signal_group(proc.pid, 0)
            if alive:
                _signal_group(proc.pid, signal.SIGKILL)
            proc.wait()
            proc.group_ended = True
        with self._write:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def stop(self) -> None:
        """End the server now. What it said about itself is kept, and the next call starts it again."""
        with self._lock:
            proc = self._proc
        if proc:
            self._end(proc)                      # first, so that a start still waiting for its answer lets go
        with self._start:
            with self._lock:
                proc, self._proc = self._proc, None
            if proc:
                self._end(proc)

    def close(self) -> None:
        """End the server for good. A start under way is ended, and one that comes after this starts nothing."""
        self._closed = True                      # before stop, which waits for a start that did not see it
        self.stop()

    def stop_if_idle(self) -> bool:
        """End the server when nothing waits on it and nothing was asked for `idle_s`. True when it was ended."""
        with self._start:                        # no request can start or find it between the look and the end
            with self._lock:
                proc = self._proc
                if (not proc or _ended(proc) or self._waiting
                        or self._clock() - self._used < self.idle_s):
                    return False
                self._proc = None
            self._end(proc)
            return True

    def stop_if_stuck(self) -> bool:
        """End the server when a call waits on it and it showed no sign of life for `stuck_s`. True when it was ended.
        Call it a few times in that long.

        A sign of life is anything it writes, or any work of its processes. It is asked once whether it is there. A
        server that waits on something else (a web page, a lock) answers that. One that computes in the thread that
        reads its messages cannot, and its processor time moves. When the work cannot be read it is not ended, since
        nothing then tells it from one that computes.

        ⛔ It is asked once and not at each look. A server may read a question in one thread and be stuck in another,
        and reading it is work, so a second question would look like life.

        ⛔ And its silence counts from the question. One that was not asked, because somebody was writing to it at
        that moment, is asked at the next look. Only one whose input is full, so that it does not read, is ended
        without it. `stuck_s` of 0 ends none."""
        if self.stuck_s <= 0:
            return False
        with self._lock:
            proc, now = self._proc, self._clock()
            if (not proc or _ended(proc) or _stuck(proc) or now - self._alive < self.stuck_s / LOOKS
                    or not any(slot["proc"] is proc for slot in self._waiting.values())):
                return False
            ask = self._asked is None
            if ask:
                self._asked = now                # before it is sent, since the answer takes it back
        asked = self._ping(proc) if ask else True
        did = self._work(proc.pid)
        with self._lock:
            if not asked:
                self._asked = None
            if did is None or did != self._did:
                self._alive, self._did = max(self._alive, now), did
                return False
            if self._asked is None and asked is not False:
                return False                     # it wrote something since the look above, or was not asked yet
            quiet = now - max(self._alive, self._asked or self._alive)
            if quiet < self.stuck_s:
                return False
            proc.stuck = (f"the server showed no sign of life for {quiet:.0f} s, so it was ended. What this call asked "
                          "for may have been done. The next call starts the server again")
        self._end(proc)
        with self._lock:                         # here too, since something it started may hold its output open
            for slot in self._waiting.values():
                if slot["proc"] is proc:
                    slot["done"].set()
        return True

    def _ping(self, proc: subprocess.Popen) -> bool | None:
        """Ask the server whether it is there. True when it was asked, False when its input is full, and None when
        somebody was writing to it. Neither is waited for: a server that does not read would hold this up as well.
        The answer has an id nobody waits for, so it is only heard."""
        try:
            room = select.poll()
            room.register(proc.stdin, select.POLLOUT)
            if not room.poll(0):
                return False
            if not self._write.acquire(blocking=False):
                return None
            try:
                if not room.poll(0):
                    return False
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": next(self._ids), "method": "ping"}).encode() + b"\n")
                proc.stdin.flush()
                return True
            finally:
                self._write.release()
        except (OSError, ValueError):
            return None                          # it ended, which its reader sees

    # -- the messages -----------------------------------------------------------------------------

    def answer(self, msg: dict) -> dict | None:
        """One message from a session, and the answer to it. None for a notification or a response."""
        method, theirs = msg.get("method"), msg.get("id")
        if theirs is None or method is None:
            return None                          # a cancel names an id of the session's own, which tells nothing here
        if method == "ping":
            return {"jsonrpc": "2.0", "id": theirs, "result": {}}
        if method == DISCOVER:
            return {"jsonrpc": "2.0", "id": theirs, "error": {"code": -32601, "message": "method not found"}}
        outside = self._outside(msg.get("params")) if method == "tools/call" else None
        if outside:
            return {"jsonrpc": "2.0", "id": theirs, "error": {"code": -32602, "message": outside}}
        try:
            said = self._kept_or_asked(method, msg.get("params"))
        except (Ended, TimeoutError) as e:
            said = {"error": {"code": -32000, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": theirs, **said}

    def _outside(self, params: object) -> str | None:
        """Why a call's path is refused, or None. Links are followed, so one inside the folder leads nowhere else.
        Only a whole path is accepted, since the server may read any other (a.txt, ~/a.txt, file:///a.txt) in its own way."""
        given = params.get("arguments") if isinstance(params, dict) else None
        for name, folder in self.path_in.items() if isinstance(given, dict) else ():
            if name not in given:
                continue
            try:
                inside = (os.path.isabs(given[name])
                          and os.path.commonpath([os.path.realpath(given[name]), folder]) == folder)
            except (TypeError, ValueError, OSError):     # not a path at all
                inside = False
            if not inside:
                return f"{name} must be the whole path of a file in {folder}, since this server is shared"
        return None

    def _kept_or_asked(self, method: str, params: dict | None) -> dict:
        first_page = method in KEPT and not (params or {}).get("cursor")
        if first_page:
            with self._lock:
                if method in self._kept:
                    return self._kept[method]
        proc = self._running()
        if first_page:                           # starting it asked for both
            with self._lock:
                if method in self._kept:
                    return self._kept[method]
        # ⛔ never asked twice: a call the server took before it ended may have done its work already
        said = self._ask(proc, method, params)
        if first_page and "result" in said:
            with self._lock:
                if self._proc is proc:
                    self._kept[method] = said
        return said


def read_token(path: str) -> str:
    """The token in `path`, refused when anyone but its owner may read the file. A file that does not exist
    is made, with a new random token."""
    p = Path(path).expanduser()
    try:
        with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_hex(32) + "\n")
    except FileExistsError:
        pass
    if p.stat().st_mode & 0o077:
        raise ValueError(f"{p} can be read by others. Run chmod 600 on it")
    token = p.read_text().strip()
    if not token:
        raise ValueError(f"{p} is empty")
    return token


def in_plugin(command: list[str], plugin: str, installed: Path = config.PLUGINS) -> list[str]:
    """`command` with ${CLAUDE_PLUGIN_ROOT} replaced by the folder Claude Code installed `plugin` in."""
    try:
        root = json.loads(installed.read_text())["plugins"][plugin][0]["installPath"]
    except (KeyError, IndexError, TypeError, FileNotFoundError) as e:       # no file: no plugin was ever installed here
        raise ValueError(f"the plugin {plugin} is not installed: {installed} does not name it") from e
    return [part.replace("${CLAUDE_PLUGIN_ROOT}", root) for part in command]


def folders(given: dict, how: str) -> dict[str, str]:
    """{argument: folder}, refused when a folder is not a whole path. `how` says how one is written."""
    for name, folder in given.items():
        if not name or not isinstance(folder, str) or not os.path.isabs(os.path.expanduser(folder)):
            raise ValueError(f"{name}={folder}: write {how}, with the whole path of the folder")
    return given


#: what an entry of the file may say, and the kind of value it is
SETTINGS = {"command": str, "args": list, "env": dict, "definition": str, "plugin": str, "idle": (int, float),
            "call": (int, float), "stuck": (int, float), "warm": bool, "path_in": dict, "token_file": str}


def definition(name: str, entry: dict, parked: Path) -> tuple[list[str], dict[str, str]]:
    """The command of one entry and what it adds to the environment: its own, or that of a parked definition."""
    wanted = entry.get("definition", name)
    source = entry if "command" in entry else mcp_park.parked(parked).get(wanted)
    if source is None:
        raise ValueError(f"{name} has no command, and {parked} holds no server called {wanted}")
    if not source.get("command"):
        raise ValueError(f"{wanted} in {parked} is reached at an address, so there is no command to run")
    command = [str(part) for part in (source["command"], *(source.get("args") or []))]
    if entry.get("plugin"):
        command = in_plugin(command, entry["plugin"])
    return command, {**(source.get("env") or {}), **(entry.get("env") or {})}


def member(name: str, entry: object, parked: Path = mcp_park.PARKED) -> Shared:
    """The server one entry describes. ValueError says what is wrong with the entry."""
    if not isinstance(entry, dict):
        raise ValueError("write an object, {} when the parked definition says all")
    for key, value in entry.items():
        if key not in SETTINGS:
            raise ValueError(f"{key} is not a setting. There are {', '.join(SETTINGS)}")
        if not isinstance(value, SETTINGS[key]) or (isinstance(value, bool) and SETTINGS[key] is not bool):
            raise ValueError(f"{key} has a value of the wrong kind")
        if key in ("idle", "call", "stuck") and value < 0:
            raise ValueError(f"{key} is a number of seconds, so it is not below 0")
    definition(name, entry, parked)              # so that what is wrong now is said now

    def run() -> tuple[list[str], dict[str, str]]:
        command, adds = definition(name, entry, parked)
        return command, {**os.environ, **adds}

    return Shared(run, idle_s=entry.get("idle", IDLE_S), call_s=entry.get("call", CALL_S), stuck_s=entry.get("stuck", STUCK_S),
                  path_in=folders(entry.get("path_in", {}), '"path_in": {"ARG": "FOLDER"}'))


def refusing(why: str) -> mcp_http.Answer:
    """Answers each request with what is wrong, for a session that would otherwise only see that nothing is there."""
    return lambda msg: None if msg.get("id") is None or msg.get("method") is None else {
        "jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": why}}


class Shelf:
    """The servers a file lists: `routes` for mcp_http, `shared` by name, and `wrong` with what each bad entry says."""

    def __init__(self, path: str, parked: Path = mcp_park.PARKED):
        said = json.loads(Path(path).expanduser().read_text())
        if not isinstance(said, dict) or not isinstance(said.get("servers"), dict) or not said["servers"]:
            raise ValueError(f'{path}: write {{"servers": {{"NAME": {{...}}}}}}')
        extra = set(said) - {"listen", "token_file", "servers"}
        if extra:
            raise ValueError(f"{path}: {', '.join(sorted(extra))} is not a setting. There are listen, token_file, servers")
        self.listen = said.get("listen")
        self.routes: dict[str, mcp_http.Route] = {}
        self.shared: dict[str, Shared] = {}
        self.wrong: dict[str, str] = {}
        self.warm = [name for name, entry in said["servers"].items() if isinstance(entry, dict) and entry.get("warm") is True]
        for name, entry in said["servers"].items():
            if not name or not all(c.isalnum() or c in "-_." for c in name):
                raise ValueError(f"{path}: {name!r} is part of an address, so write letters, digits, - _ and . alone")
            # ⛔ a token that cannot be read stops the whole program: without it the server would answer anybody
            kept = (entry.get("token_file") if isinstance(entry, dict) else None) or said.get("token_file")
            token = read_token(kept) if kept else None
            try:
                self.shared[name] = member(name, entry, parked)
                answer = self.shared[name].answer
            except (OSError, ValueError) as e:
                self.wrong[name] = str(e)
                answer = refusing(f"the shared server {name} is not set up: {e}")
            self.routes[f"/{name}/mcp"] = mcp_http.Route(answer, token)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops mcp-share", allow_abbrev=False,
                                 description="run one copy of a stdio MCP server for every session, while it is used")
    ap.add_argument("--listen", metavar="HOST:PORT", help=f"where to listen ({LISTEN})")
    ap.add_argument("--config", metavar="FILE", help="run the servers this JSON file lists, each at /NAME/mcp of one address")
    ap.add_argument("--check", action="store_true", help="say what is wrong in the --config file, and start nothing")
    ap.add_argument("--idle", type=float, default=IDLE_S, metavar="S",
                    help="stop the server after this many seconds without a request (%(default)s)")
    ap.add_argument("--call", type=float, default=CALL_S, metavar="S", help="longest one call may take (%(default)s)")
    ap.add_argument("--stuck", type=float, default=STUCK_S, metavar="S",
                    help="end the server when a call waits and it shows no sign of life for this long, 0 for never (%(default)s)")
    ap.add_argument("--token-file", metavar="FILE", help="a file with the token each request must carry, made if it does not exist")
    ap.add_argument("--plugin", metavar="NAME@MARKETPLACE",
                    help="the plugin whose folder ${CLAUDE_PLUGIN_ROOT} in the command stands for")
    ap.add_argument("--path-in", action="append", default=[], metavar="ARG=FOLDER",
                    help="refuse a tool call whose argument ARG is a path outside FOLDER (may be given more than once)")
    ap.add_argument("--warm", action="store_true",
                    help="start the server at once, for one that needs longer to start than a session waits to connect")
    argv = list(sys.argv[1:] if argv is None else argv)
    cut = argv.index("--") if "--" in argv else len(argv)
    a, command = ap.parse_args(argv[:cut]), argv[cut + 1:]
    if a.config and command:
        ap.error("a --config file names each server's command, so write none after --")
    if a.config:
        given = [f"--{o.replace('_', '-')}" for o in ("idle", "call", "stuck", "token_file", "plugin", "path_in", "warm")
                 if getattr(a, o) != ap.get_default(o)]
        if given:
            ap.error(f"write {', '.join(given)} in the --config file, where each server has its own")
        return _serve_shelf(a.config, a.listen, a.check)
    if a.check:
        ap.error("--check reads a --config file")
    if not command:
        ap.error("name the server's command after --")
    try:
        host, port = mcp_http.listen_at(a.listen or LISTEN)
        if not a.token_file and not mcp_http.loopback(host):
            raise ValueError(f"{host} can be reached from other machines, so name a --token-file")
        if a.stuck < 0:
            raise ValueError(f"--stuck {a.stuck:g}: write a number of seconds, or 0 to never end a server that hangs")
        path_in = folders(dict(given.partition("=")[::2] for given in a.path_in), "--path-in ARG=FOLDER")
        token = read_token(a.token_file) if a.token_file else None
    except (OSError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    run = (lambda: in_plugin(command, a.plugin)) if a.plugin else command
    shared = Shared(run, idle_s=a.idle, call_s=a.call, path_in=path_in, stuck_s=a.stuck)
    return _serve(shared.answer, {"": shared}, [""] if a.warm else [], host, port, token)


def _serve_shelf(path: str, listen: str | None, check: bool) -> int:
    """Run the servers of a file, or only say what is wrong in it."""
    try:
        shelf = Shelf(path)
        host, port = mcp_http.listen_at(listen or shelf.listen or LISTEN)
        open_ = [name for name in shelf.routes if not shelf.routes[name].token]
        if open_ and not mcp_http.loopback(host):
            raise ValueError(f"{host} can be reached from other machines, so name a token_file")
    except (OSError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    for name, why in shelf.wrong.items():
        print(f"{name}: not set up: {why}", file=sys.stderr, flush=True)
    if check:
        return 1 if shelf.wrong else 0
    return _serve(shelf.routes, shelf.shared, [name for name in shelf.warm if name in shelf.shared], host, port)


def _tend(name: str, shared: Shared, stop: threading.Event, warm: bool) -> list[Callable[[], None]]:
    """What runs beside one server: its stop when it is idle, its end when it hangs, and its first start."""
    def say(what: str) -> None:
        print(f"{name}: {what}" if name else what, file=sys.stderr, flush=True)

    def watch() -> None:
        while not stop.wait(max(1.0, min(60.0, shared.idle_s / 4))):
            if shared.stop_if_idle():
                say("stopped the server: nothing asked for it")

    def look() -> None:                          # apart from watch, which waits for a server that is starting
        while not stop.wait(max(0.1, shared.stuck_s / LOOKS)):
            if shared.stop_if_stuck():
                say("ended the server: a call waited and it showed no sign of life")

    def first() -> None:
        began, wrong = time.monotonic(), shared.warm()
        if not stop.is_set():
            say(f"not started yet: {wrong}" if wrong else f"started the server in {time.monotonic() - began:.1f} s")

    return [watch, *([look] if shared.stuck_s else []), *([first] if warm else [])]


def _serve(answer: mcp_http.Answer | dict[str, mcp_http.Route], servers: dict[str, Shared], warm: list[str],
           host: str, port: int, token: str | None = None) -> int:
    """Answer requests until a signal says to stop, and end every server then."""
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())

    def ready(at: int) -> None:                  # only now, since an address in use needs no server
        for path in answer if isinstance(answer, dict) else ("/mcp",):
            print(f"listening on http://{host}:{at}{path} (pid {os.getpid()})", file=sys.stderr, flush=True)
        for name, shared in servers.items():
            for each in _tend(name, shared, stop, name in warm):
                threading.Thread(target=each, daemon=True).start()

    try:
        return mcp_http.serve(answer, host, port, token=token, stop=stop, ready=ready)
    except OSError as e:
        print(f"refused: {host}:{port} cannot be used: {e}", file=sys.stderr)
        return 1
    finally:
        ends = [threading.Thread(target=shared.close) for shared in servers.values()]
        for each in ends:                        # together, since each may take STOP_S to end
            each.start()
        for each in ends:
            each.join()


if __name__ == "__main__":
    raise SystemExit(main())
