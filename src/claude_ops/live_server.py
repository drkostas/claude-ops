"""live_server.py: an MCP server that takes its own new version while the session goes on.

A session starts its stdio MCP servers once and keeps them. When the code of a server changes, the session goes on with the
old code until it is started again, and a restart reads the whole conversation again. This module lets the server
replace itself between two calls, on the same line to the session:

    from claude_ops import live_server
    live_server.run(lambda: build().run(), roots=["/path/to/the/checkout"])

`roots` are the git checkouts the server's code comes from, and their commits are its version. When a request arrives
while no other one is open, and a checkout stands on another commit than the one that was loaded, then

  1. the new version is started once beside the old one and must answer the handshake and list its tools (once for each
     version, all servers of the machine share the answer). When it cannot, the old one goes on, and `refused` says why.
  2. this process becomes the new version (os.execv). It keeps its process id and its line to the session, and it starts
     with fresh memory, so no old module stays beside a new one.
  3. the handshake of the session is given to the new version again, unseen by the session, and then the request.
  4. the session is told that the list of tools changed, only when it did.

A request that is open ends on the version it began with. A request that waits is answered by the new one. While git is still
writing a checkout (its index.lock is there), the version counts as unknown and nothing changes.

When the new version proved itself and then does not load (another change arrived in that second), it is loaded again
until it does. A request waits with it for a minute and is answered with an error then, and the other servers of the machine
stay on their version meanwhile. When this process cannot be replaced at all (a full disk, an interpreter that is gone for a
moment), the old version goes on. So the line to the session is never closed by a change, and a server whose session has
ended ends too.

It works on the lines of the stdio transport, so any MCP library can stand behind it, and it needs none itself.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import runpy
import select
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from claude_ops import proclist

#: names the inherited file that holds what the version before this one knew
ENV_KEPT = "CLAUDE_OPS_LIVE_SERVER"
#: set while a new version is only tried: run() then serves plainly and changes nothing, and says through the file with this
#: number that it was reached
ENV_TRIAL = "CLAUDE_OPS_LIVE_TRIAL"
#: where the servers say which version they run, and what a trial answered
STATE = Path(os.environ.get("CLAUDE_OPS_LIVE_SERVER_STATE") or Path.home() / ".local/state/claude-ops/live-server")
#: how long a trial may take. A busy machine needs a minute for what takes a second otherwise
TRIAL_S = 120.0
#: a version that failed its trial is tried again after this, since a busy machine can fail a good one
AGAIN_S = 600.0
#: a checkout that moved this short before the first start may have moved while the code was being loaded
JUST_MOVED_S = 30.0
#: the wait before a version that did not load is loaded again, doubled each time up to the second number
RETRY_S = (0.5, 30.0)
#: how long a request waits for a version that does not load before it is answered with an error
PATIENCE_S = 60.0
#: after this process could not be replaced, the old version goes on at least this long
BLOCKED_S = 60.0
OWN_ID = "claude-ops-live-server"
_SHA = re.compile(r"[0-9a-f]{40,64}")


# --- the version -------------------------------------------------------------------------------------------------------

def _git_dir(root: Path) -> Path:
    dot = root / ".git"
    if dot.is_dir():
        return dot
    return (root / dot.read_text().removeprefix("gitdir:").strip()).resolve()


def head(root: str | os.PathLike) -> str | None:
    """The commit a checkout stands on, or None when that cannot be said, and while git is writing it."""
    try:
        git = _git_dir(Path(root))
        if (git / "index.lock").exists():
            return None
        said = (git / "HEAD").read_text().strip()
        if said.startswith("ref: "):
            ref, common = said[5:], git
            if (git / "commondir").exists():
                common = (git / (git / "commondir").read_text().strip()).resolve()
            loose = next((d / ref for d in (git, common) if (d / ref).is_file()), None)
            if loose is not None:
                said = loose.read_text().strip()
            else:
                rows = (common / "packed-refs").read_text().splitlines()
                said = next((r.split(" ", 1)[0] for r in rows if r.endswith(" " + ref)), "")
    except (OSError, UnicodeDecodeError):
        return None
    return said if _SHA.fullmatch(said) else None


def version(roots: Iterable[str | os.PathLike]) -> str | None:
    """The commits of every checkout in one line, or None while one of them is unknown."""
    heads = [head(r) for r in roots]
    return " ".join(heads) if heads and all(heads) else None      # type: ignore[arg-type]


def _just_moved(roots: Iterable[str], now: float) -> bool:
    for r in roots:
        try:
            if now - (_git_dir(Path(r)) / "HEAD").stat().st_mtime < JUST_MOVED_S:
                return True
        except OSError:
            return True
    return False


# --- what others may read ----------------------------------------------------------------------------------------------

def _write(path: Path, value: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".new-")
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
        os.replace(tmp, path)
    except OSError:
        pass                                      # a note for others never stops a server


def _read(path: Path) -> dict:
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def running(state: Path | None = None) -> list[dict]:
    """Every live server that runs now, as {"pid", "ppid", "program", "version", "changes", "since"}. `ppid` is the session
    that started it. The note of a process that is gone is removed."""
    out = []
    for path in sorted(((state or STATE) / "servers").glob("*.json")):
        got = _read(path)
        if proclist.alive(got.get("pid")):
            out.append(got)
        else:
            path.unlink(missing_ok=True)
    return out


def refused(state: Path | None = None) -> list[dict]:
    """The programs whose newest trial failed, as {"program", "version", "why", "at", "since"}. `at` is the newest failure, and
    `since` the first one after the last good version, so it says for how long new versions are refused. A good trial ends it."""
    got = [_read(p) for p in sorted(((state or STATE) / "trials").glob("*.json"))]
    return [{k: g.get(k) for k in ("program", "version", "why", "at", "since")} for g in got if g and not g.get("ok")]


def _trials(state: Path, program: list[str]) -> Path:
    """The file that holds what the newest trial of this program said, one for all servers of the machine."""
    return state / "trials" / (hashlib.sha256(json.dumps(program).encode()).hexdigest()[:16] + ".json")


def _said(path: Path, program: list[str], version_: str, why: str) -> None:
    """Write what became of `version_`: `why` it was refused, or "" for a good one."""
    now, before = time.time(), _read(path)
    since = before.get("since") if why and before and not before.get("ok") else now if why else None
    _write(path, {"program": program, "version": version_, "ok": not why, "why": why, "at": now, "since": since or now})


@contextlib.contextmanager
def _alone(path: Path):
    """True for the one server that may try now, False while another one does. The place is free again when its holder ends."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        f = open(path.with_suffix(".lock"), "w")  # noqa: SIM115 - closed below, which lets go of the place
    except OSError:
        yield True                                # no place can be kept here, so nobody waits for one
        return
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


# --- the program -------------------------------------------------------------------------------------------------------

def _started_as() -> list[str]:
    """The command line of this process, python's own options with it."""
    if hasattr(sys, "orig_argv"):
        return list(sys.orig_argv)
    spec = getattr(sys.modules["__main__"], "__spec__", None)     # python 3.9 does not keep it
    options = subprocess._args_from_interpreter_flags()           # type: ignore[attr-defined]
    return [sys.executable, *options, *(["-m", spec.name] if spec else [sys.argv[0]]), *sys.argv[1:]]


def _program(argv: list[str]) -> list[str]:
    """What python was given to run, without the options before it and without this module in front of it."""
    rest = argv[1:]
    while rest and rest[0].startswith("-") and rest[0] not in ("-m", "-c"):
        rest = rest[2:] if rest[0] in ("-W", "-X") else rest[1:]
    if rest[:2] == ["-m", "claude_ops.live_server"]:
        rest = rest[2:]
    return rest


def _options(argv: list[str]) -> list[str]:
    n = len(argv) - 1
    program = _program(argv)
    head_ = argv[1:1 + n - len(program)]
    return head_[:-2] if head_[-2:] == ["-m", "claude_ops.live_server"] else head_


def _message(line: bytes) -> dict:
    try:
        got = json.loads(line)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _tools_digest(answer: dict) -> str:
    tools = (answer.get("result") or {}).get("tools") or []
    return hashlib.sha256(json.dumps(sorted(tools, key=lambda t: str(t.get("name"))), sort_keys=True).encode()).hexdigest()


def _lines(fd: int, rest: bytes = b""):
    """The whole lines that arrive on `fd`, each with what was read behind it."""
    while True:
        line, sep, after = rest.partition(b"\n")
        if sep:
            rest = after
            if line.strip():
                yield line, rest
            continue
        got = os.read(fd, 1 << 16)
        if not got:
            if rest.strip():
                yield rest, b""
            return
        rest += got


def _put(fd: int, line: bytes) -> None:
    data = memoryview(line + b"\n")
    while data:
        data = data[os.write(fd, data):]


def trial(program: list[str], options: list[str], timeout: float = TRIAL_S) -> str:
    """"" when this version starts, answers the handshake, lists its tools and has called run(), else why it does not. One that
    serves without run() would wait for a handshake that the session does not send again."""
    say = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": OWN_ID, "version": "1"}}},
           {"jsonrpc": "2.0", "method": "notifications/initialized"},
           {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    try:
        err, reached = tempfile.TemporaryFile(), tempfile.TemporaryFile()
    except OSError as e:
        return f"it could not be tried: {e}"
    env = {**{k: v for k, v in os.environ.items() if k != ENV_KEPT}, ENV_TRIAL: str(reached.fileno())}
    with err, reached:
        try:
            p = subprocess.Popen([sys.executable, *options, *program], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=err, env=env, pass_fds=(reached.fileno(),))
        except OSError as e:
            return f"it could not be started: {e}"
        late = threading.Timer(timeout, p.kill)
        late.start()
        listed = None
        try:
            for m in say:
                _put(p.stdin.fileno(), json.dumps(m).encode())
            for line, _rest in _lines(p.stdout.fileno()):
                if _message(line).get("id") == 2:
                    listed = _message(line)
                    break
        except OSError:
            pass                                  # it ended while it was asked, and its own words say why
        finally:
            in_time = late.is_alive()
            late.cancel()
            p.kill()
            p.wait()
            p.stdin.close()
            p.stdout.close()
        if listed is not None and isinstance((listed.get("result") or {}).get("tools"), list):
            return "" if os.fstat(reached.fileno()).st_size else "it does not call live_server.run() any more"
        if not in_time:
            return f"it did not list its tools within {timeout:.0f} s"
        err.seek(0)
        said = [w for w in err.read().decode(errors="replace").splitlines() if w.strip()]
        return said[-1][:300] if said else "it ended without a word" if listed is None else "it could not list its tools"


class _Line:
    """What stands between the session (`client_in`, `client_out`) and the server's own standard input and output."""

    def __init__(self, roots: list[str], state: Path, kept: dict, allow: Callable[[], bool] | None = None):
        self.roots, self.state, self.kept, self.allow = roots, state, kept, allow
        self.program, self.options = _program(_started_as()), _options(_started_as())
        self.version = kept.get("wanted") if kept else None if _just_moved(roots, time.time()) else version(roots)
        self.changes = int(kept.get("changes", 0))
        self.tools: str | None = kept.get("tools")
        self.hello: str | None = kept.get("hello")          # the session's own handshake, for the next version
        self.serves: bool | None = None                     # whether this version serves, or is loaded again (settled)
        self.fault = ""                                     # what failed last while it decided about a change
        self.not_before = 0.0                               # no other change before this moment (time.monotonic)
        self.lock = threading.Lock()
        self.open: dict[str, str] = {}                      # {id of a request: its method}
        self.hidden: dict[str, dict | None] = {}            # the requests of this module: {id: the answer}
        self.answered = threading.Condition(self.lock)

    # the four ends -------------------------------------------------------------------------------------------------
    def take_over(self) -> None:
        """Stand between the session and the server's file descriptors 0 and 1."""
        self.client_in, self.client_out = os.dup(0), os.dup(1)
        r, self.server_in = os.pipe()
        self.server_out, w = os.pipe()
        os.dup2(r, 0)
        os.dup2(w, 1)
        os.close(r)
        os.close(w)

    def settled(self, serves: bool) -> bool:
        """Whether this version serves. The first word counts, so it is never loaded again and reading the session at once."""
        with self.lock:
            if self.serves is None:
                self.serves = serves
            return self.serves

    def proved(self) -> None:
        """This version did not load at first, which held the other servers back. It serves now, so they may follow."""
        path = _trials(self.state, self.program)
        got = _read(path)
        if got.get("version") == self.version and not got.get("ok"):
            _said(path, self.program, got["version"], "")

    def note(self) -> None:
        _write(self.state / "servers" / f"{os.getpid()}.json",
               {"pid": os.getpid(), "ppid": os.getppid(), "program": self.program, "version": self.version,
                "changes": self.changes, "since": time.time()})

    # from the server to the session --------------------------------------------------------------------------------
    def outward(self) -> None:
        global _HOLDS
        for line, _rest in _lines(self.server_out):
            got = _message(line)
            ref = json.dumps(got.get("id"))
            answer = "id" in got and "method" not in got
            with self.lock:
                if answer and ref in self.hidden:
                    self.hidden[ref] = got
                    self.answered.notify_all()
                    continue
                method = self.open.get(ref) if answer else None
            if method == "initialize" and isinstance(got.get("result"), dict):
                caps = got["result"].setdefault("capabilities", {})
                if isinstance(caps.get("tools"), dict):     # the session listens for a new list only when it is announced
                    caps["tools"]["listChanged"] = True
                    line = json.dumps(got).encode()
            if method == "tools/list":
                self.tools = _tools_digest(got)
                listed = (got.get("result") or {}).get("tools") or []
                _HOLDS = _HOLDS or any(t.get("outputSchema") is not None for t in listed)
            try:
                _put(self.client_out, line)
            except OSError:
                return                                      # the session is gone
            if answer:
                with self.lock:                             # after it was written, so a change never loses an answer
                    self.open.pop(ref, None)

    def ask(self, message: dict, timeout: float) -> dict | None:
        """One request of this module's own to the server, which the session never sees."""
        ref = json.dumps(message["id"])
        with self.lock:
            self.hidden[ref] = None
        _put(self.server_in, json.dumps(message).encode())
        with self.lock:
            self.answered.wait_for(lambda: self.hidden[ref] is not None, timeout)
            return self.hidden.pop(ref)

    # from the session to the server --------------------------------------------------------------------------------
    def inward(self) -> None:
        rest = b""
        try:
            if self.kept:
                rest = base64.b64decode(self.kept.get("rest", ""))
                if not self.greet() or not self.settled(True):
                    return                                  # run() loads it again
                self.proved()
            self.settled(True)
            self.note()
            for line, rest in _lines(self.client_in, rest):
                got = _message(line)
                if "method" in got and "id" in got:
                    if self.wants():
                        self.become(line + b"\n" + rest)
                    if got["method"] == "initialize":
                        self.hello = line.decode()
                    with self.lock:
                        self.open[json.dumps(got["id"])] = got["method"]
                _put(self.server_in, line)
        except OSError:
            pass                                            # the server ended first
        finally:
            os.close(self.server_in)                        # the server reads the end, and stops by itself

    def greet(self) -> bool:
        """Give the new version the session's handshake, and tell the session when its tools are others now."""
        if self.hello is None:
            return True
        if self.ask({**json.loads(self.hello), "id": f"{OWN_ID}-hello"}, TRIAL_S) is None:
            return False
        _put(self.server_in, b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        listed = self.ask({"jsonrpc": "2.0", "id": f"{OWN_ID}-tools", "method": "tools/list"}, TRIAL_S)
        if listed is None or "result" not in listed:
            return False
        if self.tools is not None and _tools_digest(listed) != self.tools:
            _put(self.client_out, b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}')
        return True

    # the change ----------------------------------------------------------------------------------------------------
    def wants(self) -> bool:
        """due(), and whatever fails while it decides means that this server stays as it is. It is said once, not at each call.
        An error that left here would end the thread that reads the session, and the session would lose its tools."""
        try:
            return self.due()
        except Exception as e:                              # noqa: BLE001 - `allow` is the program's own code
            if repr(e) != self.fault:
                self.fault = repr(e)
                print(f"live_server: it could not decide about a new version, and the old one goes on: {e!r}", file=sys.stderr)
            return False

    def due(self) -> bool:
        """Whether this process should become another version now: no request is open and the new one proved itself."""
        with self.lock:
            if self.open or self.hello is None or time.monotonic() < self.not_before:
                return False
        now = version(self.roots)
        if now is None or now == self.version or not (self.allow is None or self.allow()):
            return False
        path = _trials(self.state, self.program)
        said = self.said(path, now)
        if said is not None:
            return said
        with _alone(path) as mine:                          # a whole machine calls at once after a release
            if not mine:
                return False                                # another server tries it now, and this one goes on meanwhile
            said = self.said(path, now)
            if said is not None:
                return said
            why = trial(self.program, self.options)
            if version(self.roots) != now:
                return False                                # it moved during the trial, so the trial says nothing
            _said(path, self.program, now, why)
        if why:
            print(f"live_server: the new version was not taken, and the old one goes on: {why}", file=sys.stderr)
        return not why

    @staticmethod
    def said(path: Path, now: str) -> bool | None:
        """What the trial of this version answered, or None when nobody tried it or its refusal is old."""
        got = _read(path)
        if got.get("version") == now and (got.get("ok") or time.time() - float(got.get("at") or 0) < AGAIN_S):
            return bool(got.get("ok"))
        return None

    def become(self, rest: bytes) -> None:
        """Become the version that is on disk now. `rest` is everything the session sent that nobody answered yet. It returns
        only when this process cannot be replaced, and then the old version goes on."""
        try:
            _again({"rest": base64.b64encode(rest).decode(), "hello": self.hello, "tools": self.tools, "roots": self.roots,
                    "changes": self.changes + 1, "holds": _HOLDS, "state": str(self.state), "since": time.time()},
                   self.program, self.options, (self.client_in, self.client_out))
        except OSError as e:
            self.not_before = time.monotonic() + BLOCKED_S
            print(f"live_server: this process could not be replaced, and the old version goes on: {e}", file=sys.stderr)


def _again(kept: dict, program: list[str], options: list[str], ends: tuple[int, int] = (0, 1)) -> None:
    """Replace this process by the program as it is on disk now, and hand it `kept` in a file that has no name.

    `ends` are the session's two ends, handed over by number. Put on 0 and 1 already here, they would end the old server's
    blocked read, and it would leave as if the session had ended, before the new version was there."""
    with tempfile.TemporaryFile() as f:
        try:
            f.write(json.dumps({**kept, "program": program, "options": options, "ends": ends}).encode())
            f.seek(0)
            for fd in (f.fileno(), *ends):
                os.set_inheritable(fd, True)
            os.environ[ENV_KEPT] = str(f.fileno())
            sys.stderr.flush()
            os.execv(sys.executable, [sys.executable, *options, "-m", "claude_ops.live_server", *program])
        finally:                                            # only reached when it could not be replaced
            os.environ.pop(ENV_KEPT, None)
            for fd in ends:
                os.set_inheritable(fd, False)


_KEPT: dict = {}
#: what holds_schema() says. It is set before the program is loaded and only ever goes True, so it is right at any moment
_HOLDS = False


def _take_kept() -> dict:
    fd = os.environ.pop(ENV_KEPT, "")
    if not fd:
        return {}
    with os.fdopen(int(fd), "rb") as f:
        kept = json.loads(f.read())
    for end, at in zip(kept.pop("ends"), (0, 1)):
        if end != at:
            os.dup2(end, at)
            os.close(end)
    return kept


def _heard(fd: int, timeout: float) -> tuple[bytes, bool]:
    """What the session sent within `timeout`, and whether it is gone. It returns at once when either is known."""
    if not select.select([fd], [], [], timeout)[0]:
        return b"", False
    try:
        got = os.read(fd, 1 << 16)
    except OSError:
        return b"", True
    return got, not got


def _hold(rest: bytes, out: int, give_up: bool) -> bytes:
    """Answer what can be answered while no version serves: a ping always, any request with an error once it waited long
    enough. What is left waits for the new version."""
    whole, sep, part = rest.rpartition(b"\n")
    left = []
    for line in whole.split(b"\n") if sep else []:
        got = _message(line)
        if "id" in got and got.get("method") == "ping":
            _put(out, json.dumps({"jsonrpc": "2.0", "id": got["id"], "result": {}}).encode())
        elif "id" in got and "method" in got and give_up:
            _put(out, json.dumps({"jsonrpc": "2.0", "id": got["id"], "error": {"code": -32000, "message":
                 "The server is taking a new version, and that does not load yet. Call again in a minute."}}).encode())
        elif line.strip():
            left.append(line + b"\n")
    return b"".join(left) + part


def _load_again(kept: dict, why: BaseException | str, ends: tuple[int, int] = (0, 1), *, moved: bool = False) -> None:
    """Load the version on disk again after a wait, until it loads or the session is gone. It never returns.

    While one server fails here, the others stay on the version they have (the trial's answer is taken back), unless the code
    only `moved` while it was loaded."""
    kept = dict(kept)
    program, options, wanted = kept.pop("program"), kept.pop("options"), kept.pop("wanted", None)
    state, rest, tries = Path(kept["state"]), base64.b64decode(kept["rest"]), int(kept.get("tries", 0))
    if wanted and not moved and kept.get("refused") != wanted:
        # once for each version: written at every try it would never grow old, and a server with a fault of its own would
        # hold every other one back as long as its session lives
        _said(_trials(state, program), program, wanted, f"it answered its trial and then did not load: {why!r}"[:300])
        kept["refused"] = wanted
    while True:
        wait = min(RETRY_S[0] * 2 ** min(tries, 10), RETRY_S[1])
        tries += 1
        print(f"live_server: the new version did not load ({why!r}), it is loaded again in {wait:g} s", file=sys.stderr)
        end = time.monotonic() + wait
        while (left := end - time.monotonic()) > 0:
            more, gone = _heard(ends[0], left)
            try:
                rest = _hold(rest + more, ends[1], gone or time.time() - kept["since"] > PATIENCE_S)
            except OSError:
                gone = True
            if gone:                                        # nobody is left to serve, and nobody else would end this process
                (state / "servers" / f"{os.getpid()}.json").unlink(missing_ok=True)
                sys.stderr.flush()
                os._exit(0)
        try:
            _again({**kept, "rest": base64.b64encode(rest).decode(), "tries": tries}, program, options, ends)
        except OSError as e:
            why = e


def begun() -> bool:
    """Whether this process took over from an older version of the program, or is tried for that. A program that calls run()
    only for some sessions still has to call it then, because the session's handshake waits here and will not come again."""
    return bool(_KEPT) or ENV_TRIAL in os.environ


def holds_schema() -> bool:
    """Whether the session may hold a tool's `outputSchema` from an earlier list of tools. It then still asks for
    structured content in that tool's answers, whatever this version declares. It is False where run() never served."""
    return _HOLDS


def run(start: Callable[[], object], *, roots: Iterable[str | os.PathLike], state: Path | None = None,
        allow: Callable[[], bool] | None = None) -> None:
    """Serve with `start` (it reads standard input until its end), and take each new version of `roots` between two calls.

    `allow` is asked before a new version is taken, and while it answers False or fails, this server stays as it is. So a
    running server can be told to stop changing without a new version of itself."""
    if ENV_TRIAL in os.environ:
        with contextlib.suppress(OSError, ValueError):
            os.write(int(os.environ[ENV_TRIAL]), b"reached")
        start()
        return
    where = [str(r) for r in roots]
    kept = dict(_KEPT)
    _KEPT.clear()
    if kept and version(where) != kept.get("wanted"):
        # it moved while this one was loaded, so old and new modules may stand beside each other here
        _load_again(kept, "the code changed while it was loaded", moved=True)
    line = _Line(where, Path(state or STATE), kept, allow)
    line.take_over()
    out = threading.Thread(target=line.outward, daemon=True)
    into = threading.Thread(target=line.inward, daemon=True)
    out.start()
    into.start()
    why: BaseException | str = "it ended before it answered the handshake"
    try:
        start()
    except Exception as e:                                  # noqa: BLE001 - a version that cannot start is loaded again
        why = e
        if not kept or line.settled(False):
            raise
    finally:
        if kept and not line.settled(False):
            _load_again(kept, why, (line.client_in, line.client_out))
        if not sys.stdout.closed:                           # a library may have closed it with its transport
            sys.stdout.flush()
        os.dup2(2, 1)                                       # the end of the server's output, so the last answers are passed on
        out.join(timeout=5)
        (line.state / "servers" / f"{os.getpid()}.json").unlink(missing_ok=True)


def main() -> None:
    """`python -m claude_ops.live_server -m <module>` or `<script>`: how a server that changed is started, by itself."""
    global _HOLDS
    kept = _take_kept()
    program = sys.argv[1:]
    if not program:
        raise SystemExit("usage: python -m claude_ops.live_server (-m <module> | <script>) [args...]")
    if kept:
        _KEPT.update(kept, wanted=version(kept["roots"]))
        _HOLDS = bool(kept.get("holds", True))              # a version that does not say may have listed one
    try:
        if kept and _KEPT["wanted"] is None:
            _load_again(_KEPT, "git is still writing the code", moved=True)
        if program[0] == "-m":
            sys.argv = program[1:]
            runpy.run_module(program[1], run_name="__main__", alter_sys=True)
        else:
            sys.argv = program
            sys.path.insert(0, str(Path(program[0]).resolve().parent))
            runpy.run_path(program[0], run_name="__main__")
    except Exception as e:                                  # noqa: BLE001 - whatever stops the load
        if not kept or not _KEPT:                           # run() was reached: it is the server's own error
            raise
        _load_again(_KEPT, e)


if __name__ == "__main__":
    from claude_ops import live_server as _me               # one module, not this copy and another
    _me.main()
