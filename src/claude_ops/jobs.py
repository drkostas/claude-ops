"""jobs — what `detach` started and has not seen end, so a job a restart of the machine ended is known.

A detached job writes an end line to its log whatever ends it, except when the machine itself stops or
the supervisor is killed outright. Then nothing says that the job is gone: its log stops in the middle,
a waiter waits for a line that never comes, and a session that never set a waiter forgets the job.

So `detach` keeps one small file for each job from before it starts until it has ended, under
`<state folder>/jobs/`, readable by the user alone:

    {"job": "...", "argv": [...], "cwd": "/repo", "log": "/logs/build.log", "session": "...",
     "started": 1767000000.0, "pid": 4242}

The supervisor adds the pid when it starts and removes the file when the job has ended, so a file that
is still there belongs to a job that runs or to one that was lost. `lost` tells the two apart by the
processes: the pid is the supervisor's and also the number of the job's group, and a job is lost when no
process of that group is left, or the pid belongs to a process that started later. A command whose
supervisor was killed goes on, so its job runs until the command ends. `session` is the Claude Code
conversation that started the job (CLAUDE_CODE_SESSION_ID), or null.

    claude-ops jobs                  # every job that has not ended, and whether it runs or was lost
    claude-ops jobs --lost --json    # the lost ones, for a program
    claude-ops jobs --forget ID      # a lost one is dealt with
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence

from . import killguard, proclist

#: how the supervisor learns which file is its job's. It takes the name out of the command's environment
FILE_ENV = "CLAUDE_OPS_JOB_FILE"
#: how long a supervisor may take to write its pid, on a loaded machine too, before its job counts as lost
START_S = 120.0
#: how much later than the job a process with its pid may have started and still be the job itself
SAME_S = 120.0
#: a lost job that nobody dealt with is forgotten after this many days
KEEP_DAYS = 30.0


def folder() -> str:
    return os.path.join(killguard.state_dir(), "jobs")


def _write(path: str, row: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(row, f)
    os.replace(tmp, path)


def remember(argv: Sequence[str], log: str, *, cwd: str | None = None,
             env: Mapping[str, str] | None = None, now: float | None = None) -> str | None:
    """Write the file of a job that is about to start and return its path, or None when it could not
    be written: a job is started all the same."""
    now = time.time() if now is None else now
    job = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now))}-{uuid.uuid4().hex[:8]}"
    path = os.path.join(folder(), f"{job}.json")
    session = os.environ.get("CLAUDE_CODE_SESSION_ID") or (env or {}).get("CLAUDE_CODE_SESSION_ID")
    try:
        os.makedirs(folder(), mode=0o700, exist_ok=True)
        sweep(now=now)
        _write(path, {"job": job, "argv": list(argv), "cwd": os.path.abspath(cwd or os.getcwd()),
                      "log": os.path.abspath(log), "session": session or None, "started": now, "pid": None})
    except OSError:
        return None
    return path


def _started_at(pid: int) -> float | None:
    """When the process `pid` started, in epoch seconds, or None when that could not be read. The kernel is
    asked first, which starts no process, and ps where it does not answer."""
    try:
        row = proclist.one(pid)
    except OSError:
        row = None
    if row is not None:
        return row.started
    said = killguard.process_start(pid)
    try:
        return time.mktime(time.strptime(said, "%a %b %d %H:%M:%S %Y")) if said else None
    except ValueError:
        return None


def is_lost(row: dict, *, now: float | None = None, alive: Callable[[int], bool | None] = proclist.alive,
            started_at: Callable[[int], float | None] = _started_at,
            group_alive: Callable[[int], bool | None] = proclist.group_alive) -> bool:
    """Whether the job of this row is gone without having ended. A process that cannot be asked, or is there
    and whose start cannot be read, counts as the job, since a running job called lost would be started twice.
    With the supervisor gone, the command may still run in the supervisor's group. A group of that number from
    after the machine's last start (process 1 began then) is not the job's."""
    now = time.time() if now is None else now
    pid = row.get("pid")
    if not isinstance(pid, int):
        return now - row["started"] > START_S
    runs = alive(pid)
    if runs is False:
        booted = started_at(1)
        return (booted is not None and row["started"] < booted) or group_alive(pid) is False
    began = started_at(pid) if runs else None
    return began is not None and began - row["started"] > SAME_S


def kept() -> list[dict]:
    """The row of every job that has not ended, oldest first, with nothing asked about its process (`is_lost` asks
    it for one row). A file that cannot be read is left out."""
    rows = []
    try:
        names = sorted(n for n in os.listdir(folder()) if n.endswith(".json"))
    except OSError:
        return []
    for name in names:
        try:
            with open(os.path.join(folder(), name)) as f:
                row = json.load(f)
            rows.append({**row, "job": name[:-len(".json")], "started": float(row["started"])})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return rows


def pending(**how) -> list[dict]:
    """Every job that has not ended, oldest first, each with `lost`."""
    rows = [{**r, "lost": is_lost(r, **how)} for r in kept()]
    # a job that ended between the listing and the look at its process has taken its file with it
    return [r for r in rows if not r["lost"] or os.path.exists(os.path.join(folder(), f"{r['job']}.json"))]


def lost(**how) -> list[dict]:
    """The jobs that are gone without having ended: the machine stopped, or their supervisor was killed."""
    return [r for r in pending(**how) if r["lost"]]


def forget(job: str) -> bool:
    """A lost job is dealt with, so it is listed no more. Whether there was one of that name."""
    if os.path.basename(job) != job or not job:
        return False
    try:
        os.unlink(os.path.join(folder(), f"{job}.json"))
    except OSError:
        return False
    return True


def sweep(*, keep_days: float = KEEP_DAYS, now: float | None = None) -> int:
    """Forget the lost jobs older than `keep_days`. How many."""
    now = time.time() if now is None else now
    old = [r for r in kept() if now - r["started"] > keep_days * 86400]     # the age costs no question, so it goes first
    return sum(forget(r["job"]) for r in old if is_lost(r, now=now))


def command(row: dict) -> str:
    """The command that starts this job again, with the same folder and log."""
    return (f"claude-ops detach --log {shlex.quote(row['log'])} --cwd {shlex.quote(row['cwd'])} -- "
            f"{shlex.join(row['argv'])}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops jobs",
                                description="the detached jobs that have not ended, and which of them were lost")
    p.add_argument("--lost", action="store_true", help="only the lost ones")
    p.add_argument("--json", action="store_true", help="one JSON list")
    p.add_argument("--forget", metavar="ID", help="a lost job is dealt with")
    a = p.parse_args(argv)
    if a.forget:
        if a.forget in {r["job"] for r in pending() if not r["lost"]}:
            print(f"claude-ops jobs: {a.forget} still runs, so it is not forgotten", file=sys.stderr)
            return 2
        if not forget(a.forget):
            print(f"claude-ops jobs: no job {a.forget}", file=sys.stderr)
            return 2
        return 0
    rows = lost() if a.lost else pending()
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["started"]))
        print(f"{r['job']}  {'lost' if r['lost'] else 'runs'}  since {when}\n  {command(r)}")
    return 0


if __name__ == "__main__":
    with contextlib.suppress(BrokenPipeError):
        raise SystemExit(main())
