"""What this Mac is downloading from the internet, and which programs take it.

A slow connection is often the Mac's own doing: an update, a backup, or many copies of one program fetching the same
file. macOS keeps no history of traffic by program, so it has to be sampled while it happens.

`sample(seconds)` reads the interface's byte counter before and after, and runs `nettop` once, by connection, over the
same window. The counter is the figure for how much arrived. `nettop` says who took it, and with which far address
each program talked, so that traffic inside the home network is told apart from the internet.

    python3 -m claude_ops.net_use --seconds 20

A connection that ended during the window has no row of its own any more, but its bytes stay in the program's row.
Where they went cannot be told, so they are counted as unknown beside what went to the internet, and the program is
named either way. The number of processes under one name is the better sign of many copies of a download.
`most_shared` can name a connection every copy of a program holds open all the time.

Two limits. A download that takes under a second loses its beginning, so trust the interface's count for the amount.
On a home network with public IPv6 addresses, traffic between two devices at home counts as internet.

Every answer that could not be read is None or an error, never a zero. macOS only.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import subprocess
import sys
import time
from typing import NamedTuple

INTERNET, LOCAL, UNKNOWN = "internet", "local", "unknown"


class Connection(NamedTuple):
    remote: str | None      # the far address, None for a socket that names none
    received: int


class Program(NamedTuple):
    name: str
    pid: int
    received: int
    connections: tuple


class CouldNotRead(RuntimeError):
    """A reading that could not be taken."""


def far_address(connection: str) -> str | None:
    """The far address of a row such as `tcp4 192.0.2.5:51000<->198.51.100.7:443`, or None when it names none.
    nettop puts the port of an IPv6 address after a dot, and of an IPv4 address after a colon."""
    protocol, _, ends = connection.partition(" ")
    _, arrow, far = ends.partition("<->")
    if not arrow:
        return None
    host = far.rsplit("." if protocol.endswith("6") else ":", 1)[0]
    return None if host in ("", "*") else host.split("%", 1)[0]


def kind(remote: str | None) -> str:
    """Whether a far address is on the internet, on a local network, or cannot be told."""
    if remote is None:
        return UNKNOWN
    try:
        address = ipaddress.ip_address(remote)
    except ValueError:
        return UNKNOWN
    return INTERNET if address.is_global and not address.is_multicast else LOCAL


def parse(text: str) -> list[Program]:
    """The programs of the LAST sample in `nettop -d -x -J bytes_in -L 2` output. The first sample it prints holds
    totals since each socket opened, and only the second is what arrived during the window."""
    samples: list = []
    for line in text.splitlines():
        cells = line.rstrip(",").split(",")
        if cells[0] == "time":
            samples.append([])
            continue
        if not samples or len(cells) < 3 or not cells[-1].isdigit():
            continue
        label, received = ",".join(cells[1:-1]), int(cells[-1])
        if "<->" in label:
            if samples[-1]:
                samples[-1][-1][2].append(Connection(far_address(label), received))
            continue
        name, dot, pid = label.rpartition(".")
        if dot and pid.isdigit():
            samples[-1].append((name, int(pid), [], received))
    if len(samples) < 2:
        raise CouldNotRead("nettop gave no second sample")
    return [Program(name, pid, received, tuple(connections)) for name, pid, connections, received in samples[-1]]


def received_by_kind(program: Program) -> dict:
    out = {INTERNET: 0, LOCAL: 0, UNKNOWN: 0}
    for connection in program.connections:
        out[kind(connection.remote)] += connection.received
    # what the program received on connections that had ended by the time of the second reading
    out[UNKNOWN] += max(0, program.received - sum(c.received for c in program.connections))
    return out


def summary(programs: list) -> dict:
    """Who took the traffic: by program name, the largest first, with what went to the internet (`received`) and
    what cannot be told (`unknown`), and the far address that the most processes are connected to at once."""
    names: dict = {}
    same: dict = {}
    total = {INTERNET: 0, LOCAL: 0, UNKNOWN: 0}
    for program in programs:
        split = received_by_kind(program)
        for key, value in split.items():
            total[key] += value
        entry = names.setdefault(program.name, {"name": program.name, "received": 0, "unknown": 0, "pids": []})
        if split[INTERNET] or split[UNKNOWN]:
            entry["received"] += split[INTERNET]
            entry["unknown"] += split[UNKNOWN]
            entry["pids"].append(program.pid)
        for connection in program.connections:
            if kind(connection.remote) == INTERNET:
                same.setdefault(connection.remote, set()).add(program.pid)
    address, pids = max(same.items(), key=lambda item: (len(item[1]), item[0]), default=(None, set()))
    return {"bytes": total,
            "programs": sorted((e for e in names.values() if e["pids"]),
                               key=lambda e: -(e["received"] + e["unknown"])),
            "most_shared": {"address": address, "processes": len(pids)} if address else None}


def ancestor_in(pid: int, parents: dict, roots) -> int | None:
    """The nearest of `roots` that is `pid` or one of its parents, or None. `parents` is {pid: parent pid}. It answers
    which terminal or job a program belongs to when the caller knows the process each of them began with."""
    seen: set = set()
    while pid and pid not in seen:
        if pid in roots:
            return pid
        seen.add(pid)
        pid = parents.get(pid)
    return None


def _output(argv: list, env: dict | None, timeout: float) -> str:
    try:
        run = subprocess.run(argv, capture_output=True, text=True, errors="replace", env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CouldNotRead(f"{argv[0]}: {type(error).__name__}") from error
    if run.returncode:
        raise CouldNotRead(f"{argv[0]} exited {run.returncode}: {run.stderr.strip()[:200]}")
    return run.stdout


def default_interface(env: dict | None = None) -> str:
    """The interface the Mac reaches the internet through."""
    for line in _output(["/sbin/route", "-n", "get", "default"], env, 15).splitlines():
        key, _, value = line.strip().partition(": ")
        if key == "interface":
            return value
    raise CouldNotRead("there is no default route")


def parse_counter(text: str) -> int:
    """The bytes received by the interface, from `netstat -ib -I <interface>`."""
    lines = text.splitlines()
    for line in lines[1:]:
        cells = line.split()
        if len(cells) >= 7 and cells[2].startswith("<Link"):
            # the address cell is empty on some interfaces, so the columns are counted from the right:
            # Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
            return int(cells[-5])
    raise CouldNotRead("netstat showed no link row")


def counter(interface: str, env: dict | None = None) -> int:
    return parse_counter(_output(["/usr/sbin/netstat", "-ib", "-I", interface], env, 15))


def sample(seconds: int = 20, interface: str | None = None, env: dict | None = None) -> dict:
    """What arrived in the next `seconds`: the interface's own count, and nettop's split of it (`summary`)."""
    interface = interface or default_interface(env)
    before, began = counter(interface, env), time.monotonic()
    text = _output(["/usr/bin/nettop", "-d", "-x", "-n", "-t", "external", "-J", "bytes_in",
                    "-s", str(seconds), "-L", "2"], env, seconds + 60)
    after, ended = counter(interface, env), time.monotonic()
    return {"interface": interface, "seconds": round(ended - began, 2), "nettop_seconds": seconds,
            "received": after - before, **summary(parse(text))}


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="net_use", description=__doc__.splitlines()[0])
    ap.add_argument("--seconds", type=int, default=20)
    ap.add_argument("--interface")
    args = ap.parse_args(argv)
    try:
        print(json.dumps(sample(args.seconds, args.interface)))
    except CouldNotRead as error:
        print(f"could not read: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
