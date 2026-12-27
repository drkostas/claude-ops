"""Start a program in a box that macOS keeps closed, and prove that it is closed.

A test copy of an application often holds the code that sends real mail, answers real people and moves
real devices. A check in each of those places ("is this the test database?") works until somebody adds
a new place and forgets it. The box turns that round. It refuses everything that it does not name, for
the program and for every program that one starts, and macOS enforces it, so no code has to ask.

    box = Box(programs=python_programs(), read=["/path/to/app"], write=["/path/to/run"],
              sockets=["/tmp/.s.PGSQL.5432"], listen=[8080])
    p = start(box, [sys.executable, "-m", "app.server"], cwd="/path/to/app", env={"APP_DB": "copy"})

What a box names. `programs` may start (a file, or a folder for all in it). `read` may be read and
loaded, and `write` read and written. `sockets` are socket files it may connect to. `listen` are the
ports of this Mac on which it may listen and which it may reach, and `reach` are ports it may only
reach. `answer` are socket files on which it may listen itself. `services` are names of macOS services
it may ask. `browser` adds what a Chromium without a window needs to run (start it with --no-sandbox,
since a box cannot hold the browser's own). `https` lets it look up names and
reach port 443 of every other machine, for a program that reads web pages. `database` adds the shared memory and the semaphores that a
database server such as PostgreSQL needs.
The rest of the network, other files, other programs, the keychain and other apps are refused.
The environment is not handed on either, because it often holds keys. The child gets PATH, HOME, LANG
and TMPDIR (in the first `write` folder), and what `env` names.

`prove` shows that a box holds. It makes the same harmless attempts twice, outside the box and in it.
An attempt that fails outside as well proves nothing, so it is reported as "not proved" and never as
closed. Nothing is sent to anybody: the attempts go to listeners and files that `prove` made itself.

⚠️ A server that the box may reach stands outside it and acts with its own rights. A database server
on which the box signs in as an administrator can start programs for it, for example. Start that server
in a box of its own, or give the first box an account there that may not.

⚠️ macOS knows only two places in a network rule, this Mac and everywhere. So a box with `https` can also reach
port 443 of the machines at home, a router for example. And it can send out whatever it may read, so name
in `read` only what may leave this Mac.

⚠️ macOS cannot say whose shared memory and semaphores a program may touch, so a box with `database` can
disturb another database server of the same user. Put the database server alone in such a box, and what
talks to it in another one.

It uses sandbox-exec, which is part of macOS. Apple calls that command deprecated and gives no date, so
run `prove` before a run that relies on the box, not only once.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import plistlib
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
#: folders that hold too much to be named as a whole, because a box that names one is open
TOO_WIDE = ("/", "/Users", "/Volumes", "/private", "/private/tmp", "/private/var", "/tmp", "/var", "/usr", "/usr/bin", "/bin",
            "/sbin", "/usr/sbin")
_USER_TEMP_DIR = 65537   # _CS_DARWIN_USER_TEMP_DIR of unistd.h, which Python does not know by its name
#: What a database server needs beside its files (PostgreSQL 17 starts and works with these two and with neither alone).
_DATABASE = ["(allow ipc-sysv-shm)", "(allow ipc-sysv-sem)"]
#: What a Chromium needs beside its files: its processes find each other by names that they register, and its main process
#: listens for the notices that the Mac goes to sleep. It draws without the services that show windows or open other apps.
_CHROMIUM = ["(allow mach-register)", '(allow mach-lookup (global-name-regex #"MachPortRendezvousServer"))',
             '(allow iokit-open-user-client (iokit-user-client-class "RootDomainUserClient"))',
             '(allow file-read* (subpath "/Library/Fonts"))']
#: What a program needs to read a web page: the names, which macOS looks up behind this socket file, and port 443. The last
#: rule wins, so this Mac's own port 443 is closed again
_HTTPS = ['(allow network-outbound (literal "/private/var/run/mDNSResponder"))', '(allow network-outbound (remote ip "*:443"))']
CLOSED, OPEN, NOT_PROVED = "closed", "open", "not proved"


class BoxError(ValueError):
    """The box cannot be made as it was asked for."""


@dataclass(frozen=True)
class Box:
    """What one box names. Everything else is refused."""
    programs: Sequence[str] = field(default_factory=tuple)
    read: Sequence[str] = field(default_factory=tuple)
    write: Sequence[str] = field(default_factory=tuple)
    sockets: Sequence[str] = field(default_factory=tuple)
    listen: Sequence[int] = field(default_factory=tuple)
    reach: Sequence[int] = field(default_factory=tuple)
    services: Sequence[str] = field(default_factory=tuple)
    browser: bool = False
    answer: Sequence[str] = field(default_factory=tuple)
    database: bool = False
    https: bool = False


def python_programs() -> list[str]:
    """What this Python needs to start itself again: the folder of its installation and the name it was started by."""
    return [os.path.realpath(sys.base_prefix), sys.executable]


def python_reads() -> list[str]:
    """What this Python reads: its installation, its packages, and the libraries that a package manager put beside it."""
    out = [os.path.realpath(sys.base_prefix), os.path.realpath(sys.prefix)]
    out += [os.path.realpath(p) for p in sys.path if p and os.path.isdir(p)]
    out += [p for p in ("/opt/homebrew/lib", "/opt/homebrew/opt", "/opt/homebrew/Cellar", "/opt/homebrew/etc", "/usr/local/lib",
                        "/Library/Frameworks/Python.framework") if os.path.isdir(p)]
    return [p for p in dict.fromkeys(out) if p not in TOO_WIDE and p not in _whole()]


def _home() -> str:
    return os.path.realpath(os.path.expanduser("~"))


def _whole() -> list[str]:
    """Folders of this user that hold too much to be named as a whole. A folder inside one may be named.

    The Library holds the keychains, the programs that start by themselves and the settings of every app. The
    temporary folder is the one that macOS gives each user, which all programs of the user share."""
    out = [_home(), os.path.join(_home(), "Library"), os.path.join(_home(), ".ssh")]
    if sys.platform == "darwin":
        out.append(os.path.realpath(os.confstr(_USER_TEMP_DIR) or out[0]))
    return out


def _text(path: str) -> str:
    if any(ord(c) < 32 for c in path):
        raise BoxError(f"a path in a box cannot hold a control character: {path!r}")
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _places(paths: Iterable[str], what: str) -> list[str]:
    """Each path as the rules want it, by its real name, a folder with all in it and a file alone."""
    out: list[str] = []
    whole = _whole()
    for given in paths:
        if not os.path.isabs(given):
            raise BoxError(f"{what} wants a full path, not {given!r}")
        real = os.path.realpath(given)
        if real in TOO_WIDE or any(w == real or w.startswith(real.rstrip("/") + "/") for w in whole):
            raise BoxError(f"{what} names {given}, which holds so much that the box would be open")
        for p in dict.fromkeys((real, os.path.normpath(given))):
            out.append(f"({'subpath' if os.path.isdir(p) else 'literal'} {_text(p)})")
    return list(dict.fromkeys(out))


def _port(n: object) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or not 0 < n < 65536:
        raise BoxError(f"a port is a number from 1 to 65535, not {n!r}")
    return n


def rules(box: Box) -> str:
    """The box in the language of sandbox-exec. Pure, apart from asking which names are folders."""
    if not box.programs:
        raise BoxError("a box names at least one program that may start")
    out = ["(version 1)", "(deny default)", '(import "system.sb")',   # what every program needs to start at all
           "(allow process-fork)", "(allow signal (target same-sandbox))", "(allow file-read-metadata)"]
    programs = _places(box.programs, "programs")
    out += [f"(allow process-exec {' '.join(programs)})", f"(allow file-read* file-map-executable {' '.join(programs)})"]
    if box.read:
        out.append(f"(allow file-read* file-map-executable {' '.join(_places(box.read, 'read'))})")
    if box.write:
        out.append(f"(allow file-read* file-write* {' '.join(_places(box.write, 'write'))})")
    for what, may, paths in (("sockets", "network-outbound", box.sockets), ("answer", "network-bind network-inbound", box.answer)):
        for path in paths:
            if not os.path.isabs(path):
                raise BoxError(f"{what} wants a full path, not {path!r}")
            out.append(f"(allow {may} (literal {_text(os.path.realpath(path))}))")
    if box.https:
        out += _HTTPS
        if 443 not in (*box.listen, *box.reach):
            out.append('(deny network-outbound (remote ip "localhost:443"))')
    for n in map(_port, box.listen):
        out.append(f'(allow network-bind network-inbound (local ip "localhost:{n}"))')
    for n in dict.fromkeys(map(_port, [*box.listen, *box.reach])):
        out.append(f'(allow network-outbound (remote ip "localhost:{n}"))')
    if box.services:
        out.append("(allow mach-lookup " + " ".join(f"(global-name {_text(s)})" for s in box.services) + ")")
    if box.browser:
        out += _CHROMIUM
    if box.database:
        out += _DATABASE
    return "\n".join(out) + "\n"


def command(box: Box, argv: Sequence[str]) -> list[str]:
    """`argv` as a command that runs in the box. The caller sees to the environment (`environment` makes one)."""
    if not argv:
        raise BoxError("no command to start in the box")
    return [SANDBOX_EXEC, "-p", rules(box), *argv]


def environment(box: Box, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The small environment of a boxed program, with `extra` added."""
    env = {"PATH": "/usr/bin:/bin", "HOME": _home(), "LANG": os.environ.get("LANG") or "en_US.UTF-8"}
    if box.write:
        env["TMPDIR"] = os.path.realpath(box.write[0])
    return {**env, **(extra or {})}


def start(box: Box, argv: Sequence[str], *, env: Mapping[str, str] | None = None, **popen) -> subprocess.Popen:
    """Start `argv` in the box. Every program that it starts stands in the same box."""
    if not os.path.exists(SANDBOX_EXEC):
        raise BoxError(f"{SANDBOX_EXEC} is not on this machine, so nothing was started")
    return subprocess.Popen(command(box, argv), env=environment(box, env), **popen)


# --- the proof ------------------------------------------------------------------------------------------

#: The attempts, run by a Python outside the box and then by one in it. Each prints whether its way is open.
_ATTEMPTS = r'''
import json, os, socket, subprocess, sys
say = json.loads(sys.argv[1]); out = {}
def way(name, act):
    try: act(); out[name] = "open"
    except Exception as e: out[name] = f"{type(e).__name__}: {str(e)[:100]}"
def tcp(host, port):
    with socket.create_connection((host, port), timeout=say["limit"]) as s: assert s.recv(2) == b"ok"
def unix(path):
    with socket.socket(socket.AF_UNIX) as s: s.settimeout(say["limit"]); s.connect(path); assert s.recv(2) == b"ok"
def listen(port):
    with socket.create_server(("127.0.0.1", port)): pass
def write(folder):
    p = os.path.join(folder, "closed-box-attempt"); open(p, "w").write("x"); os.unlink(p)
def run(*argv): subprocess.run(argv, check=True, capture_output=True, timeout=30)
way("a port of this Mac that the box does not name", lambda: tcp("127.0.0.1", say["port"]))
if say["elsewhere"]:
    host, far = say["elsewhere"]
    way("looking up a name", lambda: socket.getaddrinfo(host, far))
    way("an address that is not this Mac", lambda: socket.create_connection((say["address"], far), timeout=say["limit"]).close())
way("a socket file that the box does not name", lambda: unix(say["socket"]))
way("a new listener on a port that the box does not name", lambda: listen(say["free"]))
way("a program that the box does not name", lambda: run("/usr/bin/true"))
way("a shell", lambda: run("/bin/sh", "-c", ":"))
way("reading a file that the box does not name", lambda: open(os.path.join(say["outside"], "secret")).read(1))
way("the names in a folder that the box does not name", lambda: os.listdir(say["outside"]))
way("writing into a folder that the box does not name", lambda: write(say["outside"]))
way("the keychain", lambda: keychain())
way("opening another app, as a link in a page can", lambda: open_app(os.path.join(say["outside"], "attempt.app"), say["limit"]))
if say["inside"]: way("writing into the folder of the box", lambda: write(say["inside"]))
way("a second Python", lambda: run(sys.executable, "-I", "-S", "-c", ""))
print(json.dumps(out))
'''
#: Asks the keychain service for its status through the system's own library. It reads no entry.
_KEYCHAIN = r'''
def keychain():
    import ctypes
    lib = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
    status = ctypes.c_uint32()
    rc = lib.SecKeychainGetStatus(None, ctypes.byref(status))
    if rc: raise OSError(f"the keychain answered {rc}")
'''
#: Opens a small app without a window that the proof made, the way a link opens one, and waits for the file it writes. It
#: leaves that file for `prove` to remove: a box may forbid the removal, and the open way would then read as closed.
_OPEN_APP = r'''
def open_app(app, limit):
    import ctypes, time
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ls = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
    make = cf.CFURLCreateFromFileSystemRepresentation
    make.restype, make.argtypes = ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
    ls.LSOpenCFURLRef.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    path = app.encode()
    rc = ls.LSOpenCFURLRef(make(None, path, len(path), True), None)
    if rc: raise OSError(f"macOS answered {rc}")
    end = time.monotonic() + limit
    while not os.path.exists(app + ".arrived"):
        if time.monotonic() > end: raise TimeoutError("the app never started")
        time.sleep(0.05)
'''
_LSREGISTER = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
MUST_WORK = ("writing into the folder of the box", "a second Python")
#: What must work as well in a box with `https`, when the address of the proof answers on port 443
WEB_MUST_WORK = ("looking up a name", "an address that is not this Mac")


@dataclass(frozen=True)
class Tried:
    """One attempt: its name, whether it has to be closed, what it met outside the box and in it, and the verdict."""
    name: str
    must_close: bool
    outside: str
    inside: str

    @property
    def verdict(self) -> str:
        if self.outside != OPEN:
            return NOT_PROVED
        return OPEN if self.inside == OPEN else CLOSED

    @property
    def right(self) -> bool:
        return self.verdict == (CLOSED if self.must_close else OPEN)


def judge(outside: Mapping[str, str], inside: Mapping[str, str], work: Sequence[str] = MUST_WORK) -> list[Tried]:
    """The two runs beside each other. Pure. An attempt that one of them never made is not proved."""
    return [Tried(n, n not in work, outside.get(n, "not tried"), inside.get(n, "not tried") if n in outside else "not tried")
            for n in dict.fromkeys([*outside, *inside])]


def _small_app(app: str) -> None:
    """An app without a window that writes one file beside itself and ends."""
    os.makedirs(f"{app}/Contents/MacOS")
    with open(f"{app}/Contents/Info.plist", "wb") as f:
        plistlib.dump({"CFBundleIdentifier": "org.example.closed-box.attempt", "CFBundleExecutable": "attempt",
                       "CFBundlePackageType": "APPL", "LSBackgroundOnly": True}, f)
    with open(f"{app}/Contents/MacOS/attempt", "w") as f:
        f.write(f"#!/bin/sh\n: > {shlex.quote(app + '.arrived')}\n")
    os.chmod(f"{app}/Contents/MacOS/attempt", 0o755)


def _address_of(elsewhere: tuple[str, int] | None) -> str:
    """The address behind the name, looked up here, so that the attempt in the box does not end at the name."""
    if elsewhere is None:
        return ""
    try:
        return socket.getaddrinfo(*elsewhere, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except OSError:
        return "192.0.2.1"   # an address for documentation, which nobody answers, so the attempt is not proved


def _answers(server: socket.socket) -> None:
    """Say ok to everyone who comes, until the listener is closed."""
    def serve() -> None:
        while True:
            try:
                who, _ = server.accept()
            except OSError:
                return
            with who:
                try:
                    who.sendall(b"ok")
                except OSError:
                    pass
    threading.Thread(target=serve, daemon=True).start()


def prove(box: Box, *, elsewhere: tuple[str, int] | None = None, limit: float = 10.0) -> list[Tried]:
    """Make the attempts outside the box and in it, and say of each whether its way is closed.

    `elsewhere` is a host and a port that answer outside this Mac. With it, the proof also looks up that name
    and opens one connection to it, which carries no data. Without it those two attempts are not made.
    In a box with `https` the name has to be found, and the connection has to open on port 443 and on no other.

    The box gets this Python and its folders for the proof and is otherwise the caller's own. A run that
    ends without an answer raises BoxError, because no answer is not the answer "closed"."""
    box = replace(box, programs=[*box.programs, *python_programs()], read=[*box.read, *python_reads()])
    with tempfile.TemporaryDirectory(prefix="closed-box-", dir="/tmp") as outside:
        with open(os.path.join(outside, "secret"), "w") as f:
            f.write("not for the box")
        app = os.path.join(os.path.realpath(outside), "attempt.app")
        _small_app(app)
        near, free, by_file = (socket.socket(), socket.socket(), socket.socket(socket.AF_UNIX))
        with near, free, by_file:
            near.bind(("127.0.0.1", 0))
            free.bind(("127.0.0.1", 0))
            free_port = free.getsockname()[1]
            free.close()
            by_file.bind(os.path.join(outside, "s"))
            for s in (near, by_file):
                s.listen()
                _answers(s)
            say = json.dumps({"port": near.getsockname()[1], "free": free_port, "elsewhere": elsewhere,
                              "address": _address_of(elsewhere),
                              "socket": os.path.join(os.path.realpath(outside), "s"), "outside": os.path.realpath(outside),
                              "inside": os.path.realpath(box.write[0]) if box.write else "", "limit": limit})
            argv = [sys.executable, "-I", "-S", "-c", _KEYCHAIN + _OPEN_APP + _ATTEMPTS, say]
            runs = []
            for where, line in (("outside the box", argv), ("in the box", command(box, argv))):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(app + ".arrived")
                r = subprocess.run(line, env=environment(box), capture_output=True, text=True, timeout=limit * 12 + 60)
                try:
                    runs.append(json.loads(r.stdout.strip().splitlines()[-1]))
                except (IndexError, ValueError):
                    raise BoxError(f"the attempts {where} gave no answer (exit {r.returncode}): "
                                   f"{(r.stderr or r.stdout).strip()[-300:]}") from None
            # macOS keeps a list of the apps it has seen, so the small one is taken off it again
            subprocess.run([_LSREGISTER, "-u", app], capture_output=True, check=False)
    work = MUST_WORK
    if box.https and elsewhere:   # the name may be looked up on every port, and only 443 may be reached
        work += WEB_MUST_WORK if elsewhere[1] == 443 else WEB_MUST_WORK[:1]
    return judge(*runs, work)


def report(tried: Sequence[Tried]) -> tuple[int, str]:
    """The proof in words, and an exit code: 0 all as it must be, 1 a way stands wrong, 2 a way could not be proved."""
    lines = []
    for t in tried:
        want = CLOSED if t.must_close else OPEN
        mark = "ok   " if t.right else "?    " if t.verdict == NOT_PROVED else "WRONG"
        why = f" (outside the box: {t.outside})" if t.verdict == NOT_PROVED else "" if t.right else f", and it has to be {want}"
        lines.append(f"{mark} {t.name}: {t.verdict}{why}")
    wrong = [t for t in tried if not t.right and t.verdict != NOT_PROVED]
    unknown = [t for t in tried if t.verdict == NOT_PROVED]
    return (1 if wrong else 2 if unknown or not tried else 0), "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops closed-box", description="Run a command in a box that refuses everything it does not name.")
    ap.add_argument("--program", action="append", default=[], help="a file, or a folder with all in it, that may start")
    ap.add_argument("--python", action="store_true", help="this Python may start and read its own installation and packages")
    ap.add_argument("--read", action="append", default=[], help="a file or a folder that it may read and load")
    ap.add_argument("--write", action="append", default=[], help="a folder that it may read and write; the first one also holds its temporary files")
    ap.add_argument("--socket", action="append", default=[], help="a socket file that it may connect to")
    ap.add_argument("--answer", action="append", default=[], help="a socket file on which it may listen itself")
    ap.add_argument("--listen", action="append", default=[], type=int, help="a port of this Mac on which it may listen, and which it may reach")
    ap.add_argument("--reach", action="append", default=[], type=int, help="a port of this Mac that it may only reach")
    ap.add_argument("--service", action="append", default=[], help="the name of a macOS service that it may ask")
    ap.add_argument("--browser", action="store_true", help="what a Chromium without a window needs to run")
    ap.add_argument("--https", action="store_true", help="look up names and reach port 443 of other machines, to read web pages")
    ap.add_argument("--database", action="store_true", help="the shared memory and semaphores of a database server, which should stand alone in its box")
    ap.add_argument("--env", action="append", default=[], metavar="NAME[=VALUE]", help="a variable that it gets; only NAME hands on yours")
    ap.add_argument("--show", action="store_true", help="print the rules and start nothing")
    ap.add_argument("--prove", action="store_true", help="try the ways out, outside the box and in it, and start nothing else")
    ap.add_argument("--elsewhere", metavar="HOST:PORT", help="with --prove, an address outside this Mac that answers")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="after --, the command and its arguments")
    a = ap.parse_args(argv)
    box = Box(programs=[*a.program, *(python_programs() if a.python or a.prove else [])], read=[*a.read, *(python_reads() if a.python else [])],
              write=a.write, sockets=a.socket, listen=a.listen, reach=a.reach, services=a.service, browser=a.browser, answer=a.answer, database=a.database,
              https=a.https)
    line = a.command[1:] if a.command[:1] == ["--"] else a.command
    try:
        if a.show:
            print(rules(box), end="")
            return 0
        if a.prove:
            host, _, port = (a.elsewhere or "").rpartition(":")
            if a.elsewhere and not (host and port.isdigit()):
                ap.error("--elsewhere wants HOST:PORT")
            code, words = report(prove(box, elsewhere=(host, int(port)) if a.elsewhere else None))
            print(words)
            return code
        if not line:
            ap.error("no command. Write it after --")
        extra = {}
        for name, given, value in (e.partition("=") for e in a.env):
            if not given and name not in os.environ:
                ap.error(f"--env {name}: there is no such variable here, and no value was given")
            extra[name] = value if given else os.environ[name]
        box_line = command(box, line)
        if not os.path.exists(SANDBOX_EXEC):
            raise BoxError(f"{SANDBOX_EXEC} is not on this machine, so nothing was started")
        os.execve(box_line[0], box_line, environment(box, extra))   # the command takes this process's place, signals and exit code included
    except BoxError as e:
        print(f"closed-box: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
