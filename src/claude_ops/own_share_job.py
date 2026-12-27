"""The program launchd starts for `own_share`: fetch one command from a socket, run it, and say how it ended.

launchd runs this file as `python -I <this file> SOCKET CALLER`. CALLER is the process id of the own_share that waits,
and it is there for whoever reads the command line. The file imports only the standard library, for the reasons in
detach_supervisor.py. Over the socket it gets three open files, the command's own standard input, output and
error, and one JSON object with the command, its folder, its environment and its limits. It starts the command
as the leader of a session, answers {"pid": n}, and {"exit": n} at the end. Every byte that comes afterwards is
a signal for the command's process group. When the other side is gone, the group is stopped, first with SIGTERM and
after GRACE seconds with SIGKILL.
"""
import json
import os
import resource
import signal
import socket
import struct
import subprocess
import sys
import threading

#: how long a command has to end after SIGTERM once nobody waits for it any more, in seconds
GRACE = 20.0


def exactly(conn, n):
    """The next `n` bytes, or None when the other side closed before them."""
    out = b""
    while len(out) < n:
        part = conn.recv(min(n - len(out), 1 << 16))
        if not part:
            return None
        out += part
    return out


def fetched(conn):
    """The command and its three files, or None when it did not come whole."""
    head, files, _, _ = socket.recv_fds(conn, 4, 3)
    while head and len(head) < 4:
        head += conn.recv(4 - len(head)) or b"\0" * 4
    if len(head) != 4 or len(files) != 3:
        return None
    body = exactly(conn, struct.unpack("!I", head)[0])
    return None if body is None else (json.loads(body.decode("utf-8", "surrogateescape")), files)


def to_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except OSError:                     # it has ended
        pass


def serve(conn):
    got = fetched(conn)
    if got is None:                     # the caller went another way, so nothing may run here
        return
    asked, files = got
    for name, (soft, hard) in asked["limits"].items():
        try:
            most = resource.getrlimit(getattr(resource, name))[1]
            resource.setrlimit(getattr(resource, name), (min(soft, most) if most >= 0 else soft, most))
        except (ValueError, OSError, AttributeError):
            pass                        # a limit this job may not have stays as launchd set it
    os.umask(asked["umask"])
    if asked["nice"] > os.nice(0):      # launchd starts this at 0, and it can only become worse
        os.nice(asked["nice"] - os.nice(0))
    try:
        child = subprocess.Popen(asked["argv"], cwd=asked["cwd"], env=asked["env"], stdin=files[0], stdout=files[1],
                                 stderr=files[2], start_new_session=True)
    except OSError as e:
        conn.sendall((json.dumps({"error": str(e)}) + "\n").encode())
        return
    for fd in files:
        os.close(fd)
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda sig, frame: to_group(child.pid, sig))
    conn.sendall((json.dumps({"pid": child.pid}) + "\n").encode())

    def orders():
        while True:
            try:
                order = conn.recv(1)
            except OSError:
                order = b""
            if not order:
                break
            to_group(child.pid, order[0])
        if child.poll() is None:        # nobody waits any more
            to_group(child.pid, signal.SIGTERM)
            try:
                child.wait(GRACE)
            except subprocess.TimeoutExpired:
                to_group(child.pid, signal.SIGKILL)

    threading.Thread(target=orders, daemon=True).start()
    rc = child.wait()
    try:
        conn.sendall((json.dumps({"exit": rc}) + "\n").encode())
    except OSError:                     # nobody is there, so the job takes itself off launchd's list
        label = os.environ.get("XPC_SERVICE_NAME", "")
        if label.startswith("claude-ops.own-share."):
            subprocess.run(["/bin/launchctl", "remove", label], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.stderr.write("usage: own_share_job.py SOCKET CALLER\n")
        raise SystemExit(2)
    with socket.socket(socket.AF_UNIX) as c:
        c.connect(sys.argv[1])
        serve(c)
