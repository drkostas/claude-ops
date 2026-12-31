"""own_share — run a command in a group of its own, so that macOS gives it its own share of the processor.

macOS shares the processor between groups of programs first and between the programs of one group second. A
group (a coalition) is what one application or one launchd job started, with everything that those programs
started in turn. So every Claude Code session in a terminal, every tool server, every test run and every
release a session starts is one group, the terminal's, and all of them together get what one application gets.
A better priority does not help there, but a worse one hurts. zsh gives every job started with `&` nice 5, and the
command would carry it into its own group. A test run that did, on a Mac with a load of 280, ended 5 tests a minute,
and 150 a minute from the moment it had nice 0. So say `--nice 0` for work that somebody waits for.

Measured on a Mac with ten cores, about 800 programs in the terminal's group and a load of 310, in three
rounds at the same moment. Two busy programs started from a session got 4 percent of a core each. The same two
started by launchd as an Interactive job got 56 to 60 percent, and as a Standard job, which macOS holds back,
1 to 3 percent.

    claude-ops own-share [--nice N] [--pid-file FILE] -- COMMAND [ARGS...]

The command behaves as if it had been started here. It has this folder, this environment, these limits and
this standard input, output and error (the open files themselves are handed over, so nothing is copied and
nothing of the environment is written to disk). own-share waits for it, passes SIGTERM, SIGINT and SIGHUP on
to it and to the programs of its process group, and ends with its exit code (128 and the number for a signal).
When own-share itself is killed, the command is stopped too, so nothing runs on that nobody waits for.

`--nice N` gives the command that priority (0 to 20) and not the caller's. A better one than the caller's is possible,
because launchd starts the job at 0. In the ordinary way, without launchd, it can only become worse.

Three things differ. The command leads a session of its own. Its parent is a small program of launchd and no
longer the caller. And macOS asks for a permission (a folder, a camera) in the name of the Python that runs it.
So a reader that follows parents upwards has to step over the gap, and it can. The last word of that small
program's command line (`ps -o command=`) is the process id of the own-share that asked for it, and `caller`
reads it. `--pid-file` names a file that gets the command's process id once it runs, for a caller that stops a
tree of programs downwards.

⛔ It is for work somebody waits for. A share of its own is taken from everything else on the machine, so a
job that can wait belongs in the ordinary group, and only one or two at a time belong here.

Where there is no launchd, or it does not start the job within START seconds, the command runs in the
ordinary way, and one line on standard error says why. It is never run twice: the job's program gets the
command over a socket that is closed before the ordinary way is taken.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import resource
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from collections.abc import Sequence

#: the program launchd starts, run by its path with `python -I` (own_share_job.py says what it does)
JOB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "own_share_job.py")
#: how long launchd has to start it, in seconds; on a busy machine it took under one
START = 30.0
#: the signals that are passed on
PASSED = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
LAUNCHCTL = "/bin/launchctl"


def caller(command: str) -> int | None:
    """The process id of the own-share that asked for the job with this command line, or None when it is no such job."""
    words = command.split()
    return int(words[-1]) if len(words) > 3 and words[-3].endswith("/own_share_job.py") and words[-1].isdigit() else None


def limits() -> dict[str, list[int]]:
    """This process's limits by name. A launchd job starts with others, 256 open files among them."""
    return {name: list(resource.getrlimit(getattr(resource, name))) for name in dir(resource)
            if name.startswith("RLIMIT_")}


def _launchctl(*args: str) -> tuple[int, str]:
    try:
        r = subprocess.run([LAUNCHCTL, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=START)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return r.returncode, (r.stderr or r.stdout).strip()


def _start(folder: str, label: str) -> tuple[socket.socket, str]:
    """Have launchd start the job, and return its connection with the place it was put. OSError says why not."""
    if sys.platform != "darwin":
        raise OSError("this is not macOS")
    path = os.path.join(folder, "s")
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(path)
        door.listen(1)
        door.settimeout(START)
        plist = os.path.join(folder, "job.plist")
        with open(plist, "wb") as f:
            plistlib.dump({"Label": label, "ProcessType": "Interactive", "RunAtLoad": True,
                           "ProgramArguments": [sys.executable, "-I", JOB, path, str(os.getpid())]}, f)
        why = ""
        for domain in (f"gui/{os.getuid()}", f"user/{os.getuid()}"):      # the second when nobody is logged in at the screen
            rc, why = _launchctl("bootstrap", domain, plist)
            if rc == 0:
                break
        else:
            raise OSError(f"launchd did not take the job ({why})")
        try:
            conn, _ = door.accept()
        except OSError:
            _launchctl("bootout", f"{domain}/{label}")
            raise OSError(f"launchd did not start the job within {START:.0f} seconds") from None
    conn.settimeout(None)
    return conn, domain


def _handed_over(conn: socket.socket, argv: Sequence[str], nice: int | None = None) -> None:
    body = json.dumps({"argv": list(argv), "cwd": os.getcwd(), "env": dict(os.environ), "limits": limits(),
                       "nice": os.nice(0) if nice is None else nice, "umask": _umask()}).encode("utf-8", "surrogateescape")
    null = os.open(os.devnull, os.O_RDWR)
    try:
        given = []
        for fd in (0, 1, 2):
            try:
                os.fstat(fd)
                given.append(fd)
            except OSError:             # closed here, so it is nothing there
                given.append(null)
        socket.send_fds(conn, [struct.pack("!I", len(body))], given)
        conn.sendall(body)
    finally:
        os.close(null)


def _umask() -> int:
    now = os.umask(0o077)
    os.umask(now)
    return now


def run(argv: Sequence[str], *, pid_file: str | None = None, nice: int | None = None) -> int:
    """Run `argv` in a group of its own and return its exit code, or replace this process with it where that cannot be."""
    folder = tempfile.mkdtemp(prefix="own-share-", dir="/tmp")      # short, because a socket's path has room for 104 bytes
    label = f"claude-ops.own-share.{os.getpid()}.{secrets.token_hex(4)}"
    conn = None
    waiting: list[int] = []

    def pass_on(sig, frame):
        if conn is None:
            waiting.append(sig)
        else:
            try:
                conn.send(bytes([sig]))
            except OSError:             # it has ended in this moment
                pass

    before = {s: signal.signal(s, pass_on) for s in PASSED}
    try:
        started, domain = _start(folder, label)
    except OSError as e:
        for s, was in before.items():
            signal.signal(s, was)
        shutil.rmtree(folder, ignore_errors=True)
        if waiting:
            return 128 + waiting[0]
        print(f"own-share: {e}, so the command runs in the ordinary group", file=sys.stderr, flush=True)
        try:
            if pid_file:
                _written(pid_file, os.getpid())
            if nice is not None and nice > os.nice(0):
                os.nice(nice - os.nice(0))
            os.execvp(argv[0], list(argv))
        except OSError as why:
            print(f"own-share: could not start {argv[0]}: {why}", file=sys.stderr)
            return 127
    shutil.rmtree(folder, ignore_errors=True)
    pid = None
    try:
        if waiting:                     # stopped before the command was handed over: nothing has run
            return 128 + waiting[0]
        _handed_over(started, argv, nice)
        conn = started
        for sig in waiting:
            pass_on(sig, None)
        for line in started.makefile("r", encoding="utf-8"):
            said = json.loads(line)
            if "pid" in said:
                pid = said["pid"]
                if pid_file:
                    _written(pid_file, pid)
            elif "error" in said:
                print(f"own-share: could not start {argv[0]}: {said['error']}", file=sys.stderr)
                return 127
            else:
                rc = said["exit"]
                return rc if rc >= 0 else 128 - rc
        print("own-share: the job ended without saying how the command ended", file=sys.stderr)
        if pid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                pass
        return 1
    finally:
        started.close()
        _launchctl("bootout", f"{domain}/{label}")


def _written(path: str, pid: int) -> None:
    new = f"{path}.{os.getpid()}.tmp"
    with open(new, "w", encoding="utf-8") as f:
        f.write(f"{pid}\n")
    os.replace(new, path)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops own-share", description="Run a command with its own share of the processor.")
    ap.add_argument("--pid-file", help="a file that gets the command's process id once it runs")
    ap.add_argument("--nice", type=int, choices=range(21), metavar="N", help="its priority, 0 to 20, and not the caller's")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="after --, the command and its arguments")
    a = ap.parse_args(argv)
    command = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not command:
        ap.error("no command. Write it after --")
    return run(command, pid_file=a.pid_file, nice=a.nice)


if __name__ == "__main__":
    sys.exit(main())
