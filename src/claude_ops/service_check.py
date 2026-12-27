"""Whether a service on a Mac is up, read from launchd and from a real connection.

A launchd label that says "running" can still be a service that does not answer, and a service that
answers can have no process launchd calls running (a socket-activated daemon starts on demand). So
a reading here has two parts, what launchd says and whether the service answers when it is asked,
and the state follows the answer:

- `up`       the service answered a connection.
- `down`     it was asked and did not answer (refused, timed out, no such socket).
- `unknown`  nothing could be asked (the spec names no port or socket).

A caller that restarts services acts only on `down`, never on `up` or `unknown`, so a restart is
never aimed at a service that is working.

    from claude_ops import service_check
    spec = service_check.Spec("web", label="com.example.web", port=8080)
    print(service_check.check(spec).state)

Only a connection is made. Nothing is sent to the service and nothing is signalled or restarted.

launchd reads a service's plist once, when it loads it. A file written again later changes nothing until the
service is loaded again, and nothing says so. `changed_since_load(plist, text)` names the keys where the two differ.
"""
from __future__ import annotations

import os
import re
import http.client
import socket
import subprocess
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

UP, DOWN, UNKNOWN = "up", "down", "unknown"


@dataclass(frozen=True)
class Spec:
    """One service to read. `label` is a launchd label and `domain` the launchd domain it lives in
    (for example `gui/501` or `system`). `port` is a TCP port on `host`, `socket_path` a unix socket.
    Give at most one of port and socket_path. `http_path` (for example `/health`) makes the service
    answer only when a GET of that path on `host` and `port` returns a 2xx status within the timeout.
    A port forward accepts a connection even when the program behind it is down, so a plain connect
    can read as up for a service that is dead. `http_path` needs a port."""
    name: str
    label: str | None = None
    domain: str | None = None
    host: str = "127.0.0.1"
    port: int | None = None
    socket_path: str | None = None
    http_path: str | None = None


@dataclass(frozen=True)
class Reading:
    name: str
    state: str
    launchd: str | None      # running, waiting, not loaded, or None when launchd was not asked
    answers: bool | None     # True, False, or None when nothing could be asked
    detail: str = ""


def parse_launchd(text: str) -> str:
    """`launchctl print` output as "running" (it shows a pid), "waiting" (loaded, no process now)."""
    if re.search(r"^\s*pid\s*=\s*\d+", text, re.M):
        return "running"
    return "waiting"


def loaded_job(text: str) -> dict:
    """What launchd holds for one loaded service, read from `launchctl print`'s output and named as a plist names it:
    ProgramArguments, EnvironmentVariables, WorkingDirectory, StandardOutPath, StandardErrorPath, StartInterval,
    ProcessType and KeepAlive. A key the output does not show is left out, except ProcessType and KeepAlive, which
    launchd shows for every service."""
    job: dict = {}
    for name, key in (("working directory", "WorkingDirectory"), ("stdout path", "StandardOutPath"),
                      ("stderr path", "StandardErrorPath")):
        m = re.search(rf"^\t{name} = (.*)$", text, re.M)
        if m:
            job[key] = m[1]
    m = re.search(r"^\targuments = \{\n(.*?)^\t\}", text, re.M | re.S)
    if m:
        job["ProgramArguments"] = [line[2:] for line in m[1].splitlines()]
    m = re.search(r"^\tenvironment = \{\n(.*?)^\t\}", text, re.M | re.S)
    if m:
        pairs = (line[2:].split(" => ", 1) for line in m[1].splitlines() if " => " in line)
        job["EnvironmentVariables"] = {k: v for k, v in pairs if k not in _LAUNCHD_OWN}
    m = re.search(r"^\trun interval = (\d+) seconds", text, re.M)
    if m:
        job["StartInterval"] = int(m[1])
    m = re.search(r"^\tspawn type = (\w+)", text, re.M)
    if m:
        job["ProcessType"] = m[1].capitalize()
    m = re.search(r"^\tproperties = (.*)$", text, re.M)
    if m:
        job["KeepAlive"] = "keepalive" in m[1].split(" | ")
    return job


#: variables launchd puts into a service's environment itself, which no plist names
_LAUNCHD_OWN = frozenset({"OSLogRateLimit", "XPC_SERVICE_NAME", "XPC_FLAGS"})


def changed_since_load(plist: dict, text: str) -> list[str]:
    """The keys where a service's plist (as `plistlib` reads it) and the service launchd holds (`text`, the output of
    `launchctl print`) differ, sorted. An empty list says the file as it is now is the one launchd runs. Only the keys
    `loaded_job` reads are compared, so a change to another key is not seen here."""
    job = loaded_job(text)
    want: dict = {k: plist.get(k) for k in ("ProgramArguments", "WorkingDirectory", "StandardOutPath",
                                             "StandardErrorPath", "StartInterval")}
    want["EnvironmentVariables"] = plist.get("EnvironmentVariables") or {}
    out = [k for k, v in want.items() if v != job.get(k, {} if k == "EnvironmentVariables" else None)]
    if "ProcessType" in job and (plist.get("ProcessType") == "Interactive") != (job["ProcessType"] == "Interactive"):
        out.append("ProcessType")
    keep = plist.get("KeepAlive", False)              # a dictionary of conditions is not shown, so it is not compared
    if "KeepAlive" in job and isinstance(keep, bool) and keep != job["KeepAlive"]:
        out.append("KeepAlive")
    return sorted(out)


def launchd_state(spec: Spec, run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run) -> str | None:
    if not spec.label:
        return None
    domain = spec.domain or f"gui/{os.getuid()}"
    try:
        r = run(["launchctl", "print", f"{domain}/{spec.label}"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 113:          # launchd: could not find the service
        return "not loaded"
    if r.returncode != 0:
        return None                  # refused or failed, so launchd was not read
    return parse_launchd(r.stdout)


# A proxy named in the environment must never answer for a service, so this opener has none.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(spec: Spec, timeout: float) -> bool:
    url = f"http://{spec.host}:{spec.port}/{spec.http_path.lstrip('/')}"
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            return 200 <= r.status < 300
    except (OSError, ValueError, http.client.HTTPException):
        return False         # URLError, HTTPError (non-2xx), timeouts, refused connects and a reply that is not HTTP


def _connect(spec: Spec, timeout: float) -> bool:
    if spec.http_path:
        return _get(spec, timeout)
    if spec.socket_path:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target: object = spec.socket_path
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        target = (spec.host, spec.port)
    s.settimeout(timeout)
    try:
        s.connect(target)
        return True
    except OSError:
        return False
    finally:
        s.close()


def answers(spec: Spec, timeout: float = 3.0, connect: Callable[[Spec, float], bool] = _connect) -> bool | None:
    """True when a connection is accepted, False when it is not, None when the spec names no address."""
    if spec.port is None and not spec.socket_path:
        return None
    if spec.port is not None and spec.socket_path:
        raise ValueError("a spec names a port or a socket, not both")
    if spec.http_path and spec.port is None:
        raise ValueError("an http_path needs a port")
    return connect(spec, timeout)


def check(spec: Spec, timeout: float = 3.0, run=subprocess.run, connect=_connect) -> Reading:
    state_l = launchd_state(spec, run)
    ok = answers(spec, timeout, connect)
    if ok is None:
        return Reading(spec.name, UNKNOWN, state_l, None, "no port or socket to ask")
    return Reading(spec.name, UP if ok else DOWN, state_l, ok, "" if ok else "no answer")
