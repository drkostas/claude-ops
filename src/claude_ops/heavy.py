"""heavy — one heavy job at a time on a shared machine, taken in turn across chats, and none while
memory or disk is short.

    claude-ops heavy <chat> <what> -- <command...>     wait for the turn, run under the memory cap
    claude-ops heavy <chat> <what> --max-hold <minutes> -- <command...>   the same, ended after that long
    claude-ops heavy <chat> <what> --notify -- <command...>   the same, and the result goes to <chat>
    claude-ops heavy <chat> <what> --need-gb <GB> -- <command...>   the same, for a job that needs that much
    claude-ops heavy hold <chat> <what> --pid <pid>   take the slot for a process that already runs
    claude-ops heavy release --pid <pid>              give a held slot back
    claude-ops heavy hold <chat> <what> --pid <pid> --max-wait <s>   the same, but give up after that long
    claude-ops heavy hold ... --max-wait <s> --runs-without gate|any   the same, for a caller that then runs anyway
    claude-ops heavy status                           the machine, who holds the slot, who goes next
    claude-ops heavy status --json                    the same as data, with each waiter's reason kinds

WHY. Several chats on one machine each start builds, emulators, renders, crawls and test suites. Run
together they fill memory and swap, and swap files fill the disk, until everything on the machine
slows down. This is one queue for every heavy job: a job waits for its turn and for room, runs under
a memory cap, and gives the slot back.

THE GATE. A job starts only with HEAVY_MIN_FREE_GB (6) of free and reclaimable memory, macOS not
rating the memory pressure critical, and HEAVY_MIN_DISK_GB (20) free on the data volume; swap over
HEAVY_MAX_SWAP_GB (14) holds it only while the free disk is also under HEAVY_SWAP_DISK_FACTOR (3)
times the swap in use. Swap is history, and hurts only when its files could fill the disk, so the
room it needs grows with the swap and not with the size of the disk: a share of a large disk counted
a hundred gigabytes free as short. The floor is measured the same way, in gigabytes, because what a
job can fill does not grow with the volume either. A tenth of a large disk held back far more than any
job could use, and a tenth of a small one held back too little. Otherwise it waits and says why.

A WAIT ON THE DISK NAMES THE JOB'S OWN FILES. A job held for disk or for swap (whose files fill the disk)
is told once, in its waiting line, which files of its own would free the most if deleted: the largest
OWN_FILES (5) in the folder it runs in, and in each folder HEAVY_OWN_DIRS names (separated as PATH is),
that have not changed for OWN_FILES_AGE_H hours (24) and would free at least HEAVY_OWN_FILES_MIN_MB (100). The
line only names them, and nothing is deleted. A caller whose own finished output fills the disk otherwise
waits without knowing it holds part of the shortage. The size given is what a delete would free now, not
the size the file appears to have: on APFS a cloned copy shares its bytes and frees nothing, and a file
with a second name (a hard link) keeps its data under the other one (freed_bytes). The look takes at most
OWN_FILES_BUDGET_S seconds (3), never follows a link or crosses to another volume, and says when it stopped
early. A swap file is named as the system's own and never as one to remove.

THE CAP. A gate at the start is not enough, since a job that starts within limits can grow. A job
runs in its own process group, and every HEAVY_CHECK seconds (10) the memory of the whole group (top's
MEM, which counts compressed pages) is added up; past HEAVY_MAX_GB (8) the group is ended and the
caller is told why, in its own output. A job that needs more sets HEAVY_MAX_GB on the same line.
A process the job starts in a group or session of its own (a build tool's worker, a server started
with setsid) is still the job's: it is found by its parent pid, counted with the group, and ended
with it. An ended job gets SIGTERM, and SIGKILL after HEAVY_STOP_GRACE seconds (10). Such a process
is remembered from each sample, so it still counts after its parent in the group has ended. When the
job's own process exits, whatever it left running (in its group or outside it) is named in one line
and ended the same way, before the slot is free. HEAVY_KEEP_STRAYS=1 keeps all of it (a job that means
to leave a server running), and a comma-separated list of program names keeps those (adb,watchman).

A JOB THAT QUEUES ITSELF IS REFUSED. A test runner or a deploy script that waits in a queue of its own
holds the slot for as long as it waits there, and every heavy job behind it waits too. HEAVY_SELF_QUEUED
names such programs (space or comma separated). A job whose command names one, as a word of the command,
inside an inline script given as one word (bash -c '...'), or in the text of a file the command names
(a script it runs, read one level down, its comment lines left out), is refused before it waits: it says which program, and that
claude-ops detach runs it in the background instead, and heavy exits 2. A job inside another heavy job
takes no slot, so it is never refused. Without HEAVY_SELF_QUEUED nothing is refused.

A JOB MAY SAY WHAT IT NEEDS. The gate's HEAVY_MIN_FREE_GB (6) is room for a job nobody has measured, and a
small job waited behind it on a machine with plenty of room for that job. A job that knows its size
declares it with --need-gb <GB> or HEAVY_NEED_GB, held between NEED_FLOOR_GB (0.5) and HEAVY_MAX_GB, and
the gate then asks that much free memory instead. A job that declares nothing asks HEAVY_MIN_FREE_GB as
before, and when memory holds it, its first waiting line about memory and its hour note say how to declare
a need, with the peak of the last run of its name that exited 0. The hour note also says how far the most
free memory of the whole wait got from what the job asks and the whole number of GB a job could ask for
and start at once (ceiling_words), because a gate half a GB out of reach for an hour reads exactly like
one that is hopeless, and the two want different repairs. A declaration is not taken on trust. Each job is sampled as it runs, and a peak more than
NEED_SLACK (a quarter) over the need is one line, and it is kept for that job name in HEAVY_STATE_DIR/peaks.
The next run of that name asks the larger of its need and that peak, until a run stays within its need
again. Declared needs add up against free memory as every job does: a waiter beside a job past its turn
still counts the room that job may take again.

THE TURN. Each waiter leaves a ticket. The next holder is the oldest ticket of the chat that held the
slot least recently, so a chat that queues eight jobs takes every other turn instead of all eight
before anyone else. Waiters look every HEAVY_POLL seconds (5). A ticket or a slot whose process is
gone is cleared by whoever looks next. A waiter held back by its gate (one big job run with
HEAVY_MIN_FREE_GB=16, or a machine short of room) is passed over until it has room, so it never holds
up the jobs behind it. Once the gate has held it for HEAVY_OWN_LIMIT_NOTE_MIN minutes (60) it says,
once, what holds it in the gate's own words, whether that is the machine or a limit set in the job's
own environment, and the most memory it saw free when memory was short. `status` shows the same
beside it.

A TURN HAS AN END. A job that has held the slot for HEAVY_TURN_MIN minutes (60) is past its turn:
it keeps running and is never stopped for it, but it gives the slot up, so the next waiter starts
beside it as soon as the machine has room. `status` says how long the slot has been held, and lists
a job past its turn that still runs. A job that should end by itself takes `--max-hold <minutes>`,
and it is ended there with a line that says so.

A JOB PAST ITS TURN MAY GROW BACK. A running job writes its sampled memory, now and its peak so far, to
HEAVY_DIR/taking/<pid>.json each time it is sampled. A waiter that would start beside a job past its turn
counts the room that job may take again (its peak less what it uses now) as memory that is not free, so a
build that shrank between two steps cannot let a second job in that the build then pushes into swap. The
waiter says so in the same measured words, and waits until both fit.

A PID GIVEN AGAIN IS NOT THE JOB. Every record here names a pid: the slot's holder, a job past its turn,
a memory sample and a ticket. The system gives an ended job's pid to another process in time, and a
record checked only for a live pid then held the slot, or counted memory a job could take back, for a
process that was never a job. Each record says when it was written, and the process it names already ran
then, so a live pid whose process started more than SAME_START_S (1 s) later is a newer process, and
the record goes. A start that cannot be read keeps the record. `ps` runs once for all the records one
reader looks at, and only when one of their pids is alive. HEAVY_FAKE_STARTED (an epoch) stands in for
every process's start in tests.

WHAT IT TOOK. Every job's finished or ENDED line says its peak memory, and HEAVY_STATE_DIR/done/<pid>.json
keeps it with the exit code and the minutes, so a chat knows the cap a job needs before running it
again. The peak is the largest of the group's sampled memory and the biggest child's own maximum
resident size, so a job shorter than one check still has one. `--notify` runs the HEAVY_NOTIFY
command with the chat's name and one line (exit code, peak memory, minutes, the job's last line)
when the job ends; with it, the job's output and errors arrive as one stream.

THE SAME FAILURE AGAIN. A caller that retries a job the cap ends every time (a daemon that rebuilds
on each pass) burns the slot for hours while every run fails the same way, and each run on its own
looks like one ordinary failure. So a job that ends the same way HEAVY_REPEAT_FAILS times (3) in a row
(over the cap, at its --max-hold, or with the same exit code) says so: the line names how it failed,
how many times and since when, and with `--notify` it reaches the chat too, at the third failure and
again at the 6th, 12th, 24th and so on. `status` lists every job failing that way in the last
HEAVY_REPEAT_HOURS (24), and `failing()` gives the same to a reader of HEAVY_STATE_DIR.

A RETRY WAITS UNTIL IT CAN FINISH. A job ended at its --max-hold most often ran out of time because the
machine was busy, and starting it again on the same busy machine ends it the same way, after it held the
slot for its whole --max-hold again. So every run keeps, in its done record, the machine it ran on: the
highest 1-minute load per core sampled while it ran (`most_load_per_core`), the least memory the machine
had for it (`least_room_gb`, the memory free plus the job's own footprint, so a job's own size never counts
against it) and the cores (`cores`). When the last run of a job (the same chat and the same name) was ended
at its --max-hold, its next start waits in the queue, passed over like a waiter its gate holds, until the
machine is about as free as during its own runs that finished: the load per core at most the highest its
newest HEAVY_RETRY_RUNS (5) finished runs saw, and the memory free at least the least room they had, each
with HEAVY_RETRY_MARGIN (0.1, a tenth) of slack toward starting. It starts the moment both hold, with no
timer. Two bounds keep it from waiting for more than a job can use: the load it waits for is never under
HEAVY_RETRY_LOAD per core (1, each core busy once, so a job can still get a core), and the memory never
over the largest peak of those runs plus HEAVY_MIN_FREE_GB, the room the gate keeps for everything else. A
job with no finished run on record waits for HEAVY_RETRY_LOAD per core and the free memory its gate asks,
and its line says that this is the default. The load sampled during a run includes the job's own work,
and a reading before a start does not, so the load rule leans toward starting by the job's own share.
`--again` starts it at once, a run that finishes clears the hold, and a job that failed with an exit code
or went over the memory cap is never held: waiting for an idle machine changes neither (a job over the
cap takes the same memory there), so both keep the warning above. A held start says one line with the
load and the memory free now against what it waits for, and with `--notify` its chat is told once.

A RETRY IS NOT JOINED. A job whose last run was ended at its --max-hold keeps the slot for the whole of
its retry: once it is past its turn no other job starts beside it, so the retry has the machine it waited
for. Every other job gives the slot up at its turn as before. This cannot hold the slot for ever, because
it lasts only while the retry runs under a --max-hold of its own, and ends at that --max-hold (with the
time a stop may take) whatever the job does. A retry run without --max-hold gives the slot up at its turn
like any job. `status` says when a holder is such a retry and until when.

A HOLD MAY GIVE UP. `hold` waits as long as it takes. With `--max-wait <seconds>` a hold still waiting after
that long stops, takes its ticket with it, tells HEAVY_HOOK `withdrawn`, says in one line what held it, and
exits 3 when the machine's gate held it (memory, pressure, swap or disk), 4 when the gate was open and the
slot or the turn belonged to other jobs, and 5 when it was a retry waiting until it can finish (see above),
which a caller should not run without the slot, since that is the busy machine the wait avoids. 0 is the slot
taken, 1 the holder's process ended while it waited, and 2 a usage error. A caller that cannot wait for ever
(a CI runner whose job has a time limit, say) can then choose by the code, and run without the slot when the
machine, not another job, is what holds it. Such a caller says so with `--runs-without gate` (it runs without
the slot when the machine's gate held it, and never after a retry's wait) or `--runs-without any` (it runs without the slot whatever held it).
The line then says "stopped waiting after N s and runs without the slot", so a reader of the log does not take
the job for one that failed. A give-up the caller does not run after still says "gave up after N s", and the
exit codes are the same either way.

STATUS AS DATA. `status --json` prints what `status` prints as one JSON object. `machine` is the reading the
gate used (free_gb, swap_gb, disk_free_pct, disk_free_gb, pressure), `short` the kinds of reason and words
that hold a job now, `slot` the holder or null (its `protected_until` is the time, in seconds since the
epoch, to which a retry keeps the slot, else null), `past_turn` the jobs still running past their turn, `waiting`
each waiter in the order it goes next, and `failing` the jobs failing the same way. A waiter's `gate` is null
when only the turn holds it, else its reason `kinds`, the gate's `words`, `held_s`, `most_free_gb` and
`ask_gb`.

A call made inside a heavy job runs at once, inside the outer job's slot and memory cap: the job is
given HEAVY_HELD, the pid that holds the slot. A caller whose ancestor holds the slot with `hold` (a step of a
CI job, or a process that takes the slot before it starts its work) also runs at once and takes no slot, but
nothing caps a hold's work, so such a job runs as any job does, under its own memory cap and --max-hold, and
its memory is sampled for the holder's pid. The job is
also given HEAVY_CHAT and HEAVY_WHAT, the two names it was queued under, so a job that writes a file for
its caller can say whose it is (two callers that queue the same kind of job each wait for their own). A CI
runner can hold the slot for a job from its job-started hook (`hold ... --pid <worker>`) to its
job-completed hook (`release`), and a worker that dies frees it.

ANOTHER RECORD OF THE MACHINE'S JOBS. A machine whose other work is queued somewhere else (a
scheduler that also gives out test slots, say) needs to know when a heavy job waits and when it runs,
so a running heavy job can count against that work too. HEAVY_HOOK names a command that is run with
the event, the chat, the job and the pid that holds or would hold the slot appended: `asked` when a
job starts to wait, `admitted` when it takes the slot, `released` when it gives back a slot it held
(or ends after it was past its turn), `withdrawn` when it stops waiting without the slot (its
holder ended, or the waiter was stopped), and `swapped` when a running job was swapped out (see below).
A job run inside another heavy job tells nothing, since it takes no slot, and one run inside a hold tells only
`swapped`, for the holder's pid. The hook is told and never asked: it runs for at most HEAVY_HOOK_TIMEOUT seconds (5),
and a hook that fails, hangs or is missing never holds up or stops a job. The first failure is said.
A hook that timed out was ended before it could write anything, and a job's own output is often kept
nowhere, so with HEAVY_HOOK_LOG set every failure is also one line in that file: the time, the event,
the chat, the job, the pid and why.

A JOB THE MACHINE SWAPPED OUT IS SAID. A job can hold the slot while it does almost none of its work,
because the system moved its memory to swap: an emulator whose guest stops answering still holds its
gigabytes, and its slot, for as long as nobody notices. Each sample also reads the job's resident size
(what of it is in memory now) and keeps its resident peak. Once the resident size falls under
HEAVY_SWAPPED_SHARE (a quarter) of that peak and of its footprint now, while the machine's swap has grown
since the peak, and the peak was at least HEAVY_SWAPPED_MIN_GB (1 GB), the job says so in one line, with
both sizes and how much swap grew, and HEAVY_HOOK is told `swapped`. The footprint is what tells a
swapped job from one that let its memory go (its big process ended, or it freed what it held): the first
keeps its footprint, the second loses it with its resident size. It is said once, and again only after
the job came back above half its peak or its memory went. The job's sample in TAKING and `status --json` carry `resident_gb`,
`peak_resident_gb` and `swapped_out`, so a scheduler that counts heavy jobs can count a swapped-out one
as the load it is. Nothing is ended for it: the job goes on.

ONE LOG FOR THE MACHINE. Each job says its waits and decisions on its own stderr, which ends in that
job's log. With HEAVY_LOG set, every such line is also appended to that one file with the date, the
time and the pid, so a reader (or a check that waits for a line) finds every job's in one place.

The live state (the slot, the tickets, the turns and the samples of running jobs) lives in HEAVY_DIR
(/tmp/claude-ops-heavy), since it describes processes that a restart ends anyway. The history (what each
finished run took and the machine it ran on, the repeat counts and retry waits read from it, and the peaks
kept for a name's next run) lives in HEAVY_STATE_DIR ($XDG_STATE_HOME/claude-ops/heavy, else
~/.local/state/claude-ops/heavy), so a restart that empties /tmp keeps it. Records an older version kept
under HEAVY_DIR move there the first time a process reads or writes the history. Every caller on the machine
must use the same two folders. macOS only: the memory readings come from vm_stat, sysctl and proc_pid_rusage.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import config, killguard
from .footprint import total_gb, total_resident_gb

DIR = Path(os.environ.get("HEAVY_DIR", "/tmp/claude-ops-heavy"))
SLOT, QUEUE, LAST = DIR / "slot", DIR / "queue", DIR / "last"
#: jobs that held the slot past their turn and gave it up, still running, one file per pid
PAST = DIR / "past"
#: jobs that run now, one file per pid: the memory each uses and its peak so far, as last sampled
TAKING = DIR / "taking"
#: ⭐ THE HISTORY IS KEPT WHERE A RESTART DOES NOT EMPTY IT. DIR describes processes, and a restart ends them,
#: so losing it costs nothing. DONE and PEAKS describe runs that already ended: the repeat count of a job that
#: fails the same way, the machine its finished runs had (which a retry waits for) and the peak a name's next
#: run asks for. Kept under /tmp, one restart reset all three, and a job ended at its limit started again on
#: the next busy machine as if it had never failed.
KEEP = Path(os.environ.get("HEAVY_STATE_DIR")
            or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "claude-ops" / "heavy")
#: jobs that finished, one file per pid: what each took (peak memory, minutes, exit code) and the machine it ran on
DONE = KEEP / "done"
#: how many finished jobs DONE keeps (about 300 bytes each, so well under its 1 MB)
DONE_KEEP = 200
#: the peaks of jobs that took more than they declared, one file per job name, for that name's next run
PEAKS = KEEP / "peaks"
#: how many job names PEAKS keeps
PEAKS_KEEP = 200
#: the least memory a job may declare it needs: a machine with less free than this has no room for anything
NEED_FLOOR_GB = 0.5
#: a sampled peak this share over the declared need is said, and the next run of that name waits for it
NEED_SLACK = 0.25


def _session() -> str | None:
    """The Claude Code session that started this job, when one did (Claude Code sets
    CLAUDE_CODE_SESSION_ID for the commands it runs). It is kept beside the chat name in the ticket,
    the slot and the done record, so a reader can tell which conversation a job belongs to when the
    name it was given is a project's, not a chat's."""
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _num(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


MIN_FREE_GB = _num("HEAVY_MIN_FREE_GB", 6)
MAX_SWAP_GB = _num("HEAVY_MAX_SWAP_GB", 14)
#: swap over its limit holds a job only while the free disk is under this many times the swap (see reasons)
SWAP_DISK_FACTOR = _num("HEAVY_SWAP_DISK_FACTOR", 3)
MIN_DISK_GB = _num("HEAVY_MIN_DISK_GB", 20)
MAX_GB = _num("HEAVY_MAX_GB", 8)
POLL = _num("HEAVY_POLL", 5)
CHECK = _num("HEAVY_CHECK", 10)
STOP_GRACE = _num("HEAVY_STOP_GRACE", 10)
#: How long the leftover-process list may keep growing before it is named anyway. A job that starts a
#: background process and then exits can leave the system still creating it, so one reading of the
#: process table taken at that moment names fewer processes than the job really left, silently. The
#: list is read until two readings agree or this bound passes, and the line that names the processes
#: says which of the two happened, so a short count can never read as a complete one.
STRAY_SETTLE = _num("HEAVY_STRAY_SETTLE", 2)
STRAY_SETTLE_STEP = 0.05
KEEP_STRAYS = os.environ.get("HEAVY_KEEP_STRAYS", "").strip()
#: how much of a script heavy reads for the names of HEAVY_SELF_QUEUED (queues_itself)
SELF_QUEUED_READ = 262144
TURN_MIN = _num("HEAVY_TURN_MIN", 60)
#: how long the gate may hold a waiter before it is told what holds it
OWN_LIMIT_NOTE_MIN = _num("HEAVY_OWN_LIMIT_NOTE_MIN", 60)
#: the settings behind each kind of reason the gate gives, to tell a job's own limit from the machine
LIMIT_VARS = {"memory": ("HEAVY_MIN_FREE_GB", "HEAVY_NEED_GB"), "pressure": (),
              "swap": ("HEAVY_MAX_SWAP_GB", "HEAVY_SWAP_DISK_FACTOR"), "disk": ("HEAVY_MIN_DISK_GB",)}
#: how many runs in a row of one job that fail the same way are worth saying
REPEAT_FAILS = int(_num("HEAVY_REPEAT_FAILS", 3))
#: how far back `status` and failing() look for such a run of failures
REPEAT_HOURS = _num("HEAVY_REPEAT_HOURS", 24)
#: how long the HEAVY_HOOK command may take before it is left behind
HOOK_TIMEOUT = _num("HEAVY_HOOK_TIMEOUT", 5)
#: a job is swapped out when its resident size falls under this share of its resident peak while swap grows
SWAPPED_SHARE = _num("HEAVY_SWAPPED_SHARE", 0.25)
#: a job whose resident peak stays under this many GB is never judged swapped out
SWAPPED_MIN_GB = _num("HEAVY_SWAPPED_MIN_GB", 1)
#: a retry waits for a load per core no higher than its finished runs saw and memory no lower than they had,
#: each with this share of slack toward starting (retry_wait)
RETRY_MARGIN = _num("HEAVY_RETRY_MARGIN", 0.1)
#: how many of a job's newest finished runs set what its retry waits for
RETRY_RUNS = max(1, int(_num("HEAVY_RETRY_RUNS", 5)))
#: the load per core a retry never waits below, and the one it waits for with no finished run on record:
#: 1 is each core busy once, so a job that starts still gets a core
RETRY_LOAD = _num("HEAVY_RETRY_LOAD", 1)
#: how a run ended that its next start waits after (failed_how's words for it)
STARVED = "ended at its --max-hold"
#: what the system tools need, and nothing from the caller's environment
TOOLS_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin"}


def say(msg: str) -> None:
    print(f"{time.strftime('%H:%M')} heavy: {msg}", file=sys.stderr, flush=True)
    log_line(msg)


def log_line(msg: str) -> None:
    """One line in HEAVY_LOG, when it is set, for every line a job says: the date and time, the pid that
    said it and the words. Each job's own output goes to its own log or nowhere, so without it the
    machine's waits and decisions could only be read job by job. A log that cannot be written is left
    alone, since the log only tells."""
    path = os.environ.get("HEAVY_LOG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} pid={os.getpid()} {msg}\n")
    except OSError:
        pass


def _out(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, env=TOOLS_ENV).stdout


def machine() -> tuple[float, float, float, float, float | None]:
    """(free and reclaimable memory GB, swap used GB, data volume free %, macOS's memory pressure
    level: 1 normal, 2 warn, 4 critical, data volume free GB). HEAVY_FAKE_MACHINE ("free swap disk
    [level [disk GB]]") stands in for the readings in tests; without the disk's GB neither disk rule has
    anything to compare with, and both hold nothing. The free share is still read and still shown by
    `status`, so a person sees it; no rule decides on it."""
    fake = os.environ.get("HEAVY_FAKE_MACHINE")
    if fake:
        vals = [float(x) for x in fake.split()]
        return (vals[0], vals[1], vals[2], (vals[3] if len(vals) > 3 else 1.0),
                (vals[4] if len(vals) > 4 else None))
    free = free_gb()
    swap = swap_gb()
    st = os.statvfs("/System/Volumes/Data" if Path("/System/Volumes/Data").exists() else "/")
    disk = st.f_bavail * 100 / st.f_blocks
    disk_gb = st.f_bavail * st.f_frsize / 1e9
    level = _out("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level").strip()
    return (round(free, 1), round(swap, 1), round(disk, 1), float(level) if level.isdigit() else 1.0,
            round(disk_gb, 1))


def free_gb() -> float:
    """Free and reclaimable memory now in GB, the reading machine() gives, alone (HEAVY_FAKE_MACHINE's first
    value in tests). A running job reads it at every check for its done record (least_room_gb)."""
    fake = os.environ.get("HEAVY_FAKE_MACHINE")
    if fake:
        return float(fake.split()[0])
    vm = _out("/usr/bin/vm_stat")
    page = int(re.search(r"page size of (\d+)", vm).group(1)) if "page size of" in vm else 16384
    pages = {k: int(v) for k, v in re.findall(r"Pages (free|inactive|speculative):\s+(\d+)", vm)}
    return round(sum(pages.values()) * page / 1e9, 1)


def load_now() -> tuple[float, int]:
    """(the 1-minute load average, the cores it is shared by), the load being NaN when the system does not give
    it. HEAVY_FAKE_LOAD ("load [cores]") stands in for both in tests."""
    cores = os.cpu_count() or 1
    fake = os.environ.get("HEAVY_FAKE_LOAD")
    if fake:
        vals = [float(x) for x in fake.split()]
        return vals[0], (max(1, int(vals[1])) if len(vals) > 1 else cores)
    try:
        return round(os.getloadavg()[0], 2), cores
    except OSError:
        return math.nan, cores


def swap_gb() -> float:
    """Swap used now in GB, the reading machine() gives, alone (HEAVY_FAKE_MACHINE's second value in tests)."""
    fake = os.environ.get("HEAVY_FAKE_MACHINE")
    if fake:
        vals = fake.split()
        return float(vals[1]) if len(vals) > 1 else 0.0
    m = re.search(r"used = ([\d.]+)M", _out("/usr/sbin/sysctl", "-n", "vm.swapusage"))
    return round(float(m.group(1)) / 1024, 1) if m else 0.0


def reasons(m: tuple, ask_gb: float | None = None) -> list[tuple[str, str]]:
    """What holds a heavy job on a machine read as `m` (machine()'s tuple), each as (kind, words), the kind
    being memory, pressure, swap or disk. Empty when it has room. `ask_gb` is the free memory this job asks
    (gate_gb), MIN_FREE_GB when it is not given."""
    free, swap = m[:2]
    level = m[3] if len(m) > 3 else 1.0
    disk_gb = m[4] if len(m) > 4 else None
    ask = MIN_FREE_GB if ask_gb is None else ask_gb
    why = []
    if free < ask:
        why.append(("memory", f"only {free} GB of memory free (needs {ask:g})"))
    if level >= 4:
        why.append(("pressure", "macOS rates the memory pressure critical"))
    # Swap counts only beside a short disk. Swap used is history: pages pushed out earlier stay in
    # swap until something touches them, so a machine can show many gigabytes of swap with plenty
    # of memory free and macOS rating the pressure normal. Swap hurts when its files fill the disk,
    # so it holds a job only while the free disk is under a few times the swap. A share of the disk
    # was the measure before, and on a large disk it held jobs with far more room than swap could fill.
    if swap > MAX_SWAP_GB and disk_gb is not None and disk_gb < SWAP_DISK_FACTOR * swap:
        why.append(("swap", f"swap at {swap} GB (limit {MAX_SWAP_GB:g}) with {disk_gb:g} GB of disk free "
                            f"(needs {SWAP_DISK_FACTOR:g} times the swap, {round(SWAP_DISK_FACTOR * swap, 1):g} GB)"))
    # The floor is in gigabytes for the same reason the swap rule is. What a job writes does not grow
    # with the volume, so a share of the disk is the wrong unit in both directions: a tenth of a large
    # disk held every job back with about ninety gigabytes free, far more than a job could fill, and a
    # tenth of a small volume let one start with under ten.
    if disk_gb is not None and disk_gb < MIN_DISK_GB:
        why.append(("disk", f"disk at {disk_gb:g} GB free (needs {MIN_DISK_GB:g} GB)"))
    return why


#: kinds of reason whose cause is the machine's memory, so a line about them also names what holds it
MEMORY_KINDS = ("memory", "pressure")
_UNITS = {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def _top_bytes(mem: str) -> float | None:
    """top's MEM column ("16G", "4111M", "512K", with a + or - after it when it moved) in bytes, or None."""
    m = re.fullmatch(r"([\d.]+)([BKMGT])[+-]?", mem.strip())
    return float(m.group(1)) * _UNITS[m.group(2)] if m else None


def biggest_process(top_out: str) -> tuple[int, str, str] | None:
    """(pid, command, MEM as top wrote it) of the first process in `top -o mem` output, or None."""
    rows = top_out.splitlines()
    for i, line in enumerate(rows):
        if line.split()[:3] == ["PID", "COMMAND", "MEM"]:
            for row in rows[i + 1:]:
                parts = row.split()
                if len(parts) >= 3 and parts[0].isdigit() and _top_bytes(parts[-1]) is not None:
                    return int(parts[0]), " ".join(parts[1:-1]), parts[-1]
            return None
    return None


def wired_gb(vm: str) -> float | None:
    """The memory wired down, in GB (as machine() counts free memory), from vm_stat's output, or None."""
    page = int(re.search(r"page size of (\d+)", vm).group(1)) if "page size of" in vm else 16384
    m = re.search(r"Pages wired down:\s+(\d+)", vm)
    return round(int(m.group(1)) * page / 1e9, 1) if m else None


def _try_out(cmd: list[str]) -> str:
    """A command's output, or "" when it cannot run or takes over ten seconds."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=TOOLS_ENV).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def standing_cause() -> str:
    """What holds the machine's memory, for a line that says the gate held a job for memory: the biggest process
    and how much memory is wired, so a reader sees what keeps memory short and does not suspect the gauge. The
    biggest process comes from top, which reads every process's MEM (its footprint, compressed pages included),
    since proc_pid_rusage reads only this user's processes and the biggest is often a system one. It costs about
    a second, so it is read only when such a line is said. HEAVY_FAKE_CAUSE ("<pid> <command> <MEM> <wired GB>")
    stands in for both readings in tests, and a stand-in machine (HEAVY_FAKE_MACHINE) without it reads neither, so
    a test never waits for the real top. A reading that fails is said as such, never guessed."""
    fake = os.environ.get("HEAVY_FAKE_CAUSE")
    if fake is None and os.environ.get("HEAVY_FAKE_MACHINE"):
        fake = ""
    if fake is not None:
        f = fake.split()
        top_out = f"PID COMMAND MEM\n{' '.join(f[:3])}\n" if len(f) >= 3 else ""
        vm = f"Pages wired down: {round(float(f[3]) * 1e9 / 16384)}\n" if len(f) >= 4 else ""
    else:
        # each reading may fail (no top or vm_stat on another system, a top that hangs): it is then said as unread
        top_out = _try_out(["/usr/bin/top", "-l", "1", "-o", "mem", "-n", "1", "-stats", "pid,command,mem"])
        vm = _try_out(["/usr/bin/vm_stat"])
    big = biggest_process(top_out)
    wired = wired_gb(vm)
    if big:
        pid, name, mem = big
        if fake is None:      # top cuts a command at 16 characters: ps gives the whole name, whoever runs it
            full = os.path.basename(_try_out(["/bin/ps", "-o", "comm=", "-p", str(pid)]).strip())
            name = full or name
        said = f"the biggest process is {name} (pid {pid}) at {round(_top_bytes(mem) / 1e9, 1):g} GB"
    else:
        said = "the biggest process could not be read"
    return said + (f", and {wired:g} GB is wired" if wired is not None else ", and the wired memory could not be read")


def cause_if_memory(kinds) -> str:
    """"; " and standing_cause() when `kinds` holds a memory kind, else ""."""
    return f"; {standing_cause()}" if set(kinds) & set(MEMORY_KINDS) else ""


#: kinds of reason a delete on the data volume would ease, so a line about them also names the job's own large files
DISK_KINDS = ("disk", "swap")
#: how many of the job's own files a disk line names
OWN_FILES = 5
#: a file changed within this many hours may still be in use, so it is not named
OWN_FILES_AGE_H = 24
#: a file whose delete would free less than this many MB is not worth naming
OWN_FILES_MIN_MB = _num("HEAVY_OWN_FILES_MIN_MB", 100)
#: how long the look through the job's folders may take, in seconds
OWN_FILES_BUDGET_S = 3.0
#: where macOS keeps its swap files (also matched by name, swapfile followed by digits)
SWAP_DIRS = ("/System/Volumes/VM", "/private/var/vm")
_SWAP_NAME = re.compile(r"swapfile\d*")
#: getattrlist: ATTR_CMN_RETURNED_ATTRS, ATTR_CMNEXT_PRIVATESIZE, FSOPT_ATTR_CMN_EXTENDED | FSOPT_NOFOLLOW
_RETURNED, _PRIVATESIZE, _CMN_EXTENDED_NOFOLLOW = 0x80000000, 0x00000008, 0x00000021
_libc: list = []


def _private_size(path: str) -> int | None:
    """The bytes of `path` that are not shared with a clone or a snapshot, which macOS reports as freed at once
    if the file is deleted (getattrlist, ATTR_CMNEXT_PRIVATESIZE), or None where it cannot say (another system,
    an older macOS, a file it refuses to read)."""
    if sys.platform != "darwin":
        return None
    import ctypes
    import ctypes.util
    import struct

    class _AttrList(ctypes.Structure):
        _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_uint16),
                    ("commonattr", ctypes.c_uint32), ("volattr", ctypes.c_uint32), ("dirattr", ctypes.c_uint32),
                    ("fileattr", ctypes.c_uint32), ("forkattr", ctypes.c_uint32)]
    try:
        if not _libc:
            _libc.append(ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True))
        want = _AttrList(5, 0, _RETURNED, 0, 0, 0, _PRIVATESIZE)
        buf = ctypes.create_string_buffer(64)
        if _libc[0].getattrlist(os.fsencode(path), ctypes.byref(want), buf, len(buf), _CMN_EXTENDED_NOFOLLOW) != 0:
            return None
        # the length, then the attributes returned (five groups), then the private size
        returned_fork = struct.unpack_from("=I5I", buf.raw)[5]
        return struct.unpack_from("=q", buf.raw, 24)[0] if returned_fork & _PRIVATESIZE else None
    except (OSError, AttributeError, TypeError):
        return None


def freed_bytes(path: str, st: os.stat_result) -> int:
    """What deleting `path` would free now. A file with a second name (a hard link) frees nothing, since its data
    stays under the other name. On macOS it is the private size (_private_size), so a cloned copy that shows
    gigabytes frees what is its own and no more. Where that cannot be read, the blocks the file holds."""
    if st.st_nlink > 1:
        return 0
    private = _private_size(path)
    if private is not None:
        return private
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def is_swap_file(path: str) -> bool:
    """True for a file the system swaps to, which is never the job's to remove."""
    folder = os.path.dirname(path)
    return (any(folder == d or folder.startswith(d + os.sep) for d in SWAP_DIRS)
            or bool(_SWAP_NAME.fullmatch(os.path.basename(path))))


def own_folders() -> list[str]:
    """The folders whose files are the job's own: the one it runs in, and each one HEAVY_OWN_DIRS names. A stand-in
    machine (HEAVY_FAKE_MACHINE) reads only HEAVY_OWN_DIRS, so a test never looks through the folder it runs from."""
    named = [d for d in os.environ.get("HEAVY_OWN_DIRS", "").split(os.pathsep) if d.strip()]
    here = [] if os.environ.get("HEAVY_FAKE_MACHINE") else [os.getcwd()]
    folders = []
    for d in here + named:
        d = os.path.realpath(os.path.expanduser(d.strip()))     # one folder named two ways is read once
        if d not in folders and os.path.isdir(d):
            folders.append(d)
    return folders


def own_files(folders: list[str], now: float | None = None, budget_s: float | None = None,
              freed=freed_bytes) -> tuple[list[tuple[str, int]], bool]:
    """The job's own files that would free the most if deleted, largest first, as (path, bytes), at most OWN_FILES,
    each unchanged for OWN_FILES_AGE_H hours and freeing at least OWN_FILES_MIN_MB, and whether every folder was read
    to the end. It never follows a link, never crosses to another volume, reads a file found twice once, and stops
    after `budget_s` (OWN_FILES_BUDGET_S). A folder or file it may not read is passed over."""
    now = time.time() if now is None else now
    stop = time.monotonic() + (OWN_FILES_BUDGET_S if budget_s is None else budget_s)
    old_before = now - OWN_FILES_AGE_H * 3600
    least = OWN_FILES_MIN_MB * 1024 * 1024
    found: dict[tuple[int, int], tuple[int, str]] = {}
    complete = True
    for top in folders:
        try:
            device = os.stat(top).st_dev
        except OSError:
            continue
        stack = [top]
        while stack:
            if time.monotonic() > stop:
                complete = False
                break
            folder = stack.pop()
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            for e in entries:
                try:                       # a link is neither a folder nor a file here, so it is never followed
                    st = e.stat(follow_symlinks=False)
                    if e.is_dir(follow_symlinks=False):
                        if st.st_dev == device:
                            stack.append(e.path)
                        continue
                    if not e.is_file(follow_symlinks=False) or st.st_mtime > old_before:
                        continue
                    # the blocks a file holds bound what its delete can free, so a small one costs no system call
                    if getattr(st, "st_blocks", st.st_size // 512 + 1) * 512 < least:
                        continue
                    size = freed(e.path, st)
                except OSError:
                    continue
                if size >= least:          # met again by another path: the first one it was found by stands
                    found.setdefault((st.st_dev, st.st_ino), (size, e.path))
        if not complete:
            break
    biggest = sorted(found.values(), reverse=True)[:OWN_FILES]
    return [(path, size) for size, path in biggest], complete


def _gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def own_files_words(folders: list[str] | None = None, found: tuple[list[tuple[str, int]], bool] | None = None) -> str:
    """The sentence a waiting line about the disk ends with: the job's own files that would free the most if deleted,
    each with that size, or that none of its files would free OWN_FILES_MIN_MB. "" when it has no folder to look in.
    `found` is own_files' answer, read here when it is not given."""
    folders = own_folders() if folders is None else folders
    if not folders:
        return ""
    files, complete = own_files(folders) if found is None else found
    where = " and ".join(folders)
    cut = "" if complete else f" (the look stopped after {OWN_FILES_BUDGET_S:g} s, so a larger one may be missed)"
    if not files:
        return (f". No file in {where} unchanged for {OWN_FILES_AGE_H:g} hours would free {OWN_FILES_MIN_MB:g} MB "
                f"or more if deleted{cut}")
    names = []
    for path, size in files:
        shown = os.path.relpath(path, folders[0]) if path.startswith(folders[0] + os.sep) else path
        names.append(f"{shown} {_gb(size)}" + (" (the system's own swap or sleep file, never to remove)"
                                               if is_swap_file(path) else ""))
    return (f". The job's own files unchanged for {OWN_FILES_AGE_H:g} hours that would free the most if deleted, "
            f"in {where}: " + ", ".join(names) + f". Nothing is deleted{cut}")


def files_if_disk(kinds) -> str:
    """own_files_words() when `kinds` holds a disk kind, else ""."""
    return own_files_words() if set(kinds) & set(DISK_KINDS) else ""


def short(m: tuple) -> str:
    """Why the machine is too short to start a heavy job, or ""."""
    return "; ".join(words for _kind, words in reasons(m))


def declared_need(given: str | None = None) -> tuple[float | None, tuple[str, str] | None]:
    """(the memory this job says it needs, where that came from and its words), from `given` (--need-gb) or
    else HEAVY_NEED_GB, held between NEED_FLOOR_GB and MAX_GB. (None, None) when it declares nothing, and its
    gate then asks MIN_FREE_GB. A value that is not a number is said and left out, as if none was declared."""
    name = "--need-gb" if given is not None else "HEAVY_NEED_GB"
    raw = given if given is not None else os.environ.get("HEAVY_NEED_GB", "")
    if not str(raw).strip():
        return None, None
    try:
        need = float(raw)
    except ValueError:
        need = math.nan
    if not math.isfinite(need):
        say(f"{name} {raw!r} is not a number of GB, so this job asks {MIN_FREE_GB:g} GB free like one that "
            "declares nothing")
        return None, None
    held = round(min(max(need, NEED_FLOOR_GB), MAX_GB), 2)
    if held != need:
        say(f"{name} {need:g} is held to {held:g} GB, between the floor of {NEED_FLOOR_GB:g} GB and the "
            f"{MAX_GB:g} GB memory cap")
    return held, (name, f"{name} {raw}" if name == "--need-gb" else f"{name}={raw}")


_carried = [False]


def carry_over() -> None:
    """Move the history an older version kept under DIR (its done and peaks folders) into KEEP, once a process.
    A record already in KEEP wins over one with the same name. A folder that cannot be read or moved, or that
    another process is moving at the same moment, is left for the next process, so nothing is said."""
    if _carried[0]:
        return
    _carried[0] = True
    for old, new in ((DIR / "done", DONE), (DIR / "peaks", PEAKS)):
        try:
            if not old.is_dir() or old.resolve() == new.resolve():
                continue
            new.mkdir(parents=True, exist_ok=True)
            for f in old.glob("*.json"):
                if (new / f.name).exists():
                    f.unlink(missing_ok=True)
                else:
                    shutil.move(str(f), str(new / f.name))
            old.rmdir()
        except OSError:
            pass


def _peak_file(what: str) -> Path:
    return PEAKS / f"{hashlib.sha256(what.encode()).hexdigest()[:20]}.json"


def kept_peak(what: str) -> float:
    """The peak the last run of `what` took over its declared need, kept for its next run, or 0."""
    carry_over()
    try:
        return float(json.loads(_peak_file(what).read_text()).get("peak_gb", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def gate_gb(what: str, need: float | None) -> float:
    """The free memory the gate asks for a run of `what`: MIN_FREE_GB when it declares no need, else the larger
    of its need and the peak its last run took over that need (kept_peak), never above MAX_GB."""
    if need is None:
        return MIN_FREE_GB
    return round(min(max(need, kept_peak(what)), MAX_GB), 2)


def judge_need(chat: str, what: str, need: float | None, peak: float) -> str | None:
    """After a run that declared `need`: a peak more than NEED_SLACK over it is kept for the next run of `what`
    and said, in one line that is returned. A run that stayed within its need drops a peak kept before, and its
    next run asks the need again. Nothing for a run that declared nothing."""
    if need is None:
        return None
    carry_over()
    f = _peak_file(what)
    if peak > need * (1 + NEED_SLACK):
        try:
            PEAKS.mkdir(parents=True, exist_ok=True)
            for old in sorted(PEAKS.glob("*.json"), key=lambda x: x.stat().st_mtime)[:-(PEAKS_KEEP - 1) or None]:
                if old != f:
                    old.unlink(missing_ok=True)
            tmp = f.with_name(f".{f.name}")
            tmp.write_text(json.dumps({"chat": chat, "what": what, "need_gb": need, "peak_gb": peak,
                                       "at": time.strftime("%Y-%m-%d %H:%M"), "session": _session()}))
            os.replace(tmp, f)
        except OSError:
            pass
        line = (f"{what} took {peak:g} GB, more than a quarter over the {need:g} GB it declares, so its next "
                f"run waits for {min(peak, MAX_GB):g} GB free. Declare what it takes, or make it use less.")
        say(line)
        return line
    if f.exists():
        f.unlink(missing_ok=True)
        say(f"{what} took {peak:g} GB, within the {need:g} GB it declares, so its next run asks {need:g} GB "
            "again")
    return None


#: what a job held for memory that declared no need is told. It asks MIN_FREE_GB, the amount for a job nobody
#: measured, which a small job may not see free for hours on a busy machine
NEED_HINT = ("A job that needs less memory can say so with --need-gb <GB> or HEAVY_NEED_GB, and then waits only "
             "until that much is free")


def need_words(last_gb: float | None = None) -> str:
    """Pure. NEED_HINT, and with `last_gb` (last_peak) the peak of the last run of the same name that exited 0."""
    if last_gb is None:
        return NEED_HINT
    return NEED_HINT + f" (its last run under this name that exited 0 peaked at {last_gb:g} GB)"


def ceiling_words(most_free: float, ask: float, minutes: float, can_declare: bool = True) -> str:
    """Pure. What the ceiling of a memory wait says: the most free memory the gate saw while it held the
    job, how far that is from what the job asks, how long it has been that way, and the whole number of GB
    a job could ask for instead and start at once. `can_declare` is False for a job that has already
    declared its need, which has nothing left to declare.

    It says the GAP, and never that waiting is hopeless, because the data does not support that sentence.
    Measured over nine days of one busy machine's gate log: of the eight waits that reached the one-hour
    note, every ceiling was 0.1 to 0.6 GB short of the ask, and five of the eight ran anyway, three of
    them within 46 minutes of the note. A line telling a job to give up would have been wrong in five
    cases out of eight, and the two that waited six hours still started, so there is no stretch of time
    to pick and none is picked here. The gap is true of every case, and in all eight a job asking for a
    whole GB below its own ceiling would have started at once.

    A ceiling that has reached the ask says the other thing worth knowing, that memory has been free
    during this wait, so the gate can open again with nothing on the machine changing.
    """
    counts = "free and reclaimable, which is what this gate counts"
    if most_free >= ask:
        return (f", and the most memory free ({counts}) in that time reached {most_free:g} GB, at or above "
                f"the {ask:g} GB it asks for, so memory has been free during this wait and the gate can "
                f"open again with nothing changing")
    gap = round(ask - most_free, 1)
    said = (f", and the most memory free ({counts}) in that time was {most_free:g} GB, {gap:g} GB short of "
            f"the {ask:g} GB it asks for, which it has not reached in {_ago(minutes)}")
    whole = int(most_free)
    if can_declare and whole >= 1:
        said += f": a job that asked for {whole} GB would have started"
    return said


def last_peak(what: str, records: list[dict] | None = None) -> float | None:
    """The peak, in GB, of the newest run of `what` that exited 0 among `records` (done_jobs() when not given),
    or None when there is no such run with a peak above 0. A failed run is left out, since it may have ended
    before it took what it needs."""
    runs = [r for r in (done_jobs() if records is None else records) if str(r.get("what")) == what]
    for r in sorted(runs, key=lambda r: float(r["end"]), reverse=True):
        try:
            rc, peak = int(r.get("rc", 1)), float(r.get("peak_gb") or 0)
        except (TypeError, ValueError):
            continue
        if rc == 0 and peak > 0:
            return peak
    return None


def held_note(why: str, kinds: set[str], minutes: float, most_free: float, ask_gb: float | None = None,
              declared: tuple[str, str] | None = None, cause: str = "", last_gb: float | None = None) -> str:
    """What a waiter says once its gate has held it for OWN_LIMIT_NOTE_MIN: for how long, what holds it in the
    gate's own words, whether that is a limit set in the job's own environment or the machine, and what would
    let it start. `ask_gb` is the free memory the job asks (MIN_FREE_GB when not given), and `declared` is
    where its declared need came from and its words, ("--need-gb", "--need-gb 2") say, when it declared one:
    its memory limit is then that need and not HEAVY_MIN_FREE_GB. `cause` (cause_if_memory) follows the gate's words.
    A job held for memory with no declared need is told how to declare one (need_words, with `last_gb`)."""
    own: list[tuple[str, str]] = []
    for k in sorted(kinds):
        if k == "memory" and declared:
            own.append(declared)
            continue
        own += [(v, f"{v}={os.environ[v]}") for v in LIMIT_VARS.get(k, ())
                if v in os.environ and v != "HEAVY_NEED_GB"]
    note = (f"the gate has held this job for {_ago(minutes)}: {why}{cause}. "
            + (f"That is this job's own limit ({', '.join(words for _name, words in own)})"
               if own else "That is the machine, not a limit this job set"))
    if "memory" in kinds:
        note += ceiling_words(most_free, MIN_FREE_GB if ask_gb is None else ask_gb, minutes,
                              can_declare=not declared)
    if own:
        return note + f". Lower {' or '.join(name for name, _words in own)} to what the job needs, or stop the job"
    needs = {"memory": "free memory", "pressure": "free memory", "swap": "free disk", "disk": "free disk",
             "retry": "room, as much as its runs that finished had"}
    room = " and ".join(dict.fromkeys(needs[k] for k in sorted(kinds) if k in needs)) or "room"
    note += f". It starts when the machine has more {room}, or stop the job"
    if "memory" in kinds and not declared:
        note += ". " + need_words(last_gb)
    return note


def alive(pid: int) -> bool:
    """Whether `pid` is a live process; another user's process counts as alive, and a pid that
    cannot be told is taken as gone."""
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


#: ps prints a start to the second, so a job's process reads as started at most this long after its record
SAME_START_S = 1.0


def starts() -> dict[int, float]:
    """Every process's start, as epoch seconds by pid, from one `ps`; empty when it cannot be read.
    HEAVY_FAKE_STARTED (an epoch) stands in for every process's start in tests."""
    fake = os.environ.get("HEAVY_FAKE_STARTED")
    if fake:
        return _FakeStarts(float(fake))
    return {pid: p["started"].timestamp() for pid, p in config.processes().items()}


class _FakeStarts(dict):
    def __init__(self, at: float):
        super().__init__()
        self.at = at

    def get(self, pid, default=None):
        return self.at


class Starts:
    """starts() for a caller that reads several records: `ps` runs once, and only when a live pid needs it."""

    def __init__(self):
        self._table: dict[int, float] | None = None

    def get(self, pid: int) -> float | None:
        if self._table is None:
            self._table = starts()
        return self._table.get(pid)


def same_job(pid: int, at, started: Starts | None = None) -> bool:
    """Whether `pid` is still the process a record names. The record was written at `at` (epoch seconds) by
    or for a process that already ran, so a live pid whose process started later is a newer process the
    system gave the same pid after the job ended, and the record is stale. A start that cannot be read, or a
    record without a time, keeps the job."""
    if not alive(pid):
        return False
    try:
        at = float(at)
    except (TypeError, ValueError):
        return True
    began = (started or Starts()).get(int(pid))
    return began is None or began <= at + SAME_START_S


def holder() -> dict | None:
    try:
        return json.loads((SLOT / "who.json").read_text())
    except (OSError, ValueError):
        return None


def held_min(h: dict) -> float:
    """How long a holder has held the slot, in minutes."""
    return (time.time() - float(h.get("at", time.time()))) / 60


def past_turn(h: dict | None) -> bool:
    return h is not None and held_min(h) > TURN_MIN


def protected(h: dict | None) -> bool:
    """Whether holder `h` is a retry that keeps the slot past its turn (A RETRY IS NOT JOINED): until the
    `protect_until` its own --max-hold set, and never after it, whatever the job does."""
    try:
        return h is not None and time.time() < float(h.get("protect_until") or 0)
    except (TypeError, ValueError):
        return False


def kept_words(h: dict | None) -> str:
    """Pure but for the clock. What the words about a holder past its turn that keeps the slot add, or ""."""
    if not (past_turn(h) and protected(h)):
        return ""
    until = time.strftime("%H:%M", time.localtime(float(h["protect_until"])))
    return (f", past its turn of {TURN_MIN:g} min, but it is a retry of a run its --max-hold ended, so it keeps "
            f"the slot to its end and nothing starts beside it (until {until} at the latest)")


def taking(pid: int, now_gb: float, peak_gb: float, resident_gb: float | None = None,
           peak_resident_gb: float | None = None, swapped_out: bool = False) -> None:
    """Write what the job of slot pid `pid` uses now and its peak so far, for a waiter beside it, with its
    resident size, its resident peak and whether it is swapped out now (swapped_words), when given."""
    rec = {"now_gb": round(now_gb, 2), "peak_gb": round(peak_gb, 2), "at": time.time()}
    if resident_gb is not None:
        rec.update(resident_gb=round(resident_gb, 2), peak_resident_gb=round(peak_resident_gb or 0.0, 2),
                   swapped_out=bool(swapped_out))
    try:
        TAKING.mkdir(parents=True, exist_ok=True)
        tmp = TAKING / f".{pid}.json"
        # ⚠️ One line with json.dumps' default separators: a shell scheduler matches `"swapped_out": true` as
        # text (tests/test_heavy_swapped.py holds it), so a new format must change such readers too.
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, TAKING / f"{pid}.json")
    except OSError:
        pass


def sampled(h: dict | None) -> dict:
    """The resident figures of holder `h`'s last sample (resident_gb, peak_resident_gb, swapped_out), or
    each None when it wrote none yet or its sample has no resident size."""
    rec = {}
    try:
        rec = json.loads((TAKING / f"{int(h['pid'])}.json").read_text()) if h else {}
    except (KeyError, TypeError, ValueError, OSError):
        pass
    return {k: rec.get(k) for k in ("resident_gb", "peak_resident_gb", "swapped_out")}


def may_take_again(h: dict | None, started: Starts | None = None) -> tuple[float, float]:
    """(GB the job of holder `h` may take again, its peak so far): its sampled peak less what it uses now,
    (0, 0) when it has written no sample or has ended. `started` is a caller's Starts, shared across its reads."""
    if not h:
        return 0.0, 0.0
    try:
        pid = int(h["pid"])
        rec = json.loads((TAKING / f"{pid}.json").read_text())
        now, peak = float(rec.get("now_gb", 0)), float(rec.get("peak_gb", 0))
    except (KeyError, TypeError, ValueError, OSError):
        return 0.0, 0.0
    if not same_job(pid, h.get("at"), started):
        return 0.0, 0.0
    return round(max(0.0, peak - now), 1), peak


def taking_back(h: dict | None, started: Starts | None = None) -> tuple[float, str]:
    """(GB every running job past its turn may take again, the words for it): the slot's holder when it is past
    its turn, and each job that gave the slot up and still runs (past_jobs). A job that took over the slot is
    within its turn, and the one it took over from keeps running in PAST, so both are read. Every record read here
    shares one Starts, the caller's when it gives one."""
    started = Starts() if started is None else started
    jobs = ([h] if past_turn(h) else []) + [j for j in past_jobs(started) if not h or int(j["pid"]) != int(h["pid"])]
    got = [(j, *may_take_again(j, started)) for j in jobs]
    got = [(j, back, top) for j, back, top in got if back > 0]
    if not got:
        return 0.0, ""
    total = round(sum(back for _j, back, _top in got), 1)
    j, back, top = max(got, key=lambda g: g[1])
    if len(got) == 1:
        return total, (f"{j['chat']}: {j['what']}, past its turn, takes back the {back:g} GB under its peak "
                       f"of {top:g} GB")
    return total, (f"{len(got)} jobs past their turn take back {total:g} GB, the most {j['chat']}: {j['what']} "
                   f"with {back:g} GB under its peak of {top:g} GB")


def _ago(minutes: float) -> str:
    m = int(minutes)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def past_jobs(started: Starts | None = None) -> list[dict]:
    """The jobs that gave the slot up past their turn and still run; a file whose job ended goes, and so does
    one whose pid now belongs to a newer process (same_job)."""
    out = []
    started = Starts() if started is None else started
    for f in sorted(PAST.glob("*.json")) if PAST.is_dir() else []:
        try:
            j = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if same_job(int(j["pid"]), j.get("at"), started):
            out.append(j)
        else:
            f.unlink(missing_ok=True)
    return out


def clear_stale(started: Starts | None = None) -> None:
    """A slot whose holder is gone is free; one made but never filled is free after a minute.

    A holder that gives the slot back removes its record and then the folder, so a look that finds
    the folder but no record may find no folder a moment later. That is a slot given back, not an
    error: it raised FileNotFoundError here, and the waiter that looked ended without running its job
    (about 1 job in 45 when twelve short jobs queued at once).

    A holder or a sample whose pid now belongs to a newer process is gone too (same_job): the system
    gives an ended job's pid to another process in time, and that slot was held by nobody until a person
    removed it."""
    started = Starts() if started is None else started
    for f in TAKING.glob("*.json") if TAKING.is_dir() else ():
        try:
            pid = int(f.stem)
            try:
                at = json.loads(f.read_text()).get("at")
            except ValueError:
                at = None
            if not same_job(pid, at, started):
                f.unlink(missing_ok=True)       # a job killed before it could remove its own sample
        except (ValueError, OSError):
            pass
    if not SLOT.is_dir():
        return
    h = holder()
    if h is None:
        try:
            made = SLOT.stat().st_mtime
        except OSError:
            return
        if time.time() - made > 60:
            shutil.rmtree(SLOT, ignore_errors=True)
    elif not same_job(int(h["pid"]), h.get("at"), started):
        shutil.rmtree(SLOT, ignore_errors=True)


def waiters(started: Starts | None = None) -> list[dict]:
    """The live tickets, oldest first; a ticket whose waiter is gone is removed, and so is one whose pid now
    belongs to a newer process (same_job, with the time in the ticket's name)."""
    out = []
    started = Starts() if started is None else started
    for t in sorted(QUEUE.glob("*.json")) if QUEUE.is_dir() else []:
        try:
            w = json.loads(t.read_text())
        except (OSError, ValueError):
            continue
        try:
            made = int(t.name.split(".", 1)[0]) / 1e9
        except ValueError:
            made = None
        if same_job(int(w["waiter"]), made, started):
            out.append({**w, "ticket": t.name})
        else:
            t.unlink(missing_ok=True)
    return out


def last_held(chat: str) -> float:
    try:
        return (LAST / chat).stat().st_mtime
    except OSError:
        return 0.0


def turn_order(ws: list[dict]) -> list[dict]:
    """The waiters in the order they will get the slot: round robin across chats, the chat that
    held it least recently first, and each chat's own tickets oldest first."""
    by_chat: dict[str, list[dict]] = {}
    for w in ws:
        by_chat.setdefault(w["chat"], []).append(w)
    rounds = max((len(v) for v in by_chat.values()), default=0)
    chats = sorted(by_chat, key=lambda c: (last_held(c), by_chat[c][0]["ticket"]))
    return [by_chat[c][i] for i in range(rounds) for c in chats if i < len(by_chat[c])]


def _ticket(chat: str, what: str, holder_pid: int, need_gb: float | None = None) -> Path:
    """A waiter's ticket. `need_gb` is the free memory a job that declared its need asks, None for one that
    declared nothing."""
    QUEUE.mkdir(parents=True, exist_ok=True)
    t = QUEUE / f"{time.time_ns():020d}.{os.getpid()}.json"
    t.write_text(json.dumps({"chat": chat, "what": what, "waiter": os.getpid(),
                             "pid": holder_pid, "since": time.strftime("%H:%M"), "session": _session(),
                             "need_gb": need_gb}))
    return t


def _mark(ticket: Path, why: str, held: dict | None = None, kinds: list[str] | None = None) -> None:
    """Write into this waiter's ticket what holds it back by its own gate ("" for nothing), so the
    others' turn order can pass over it, and since when its gate has held it, the most memory
    free in that time and the free memory this job asks for ({"at", "most_free_gb", "ask_gb"}), for
    status. The ask is the job's own: status runs in another process, whose HEAVY_MIN_FREE_GB may
    not be the waiting job's, so a reader that took its own would name the wrong number. Written whole and renamed, so no reader
    sees half a file, and only when something changed. `kinds` are the kinds of reason (memory, pressure,
    swap, disk) behind `why`, for `status --json`."""
    try:
        w = json.loads(ticket.read_text())
    except (OSError, ValueError):
        return
    held = held or {}
    kinds = kinds or []
    if w.get("short", "") == why and w.get("held") == held and w.get("kinds", []) == kinds:
        return
    w["short"], w["held"], w["kinds"] = why, held, kinds
    tmp = ticket.with_name(ticket.name + ".tmp")
    tmp.write_text(json.dumps(w))
    tmp.replace(ticket)


def wait_key(held: list[tuple[str, str]], why: str) -> tuple:
    """What a waiting line is about, so a waiter says a new one only when this changes. The gate's
    words carry figures that move on almost every poll (the memory free, the swap), and a job the gate
    held for hours printed a line each time one of them moved, thousands in one CI log. So while the
    gate holds a job, a line is about the kinds of reason (memory, pressure, swap, disk), and a new one
    is said when a kind comes or goes. The turn's words (who holds the slot, how many jobs go first)
    are said whenever they change."""
    if held:
        return ("gate", tuple(sorted({kind for kind, _words in held})))
    return ("turn", why)


#: `hold --max-wait` gave up on the machine (the gate: memory, pressure, swap or disk), and on a holder or the turn
EXIT_GAVE_UP_GATE = 3
EXIT_GAVE_UP_HOLDER = 4
#: `hold --max-wait` gave up while it was a retry waiting until the machine is as free as when it last finished
#: (A RETRY WAITS UNTIL IT CAN FINISH): its own code, because running it without the slot is the very start the
#: wait avoids, where a caller may run without the slot after a give-up on the gate
EXIT_HELD_RETRY = 5
#: what `hold --runs-without` takes: the caller runs without the slot after a give-up on the gate, or after any
RUNS_WITHOUT = ("gate", "any")


class GaveUp(Exception):
    """wait_turn(max_wait=...) ran out of time. `gate` is True when the last look found the machine's gate
    holding the job (then `kinds` are the kinds of reason: memory, pressure, swap, disk), False when the gate
    was open and the slot or the turn was held by another job."""

    def __init__(self, gate: bool, kinds: list[str], waited: float, why: str):
        super().__init__(why)
        self.gate, self.kinds, self.waited, self.why = gate, kinds, waited, why


def gave_up_line(what: str, g: GaveUp, runs_without: str | None = None) -> str:
    """Pure but for the memory reading a gate on memory adds. The line a `hold --max-wait` that gave up says.
    With `runs_without` ("gate" or "any") the caller runs the job without the slot after such a give-up, so the
    line says it stopped waiting and runs without the slot, and does not read as a job that failed."""
    who = f"the machine's gate ({', '.join(g.kinds)})" if g.gate else "another job holding the slot or the turn"
    if "retry" in g.kinds:
        who = "its wait for the machine to be as free as during its runs that finished"
    runs = runs_without == "any" or (runs_without == "gate" and g.gate and "retry" not in g.kinds)
    how = (f"stopped waiting after {g.waited:.0f} s and runs without the slot" if runs
           else f"gave up after {g.waited:.0f} s")
    return f"{what} {how}, held by {who}: {g.why}" + (cause_if_memory(g.kinds) if g.gate else "")


def wait_turn(chat: str, what: str, holder_pid: int, need: float | None = None,
              declared: tuple[str, str] | None = None, max_wait: float | None = None,
              max_hold: float | None = None, again: bool = False, tell: bool = False) -> bool:
    """Wait for this caller's turn, then take the slot for `holder_pid`. False when `holder_pid`
    ended while it waited (a CI worker that was cancelled). `need` is the memory the job declares
    (declared_need), and `declared` where that came from: the gate then asks gate_gb instead of
    MIN_FREE_GB. With `max_wait` (seconds) a caller that is still waiting after that long stops: its ticket
    goes, HEAVY_HOOK is told `withdrawn`, and GaveUp says whether the gate or a holder was in the way.

    When the last run of this job was ended at its --max-hold (retry_wait), it also waits until the machine is
    about as free as during its runs that finished, unless `again`, and with `tell` its chat is told once that
    it waits. `max_hold` is the job's own --max-hold: a retry admitted with one keeps the slot past its turn
    until then (A RETRY IS NOT JOINED)."""
    began = time.time()
    ask = gate_gb(what, need)
    if need is not None and ask > need:
        say(f"{what} took {kept_peak(what):g} GB on its last run, over the {need:g} GB it declares, so it "
            f"waits for {ask:g} GB free")
        if declared:
            declared = (declared[0], f"{declared[1]}, raised to {ask:g} GB by its last run's peak")
    retry = retry_wait(chat, what, need)
    if retry is not None and again:
        say(f"{what}'s last run was ended at its --max-hold, and --again starts it without waiting for the "
            "machine to be as free as during its runs that finished")
    told = False
    ticket = _ticket(chat, what, holder_pid, ask if need is not None else None)
    hook("asked", chat, what, holder_pid)
    took = False
    said: tuple | None = None
    # A long hold is said, once: a job that asks for more free memory than the machine ever has, or
    # waits on a machine short of room, would otherwise wait for hours with only its first waiting
    # line. While its gate holds it, the waiter keeps since when, what kinds of reason held it and
    # the most memory it saw free, says them once after OWN_LIMIT_NOTE_MIN, and status shows them
    # beside it. A moment with room starts the count again.
    held_since, most_free, noted, kinds = None, 0.0, False, set()
    # A job with no declared need that memory holds is told how to declare one (need_words), once in its waiting
    # lines and again in its held note, with the peak of the last run of its name that exited 0, read when first said.
    hinted = False
    # A job held for disk or swap is told once which of its own files would free the most (own_files_words).
    pointed = False
    last: list[float | None] = []

    def peak() -> float | None:
        if not last:
            last.append(last_peak(what))
        return last[0]

    try:
        while True:
            if not alive(holder_pid):
                return False
            # One look at the process table for the whole poll: under load one `ps` took most of a second of
            # wall time, and each reader below made its own.
            started = Starts()
            clear_stale(started)
            m = machine()
            held = reasons(m, ask)
            # beside jobs past their turn, the room they may take again is not free
            back, words = taking_back(holder(), started)
            if not held and back and m[0] - back < ask:
                held = [("memory", f"only {round(m[0] - back, 1):g} GB of memory free once {words} "
                                   f"(needs {ask:g})")]
            # a retry of a run its --max-hold ended waits like a waiter its gate holds, so the others pass it
            if retry is not None and not again:
                load, cores = load_now()
                if retry_holds(retry, load, cores, m[0]):
                    held.append(("retry", retry_words(retry, load, cores, m[0])))
                    if tell and not told:
                        told = True
                        notify(chat, f"From the heavy-job queue: {what} waits to start, {held[-1][1]}")
            why = "; ".join(words for _kind, words in held)
            if why:
                held_since = held_since or time.time()
                most_free = max(most_free, m[0])
                kinds |= {kind for kind, _words in held}
                mins = (time.time() - held_since) / 60
                if mins >= OWN_LIMIT_NOTE_MIN and not noted:
                    say(held_note(why, kinds, mins, most_free, ask, declared, cause_if_memory(kinds),
                                  peak() if need is None and "memory" in kinds else None))
                    noted = True
            else:
                held_since, most_free, noted, kinds = None, 0.0, False, set()
            # A waiter held by its own gate does not hold up the others. The gate's limits come from
            # each caller's own environment (one big job asks for HEAVY_MIN_FREE_GB=16), so a job at
            # the head of the queue that waits for room only it needs would stop every job behind
            # it. The turn goes to the first waiter that could start now.
            _mark(ticket, why, {"at": held_since, "most_free_gb": most_free, "ask_gb": ask}
                  if held_since else None, sorted({kind for kind, _words in held}))
            order = turn_order([w for w in waiters(started) if not w.get("short")])
            h = holder()
            # ⭐ A TURN HAS AN END so that one long job cannot keep everybody waiting for ever, and that reason
            # stands. A retry of a run its --max-hold ended is the one holder nobody starts beside past its turn
            # (protected), because a second job beside it starves it again. It still cannot hold the slot for
            # ever: the protection is written only for a retry that runs under a --max-hold of its own, it ends
            # at that --max-hold plus the time a stop may take, and the job is ended there too.
            passable = past_turn(h) and not protected(h)
            if not why and (not SLOT.exists() or passable) and order and order[0]["ticket"] == ticket.name:
                if SLOT.exists():       # its holder is past its turn: it keeps running, and moves aside
                    PAST.mkdir(parents=True, exist_ok=True)
                    try:
                        os.replace(SLOT / "who.json", PAST / f"{int(h['pid'])}.json")
                    except OSError:
                        pass
                    shutil.rmtree(SLOT, ignore_errors=True)
                    say(f"{h['chat']}: {h['what']} has held the slot for {_ago(held_min(h))}, past its "
                        f"turn of {TURN_MIN:g} min; it keeps running, and this job starts beside it")
                try:
                    SLOT.mkdir(parents=True)
                except FileExistsError:
                    continue
                # the bound named above: the run's own --max-hold, one check to notice it, and the stop's two
                # graces (SIGTERM, then SIGKILL); without a --max-hold there is no bound, so no protection.
                # Not rounded: rounding up would end the protection after its bound, which protected() promises never
                protect = (time.time() + max_hold * 60 + CHECK + 2 * STOP_GRACE
                           if retry is not None and max_hold else None)
                (SLOT / "who.json").write_text(json.dumps(
                    {"chat": chat, "what": what, "pid": holder_pid, "since": time.strftime("%H:%M"),
                     "at": time.time(), "session": _session(), "need_gb": need, "protect_until": protect}))
                LAST.mkdir(parents=True, exist_ok=True)
                (LAST / chat).touch()
                took = True
                hook("admitted", chat, what, holder_pid)
                return True
            if not why:
                h = holder()
                names = [w["ticket"] for w in order]
                ahead = names.index(ticket.name) if ticket.name in names else 0
                why = (f"the slot is held by {h['chat']}: {h['what']}{kept_words(h)}" if h else
                       f"{ahead} job(s) go first" if ahead else "the slot is being taken")
            if max_wait is not None and time.time() - began >= max_wait:
                raise GaveUp(bool(held), sorted({kind for kind, _words in held}), time.time() - began, why)
            key = wait_key(held, why)
            if key != said:
                # a new waiting line about memory names what holds it (read only then: top takes a second)
                held_kinds = {kind for kind, _words in held}
                line = f"waiting, {why}{cause_if_memory(held_kinds)}"
                if need is None and "memory" in held_kinds and not hinted:
                    line += ". " + need_words(peak())
                    hinted = True
                # a first line about the disk names the job's own files that would free the most, once a wait
                if not pointed and held_kinds & set(DISK_KINDS):
                    line += files_if_disk(held_kinds)
                    pointed = True
                say(line)
                said = key
            time.sleep(POLL if max_wait is None else max(0.0, min(POLL, began + max_wait - time.time())))
    finally:
        ticket.unlink(missing_ok=True)
        if not took:
            hook("withdrawn", chat, what, holder_pid)


def release(pid: int) -> bool:
    """Give back the slot `pid` holds. True when it held it. A job past its turn holds nothing to give
    back, and its record goes; the HEAVY_HOOK command is told `released` in both cases, once."""
    past = PAST / f"{pid}.json"
    try:
        was = json.loads(past.read_text())
    except (OSError, ValueError):
        was = None
    past.unlink(missing_ok=True)
    h = holder()
    if h is not None and int(h["pid"]) == pid:
        shutil.rmtree(SLOT, ignore_errors=True)
        hook("released", h.get("chat", ""), h.get("what", ""), pid)
        return True
    if was is not None:
        hook("released", was.get("chat", ""), was.get("what", ""), pid)
    return False


def job_tree(pgid: int, table: dict | None = None) -> tuple[list[int], dict[int, int]]:
    """A job's processes: the members of its process group `pgid`, and every descendant of them in a
    group of its own, as pid -> that group. A child that makes a group or a session of its own (a build
    tool's worker process, a server started with setsid) leaves the job's group but is still the job's,
    found by its parent pid. Both are empty when the process table cannot be read. `table` is one
    already read (killguard.process_table), so a caller that reads more than this reads it once."""
    if pgid <= 1:
        return [], {}
    if table is None:
        table = killguard.process_table() or {}
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _group, _cmd) in table.items():
        kids.setdefault(ppid, []).append(pid)
    members = sorted(pid for pid, (_ppid, group, _cmd) in table.items() if group == pgid)
    outside: dict[int, int] = {}
    todo = list(members)
    while todo:
        for child in kids.get(todo.pop(), ()):
            group = table[child][1]
            if group != pgid and child not in outside and child > 1:
                outside[child] = group
                todo.append(child)
    return members, outside


def still_running(strays: dict[int, int], table: dict | None = None) -> list[int]:
    """The pids of `strays` (pid -> the group each was seen in) that still run in that group. A pid that
    ended and came back as another process is in another group, and is not one of them."""
    if table is None:
        table = killguard.process_table() or {}
    return sorted(pid for pid, group in strays.items() if pid in table and table[pid][1] == group)


def group_gb(pgid: int, seen: dict[int, int] | None = None) -> float:
    """The footprint half of group_memory: the job's memory in GB as top's MEM counts it."""
    return group_memory(pgid, seen)[0]


def group_memory(pgid: int, seen: dict[int, int] | None = None) -> tuple[float, float]:
    """(footprint, resident) of a job in GB, both over the same processes. The footprint is the memory of a job in GB: every process in its process group and every descendant of them in a
    group of its own (job_tree), as top's MEM (compressed included), read for each with proc_pid_rusage
    (footprint.py), far cheaper than asking `top`. With `seen` (pid -> group, kept by the caller from one
    sample to the next), each process found outside the group is added to it, and every one seen before
    that still runs in its group counts too: a worker whose parent in the job's group has ended is the
    init process's child, and a walk from the group no longer finds it."""
    table = killguard.process_table() or {}
    members, outside = job_tree(pgid, table)
    if seen is None:
        pids = members + list(outside)
    else:
        seen.update(outside)
        pids = sorted(set(members) | set(still_running(seen, table)))
    return round(total_gb(pids), 1), round(total_resident_gb(pids), 2)


def swapped_words(what: str, resident: float, peak_resident: float, footprint: float, swap_now: float,
                  swap_at_peak: float, share: float = SWAPPED_SHARE, least: float = SWAPPED_MIN_GB) -> str | None:
    """Pure. The line that says job `what` was swapped out, or None: its resident size is under `share` of
    its resident peak AND of its footprint now, that peak was at least `least` GB, and the machine's swap
    grew since the peak. The footprint tells a swapped job from one that let its memory go: a swapped job
    keeps its footprint (its pages are in swap or compressed), and a job whose big process ended or that
    freed its arrays loses footprint and resident size together, so it is never called swapped out."""
    if (peak_resident < least or resident >= share * peak_resident or resident >= share * footprint
            or swap_now <= swap_at_peak):
        return None
    return (f"{what} was swapped out: {resident:g} GB of its {peak_resident:g} GB resident peak is in memory, "
            f"and swap grew {swap_now - swap_at_peak:.1f} GB since that peak. It holds the slot while it waits "
            f"on swap, so it may take far longer than its usual time")


def program(pid: int, table: dict) -> str:
    """The name of the program a process runs (its command's first word, without the path), or ''."""
    cmd = table.get(pid, (0, 0, ""))[2].split()
    return Path(cmd[0]).name if cmd else ""


def kept(pids: list[int], table: dict, keep: str = "") -> list[int]:
    """Which of a job's leftover processes HEAVY_KEEP_STRAYS keeps: all of them for 1, the ones whose
    program is named for a comma-separated list of names (adb,watchman), none when it is unset."""
    if keep == "1":
        return list(pids)
    names = {n.strip() for n in keep.split(",") if n.strip()}
    return [pid for pid in pids if program(pid, table) in names]


def named(pids: list[int], table: dict | None = None) -> str:
    """Each pid with the start of its command line, the program's path cut to its name, for one line."""
    if table is None:
        table = killguard.process_table() or {}
    said = []
    for pid in pids:
        cmd = table.get(pid, (0, 0, ""))[2].split()
        words = " ".join([Path(cmd[0]).name, *cmd[1:]]) if cmd else "?"
        said.append(f"{pid} {words[:60]}")
    return ", ".join(said)


def _send(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def signal_strays(strays: dict[int, int], sig: int) -> list[int]:
    """Send `sig` to each of a job's processes outside its group (pid -> the group it was seen in) that
    still runs in that group, and return those pids. A pid that ended and came back as another process
    is in another group, and is left alone. Signal 0 only asks which still run."""
    live = still_running(strays)
    if live:
        try:
            killguard.kill(live, sig, max_targets=len(live), send=_send)
        except killguard.Refused as e:
            say(f"did not signal {live}: {e}")
            return []
    return live


def _parent(pid: int) -> int | None:
    out = _out("/bin/ps", "-o", "ppid=", "-p", str(pid)).strip()
    return int(out) if out.isdigit() else None


def inside_holder() -> dict | None:
    """The slot's holder when this caller runs inside it, else None: the job exported HEAVY_HELD as
    the holder's pid, or the holder is this process or one of its ancestors (a step of a CI job that
    holds the slot for its worker)."""
    clear_stale()
    h = holder()
    if h is None:
        return None
    held = int(h["pid"])
    if os.environ.get("HEAVY_HELD", "") == str(held):
        return h
    pid: int | None = os.getpid()
    for _ in range(64):
        if pid is None or pid <= 1:
            break
        if pid == held:
            return h
        pid = _parent(pid)
    return None


def peak_of_children() -> float:
    """The biggest child's maximum resident size so far, in GB (macOS counts bytes, Linux KB)."""
    import resource   # noqa: PLC0415
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return round(rss / (1e9 if sys.platform == "darwin" else 1e6), 2)


def remember(chat: str, what: str, rc: int, peak: float, minutes: float, ended: str | None,
             need: float | None = None, seen: dict | None = None) -> Path:
    """Keep what a finished job took, in DONE/<pid>.json, with the need it declared (None for none) and `seen`,
    the machine it ran on (machine_seen: most_load_per_core, least_room_gb, cores)."""
    carry_over()
    DONE.mkdir(parents=True, exist_ok=True)
    for old in sorted(DONE.glob("*.json"), key=lambda x: x.stat().st_mtime)[:-DONE_KEEP]:
        old.unlink(missing_ok=True)
    took = {"chat": chat, "what": what, "rc": rc, "peak_gb": peak, "minutes": round(minutes, 1),
            "ended": ended, "at": time.strftime("%Y-%m-%d %H:%M"), "end": round(time.time(), 2),
            "session": _session(), "need_gb": need, **(seen or {})}
    took["how"] = failed_how(took)
    (DONE / f"{os.getpid()}.json").write_text(json.dumps(took))
    return DONE / f"{os.getpid()}.json"


def failed_how(rec: dict) -> str | None:
    """Pure. How a finished job failed, in words that are the same each time it fails the same way:
    over the memory cap (whatever it reached past it), at its --max-hold, or its exit code. None
    when it succeeded."""
    ended = rec.get("ended") or ""
    cap = re.search(r"over the ([0-9.]+) GB cap", ended)
    if cap:
        return f"over the {cap.group(1)} GB memory cap"
    if "--max-hold" in ended:
        return "ended at its --max-hold"
    rc = int(rec.get("rc", 0))
    return None if rc == 0 else f"exit {rc}"


def done_jobs(folder: Path | None = None) -> list[dict]:
    """The finished jobs DONE (or `folder`) keeps, each with `end` (seconds since the epoch; a
    record written before `end` was kept has its file's time)."""
    if folder is None:
        carry_over()
    folder = DONE if folder is None else Path(folder)
    out = []
    for f in folder.glob("*.json") if folder.is_dir() else []:
        try:
            j = json.loads(f.read_text())
            j.setdefault("end", f.stat().st_mtime)
            str(j["chat"]), str(j["what"]), float(j["end"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        out.append(j)
    return out


def streaks(records: list[dict], at_least: int = REPEAT_FAILS) -> list[dict]:
    """Pure. The jobs (one chat, one `what`) whose latest runs all failed the same way, at least
    `at_least` times in a row, newest first: {chat, what, how, count, first, last, session}, with
    `first` and `last` the end times of the first and last of those runs, and `session` the Claude
    Code session that started the last one (None when none did). A success, or a failure of another
    kind, ends a run of failures."""
    by: dict[tuple[str, str], list[dict]] = {}
    for r in sorted(records, key=lambda r: float(r["end"])):
        by.setdefault((str(r["chat"]), str(r["what"])), []).append(r)
    out = []
    for (chat, what), rs in by.items():
        how = failed_how(rs[-1])
        if how is None:
            continue
        n = 0
        for r in reversed(rs):
            if failed_how(r) != how:
                break
            n += 1
        if n >= at_least:
            out.append({"chat": chat, "what": what, "how": how, "count": n,
                        "first": float(rs[-n]["end"]), "last": float(rs[-1]["end"]),
                        "session": rs[-1].get("session")})
    return sorted(out, key=lambda s: -s["last"])


def failing(within_hours: float | None = None, at_least: int | None = None,
            folder: Path | None = None) -> list[dict]:
    """The jobs failing the same way again and again (streaks) whose last failure is within
    `within_hours` (HEAVY_REPEAT_HOURS, 24). `folder` is a done folder other than DONE, for a
    reader whose HEAVY_DIR is not set."""
    hours = REPEAT_HOURS if within_hours is None else within_hours
    since = time.time() - hours * 3600
    return [s for s in streaks(done_jobs(folder), REPEAT_FAILS if at_least is None else at_least)
            if s["last"] >= since]


def worth_saying(count: int, at_least: int = REPEAT_FAILS) -> bool:
    """Pure. A run of failures is said at its `at_least`-th failure and again each time it doubles,
    so a loop that retries all night is said a few times, not every run."""
    if at_least < 1 or count < at_least:
        return False
    n = at_least
    while n < count:
        n *= 2
    return n == count


def repeat_line(s: dict) -> str:
    """Pure. What a job failing the same way again and again says."""
    hint = (" Run it with HEAVY_MAX_GB set to what it needs, or make it use less." if "memory cap" in s["how"]
            else " Its next start waits until the machine is about as free as during its runs that finished "
                 "(--again starts it at once), or give it a longer --max-hold." if s["how"] == STARVED
            else " Running it again unchanged will fail the same way.")
    return (f"{s['what']} has failed the same way {s['count']} times in a row ({s['how']}), for "
            f"{_ago((s['last'] - s['first']) / 60)}.{hint}")


def machine_seen(seen: dict, used_gb: float) -> dict:
    """Fold one reading into `seen`, the record of the machine a run ran on (A RETRY WAITS UNTIL IT CAN FINISH),
    and return it: the highest 1-minute load per core so far, the least room so far (the memory free plus
    `used_gb`, the job's own footprint now, which is the memory the machine had for this job) and the cores. A
    load the system did not give leaves the highest as it was."""
    load, cores = load_now()
    if math.isfinite(load):
        per = round(load / cores, 2)
        seen["most_load_per_core"] = max(per, seen.get("most_load_per_core") or per)
    room = round(free_gb() + used_gb, 1)
    seen["least_room_gb"] = min(room, seen.get("least_room_gb", room))
    seen["cores"] = cores
    return seen


def retry_wait(chat: str, what: str, need: float | None = None, records: list[dict] | None = None) -> dict | None:
    """What the next start of `what` for `chat` waits for when the last run of that job was ended at its
    --max-hold (STARVED), else None: {"load_per_core", "free_gb", "runs", "minutes"}. Pure but for done_jobs()
    when `records` is not given, and gate_gb for the default.

    The figures come from the job's newest RETRY_RUNS runs that finished and kept the machine they ran on: the
    highest load per core any of them saw, RETRY_MARGIN over it and never under RETRY_LOAD, and the least room
    any of them had, RETRY_MARGIN under it and never over their largest peak plus MIN_FREE_GB. The worst of
    those runs is taken, not their middle: each of them finished, so the busiest is still a machine the job
    finished on, and the job starts sooner for it. `runs` is how many runs set the figures, and 0 means none
    did, so they are the default: RETRY_LOAD, and the free memory the job's gate asks. `minutes` is how long
    the ended run ran. A success clears the wait, and so does any failure that is not STARVED (an exit code,
    or the memory cap, which an idle machine would not change)."""
    runs = sorted((r for r in (done_jobs() if records is None else records)
                   if (str(r.get("chat")), str(r.get("what"))) == (chat, what)), key=lambda r: float(r["end"]))
    if not runs or failed_how(runs[-1]) != STARVED:
        return None
    ok = []
    for r in runs:
        try:
            seen = (float(r["most_load_per_core"]), float(r["least_room_gb"]), float(r.get("peak_gb") or 0))
        except (KeyError, TypeError, ValueError):
            continue                        # a run from before the machine was kept, or one that never read it
        if failed_how(r) is None and all(math.isfinite(x) for x in seen):
            ok.append(seen)
    ok = ok[-RETRY_RUNS:]
    minutes = runs[-1].get("minutes")
    if not ok:
        return {"load_per_core": RETRY_LOAD, "free_gb": gate_gb(what, need), "runs": 0, "minutes": minutes}
    load = max(RETRY_LOAD, max(x[0] for x in ok) * (1 + RETRY_MARGIN))
    free = min(min(x[1] for x in ok) * (1 - RETRY_MARGIN), max(x[2] for x in ok) + MIN_FREE_GB)
    return {"load_per_core": round(load, 2), "free_gb": round(free, 1), "runs": len(ok), "minutes": minutes}


def retry_holds(wait: dict, load: float, cores: int, free: float) -> bool:
    """Pure. Whether a retry waiting for `wait` (retry_wait) is held on a machine with this 1-minute `load` over
    `cores` and `free` GB of memory free. At the figures exactly it starts. A load the system did not give
    holds nothing, since nothing is known against it, and the memory still counts."""
    busy = math.isfinite(load) and load / max(cores, 1) > wait["load_per_core"]
    return busy or free < wait["free_gb"]


def retry_words(wait: dict, load: float, cores: int, free: float) -> str:
    """Pure. What a retry held until it can finish says: the load and the memory free now against what it
    waits for, where those figures came from, and how to start it anyway."""
    basis = (f"during its {wait['runs']} newest runs that finished" if wait["runs"]
             else "by default, since no run of it has finished on record")
    ran = f" after {round(float(wait['minutes']), 1):g} min" if wait.get("minutes") is not None else ""
    now = (f"{load:g} ({round(load / max(cores, 1), 2):g} a core over {cores} cores)" if math.isfinite(load)
           else "not given by the system")
    want = float(wait["load_per_core"])
    return (f"its last run was ended at its --max-hold{ran}, so it starts once the machine is about as free as "
            f"{basis}: the 1-minute load is {now} and it waits for {round(want * cores, 1):g} ({want:g} a core) "
            f"or less, and {free:g} GB of memory is free where it waits for {float(wait['free_gb']):g} GB. "
            "--again starts it now")


def result_line(what: str, rc: int, peak: float, minutes: float, ended: str | None, last: str) -> str:
    """Pure. The one line --notify sends: what, how it ended, what it took, its last line."""
    how = f"was ended ({ended})" if ended else f"finished with exit {rc}"
    tail = f"; its last line: {last.strip()[:200]}" if last.strip() else ""
    return (f"From the heavy-job queue: {what} {how}, peak memory {peak:g} GB, {minutes:.1f} min{tail}. "
            "Nothing needed back.")


def notify(chat: str, text: str) -> bool:
    """Run HEAVY_NOTIFY with `chat` and `text` appended (for example a command that hands the line
    to the chat when its turn ends). Without HEAVY_NOTIFY there is nobody to tell, which is said."""
    cmd = os.environ.get("HEAVY_NOTIFY", "").split()
    if not cmd:
        say(f"no HEAVY_NOTIFY command is set, so {chat} was not told")
        return False
    try:
        r = subprocess.run([*cmd, chat, text], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        say(f"could not tell {chat}: {e}")
        return False
    if r.returncode != 0:
        say(f"could not tell {chat}: {(r.stderr or r.stdout).strip()[-200:]}")
    return r.returncode == 0


def self_queued() -> list[str]:
    """The program names in HEAVY_SELF_QUEUED, space or comma separated."""
    return [n for n in re.split(r"[\s,]+", os.environ.get("HEAVY_SELF_QUEUED", "")) if n]


def queues_itself(cmd: list[str], names: list[str] | None = None) -> str | None:
    """The first of `names` (HEAVY_SELF_QUEUED) that `cmd` runs, or None. A name counts as a word of the
    command (its last path part), inside one word that holds an inline script, and in the text of each word
    that names a file (the first SELF_QUEUED_READ bytes, one level down, and not a binary), leaving out its
    comment lines (the first non-space character is #). A name only counts whole: queue.sh is not in
    my-queue.sh or queue.sh.bak."""
    names = self_queued() if names is None else names
    if not names:
        return None
    pat = re.compile(r"(?<![\w.-])(" + "|".join(re.escape(n) for n in names) + r")(?![\w.-])")
    for word in cmd:
        if os.path.basename(word) in names:
            return os.path.basename(word)
        found = pat.search(word)
        if found:
            return found.group(1)
        try:
            if not os.path.isfile(word):
                continue
            with open(word, "rb") as f:
                head = f.read(SELF_QUEUED_READ)
        except OSError:
            continue
        if b"\0" in head[:1024]:
            continue                        # a program, not a script
        # a comment that names a runner runs nothing: a line whose first non-space character is # is left out
        code = "\n".join(ln for ln in head.decode("utf-8", "replace").splitlines() if not ln.lstrip().startswith("#"))
        found = pat.search(code)
        if found:
            return found.group(1)
    return None


def job_env(chat: str, what: str, held: int | None = None) -> dict[str, str]:
    """The job's environment: the caller's own, by design, plus HEAVY_HELD (the pid that holds the slot, this
    process unless `held` names a hold the job runs inside, so a call the job makes to the queue knows it already
    holds the slot) and HEAVY_CHAT and HEAVY_WHAT (the names it was queued under, so the job can tell its caller's
    files from another caller's)."""
    return {**os.environ, "HEAVY_HELD": str(os.getpid() if held is None else held), "HEAVY_CHAT": chat,
            "HEAVY_WHAT": what}


def run(chat: str, what: str, cmd: list[str], max_hold: float | None = None,
        notify_chat: bool = False, need_gb: str | None = None, again: bool = False) -> int:
    """Run `cmd` as a heavy job: wait for the turn and for room, run it under the memory cap, and say what it
    took. `need_gb` is --need-gb's value; without it HEAVY_NEED_GB is read (declared_need). `again` (--again)
    starts a retry of a run its --max-hold ended without waiting for the machine to be as free as during its
    runs that finished (wait_turn)."""
    # A heavy job inside a heavy job runs at once. A job that calls the queue again (a script that
    # wraps its own steps) would wait for the slot its own parent holds, and nothing could give it
    # back. Inside another heavy job (HEAVY_HELD names the holder) it runs in the outer job's process
    # group (no new session), so the outer job's memory cap still counts it and its stop still reaches it.
    inside = inside_holder()
    if inside is not None and os.environ.get("HEAVY_HELD", "") == str(inside["pid"]):
        say(f"running {what} inside {inside['chat']}: {inside['what']}, which holds the slot")
        try:
            # the caller's own command, in the caller's environment, as run() does below
            return subprocess.run(cmd, env=dict(os.environ)).returncode
        except OSError as e:
            say(f"could not run {cmd[0]}: {e}")
            return 127
    # ⭐ INSIDE A HOLD THE JOB KEEPS ITS OWN CAP. A hold (`hold --pid`) takes the slot for a process that runs
    # its own work, and nothing samples that work, so no outer cap counts a job started under it. Such a job
    # (found because the holder is this process's ancestor) takes no slot and waits for no turn, and runs here
    # like any other job: in its own session, under the memory cap and its --max-hold, with what it leaves
    # ended. Its samples are written for the holder's pid, the slot's, so a waiter reads what the slot's work
    # takes. Before, it ran its command directly with no cap at all.
    if inside is None:
        blocked = queues_itself(cmd)
        if blocked:
            say(f"REFUSED {what}: it runs {blocked}, which waits in a queue of its own, so it would hold the slot "
                f"while it waits there. This queues itself, so run it with claude-ops detach instead "
                f"(HEAVY_SELF_QUEUED)")
            return 2
    need, declared = declared_need(need_gb)
    if inside is None:
        wait_turn(chat, what, os.getpid(), need, declared, max_hold=max_hold, again=again, tell=notify_chat)
        slot_pid, held = os.getpid(), None
        mine = holder() or {}
        retry_note = (", a retry of a run its --max-hold ended, so nothing starts beside it until it ends"
                      if mine.get("protect_until") and str(mine.get("pid")) == str(slot_pid) else "")
        say(f"running {what} for {chat} (memory cap {MAX_GB:g} GB"
            + (f", declared need {need:g} GB" if need is not None else "") + f"){retry_note}")
    else:
        slot_pid = held = int(inside["pid"])
        say(f"running {what} for {chat} inside {inside['chat']}: {inside['what']}, which holds the slot, "
            f"under its own memory cap of {MAX_GB:g} GB")
    # the machine the run starts on, before its own processes count: one reading, so a run shorter than one check
    # still keeps one (A RETRY WAITS UNTIL IT CAN FINISH)
    seen = machine_seen({}, 0.0)
    # the job is the caller's own command: it runs in the caller's environment, by design, plus
    # HEAVY_HELD, so a call it makes to the queue knows it already holds the slot
    last = [""]
    if notify_chat:
        # one stream through this process, so the job's last line can be told
        job = subprocess.Popen(cmd, env=job_env(chat, what, held),
                               start_new_session=True, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, bufsize=1)
        import threading   # noqa: PLC0415

        def relay():
            for line in job.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                if line.strip():
                    last[0] = line
        threading.Thread(target=relay, daemon=True).start()
    else:
        job = subprocess.Popen(cmd, env=job_env(chat, what, held),
                               start_new_session=True)

    # the job's processes in groups of their own, kept from each sample and each stop: once their parent
    # in the job's group has ended they are the init process's children, and no walk from the group finds them
    strays: dict[int, int] = {}

    def stop(sig=signal.SIGTERM):
        strays.update(job_tree(job.pid)[1])
        try:
            os.killpg(job.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        signal_strays(strays, sig)

    def end_job():
        """the cap's and --max-hold's end: SIGTERM, and SIGKILL after STOP_GRACE seconds for the job's
        group and for its processes outside it alike"""
        stop()
        try:
            job.wait(timeout=STOP_GRACE)
        except subprocess.TimeoutExpired:
            stop(signal.SIGKILL)
            # ⛔ BOUNDED, BECAUSE SIGKILL IS NOT ALWAYS ENOUGH. A process in uninterruptible sleep, in a
            # filesystem call on a slow or stuck disk, stays until that call returns, and an unbounded
            # wait here holds the slot for as long as that takes with nothing said. The bound is the same
            # grace again, and a lapse is reported rather than hidden: the slot is worth more than the
            # certainty, and a named survivor can be dealt with, where a silent hang cannot.
            try:
                job.wait(timeout=STOP_GRACE)
            except subprocess.TimeoutExpired:
                say(f"{what} did not end within {STOP_GRACE:g} s of SIGKILL, which means a process of its "
                    f"own is in a system call that cannot be interrupted; the slot is released anyway")
        end = time.time() + STOP_GRACE
        while time.time() < end and signal_strays(strays, 0):
            time.sleep(0.2)
        left = signal_strays(strays, signal.SIGKILL)
        if left:
            say(f"ended {len(left)} of {what}'s processes outside its group that outlived SIGTERM: {left}")

    def settled_tree(bound: float):
        """The job's leftover processes, read until the set stops growing or `bound` seconds pass.

        ⛔ ONE READING OF THE PROCESS TABLE CANNOT BE TRUSTED FOR A COUNT. A job that starts a
        background process and then exits can leave the system still creating that process when its
        own exit is noticed, so a single reading taken at that moment is short, and the count below
        then names fewer processes than the job really left. The shortfall is silent and looks like a
        job that left nothing, which is the wrong direction for a reader to be misled in: a process
        that is never named is never ended, and it keeps its memory after the slot is free.

        ⭐ So the set is read again until two readings agree, which is what "waiting for the
        processes it names" means in practice. The wait is bounded and the caller states the bound in
        its own line, because an unbounded wait would hold a slot on a system that is merely busy.
        """
        deadline, table, seen = time.time() + bound, {}, None
        while True:
            table = killguard.process_table() or {}
            members, outside = job_tree(job.pid, table)
            now = set(members) | set(outside)
            if seen is not None and now <= seen:
                return table, members, outside, False
            seen = now if seen is None else seen | now
            if time.time() >= deadline:
                return table, members, outside, True
            time.sleep(STRAY_SETTLE_STEP)

    def end_leftovers():
        """after the job's own process exits: what it left running (its group's other members, and its
        processes outside the group) still holds memory once the slot is free, so it is named and ended
        like a job over the cap, SIGTERM and then SIGKILL, except what HEAVY_KEEP_STRAYS keeps"""
        table, members, outside, hit_bound = settled_tree(STRAY_SETTLE)
        strays.update(outside)
        group_of = {**{pid: job.pid for pid in members}, **strays}
        left = sorted(set(members) | set(still_running(strays, table)))
        keep = kept(left, table, KEEP_STRAYS)
        if keep:
            say(f"{what} left {len(keep)} process(es) running, kept as HEAVY_KEEP_STRAYS={KEEP_STRAYS} asks: "
                f"{named(keep, table)}")
        ending = {pid: group_of[pid] for pid in left if pid not in keep}
        if not ending:
            return
        # ⭐ THE LINE SAYS HOW THE SET WAS SETTLED, so a reader can tell a complete count from one cut
        # short by a busy system. Without it, a count taken at the bound is indistinguishable from a
        # count two readings agreed on, and only the first can be short.
        how = (f"the list stopped growing within {STRAY_SETTLE:g} s"
               if not hit_bound else
               f"⚠️ still growing after {STRAY_SETTLE:g} s (HEAVY_STRAY_SETTLE), so there may be more")
        say(f"{what} left {len(ending)} process(es) running when it ended, so they are ended too "
            f"(HEAVY_KEEP_STRAYS=1, or a list of program names, keeps them; {how}): "
            f"{named(sorted(ending), table)}")
        signal_strays(ending, signal.SIGTERM)
        end = time.time() + STOP_GRACE
        while time.time() < end and signal_strays(ending, 0):
            time.sleep(0.2)
        if signal_strays(ending, signal.SIGKILL):
            say(f"and SIGKILL for what outlived SIGTERM by {STOP_GRACE:g} s")

    def forward(signum, _frame):
        """A signal to this process ends the job the same way the cap does, through end_job().

        ⛔ IT USED TO SEND SIGTERM AND EXIT AT ONCE, so the slot was released while the job's tree was
        still alive. Measured on a real job: SIGTERM to this process left all five of its descendants
        running four seconds later, one of them hung in a filesystem call, and the slot had to be
        freed by ending that leaf by hand. A process in uninterruptible sleep does not answer SIGTERM
        at all, so a stop with no escalation and no wait cannot end a tree, and the caller is told the
        job stopped either way.

        ⭐ The escalation is not written again here. end_job() already is it, and it covers the group,
        the processes outside the group, and SIGKILL after the grace. One procedure for the cap, for
        --max-hold and for a forwarded signal, which is the point: three stop paths that each decide
        for themselves are three different answers to the same question.
        """
        end_job()
        release(os.getpid())
        raise SystemExit(128 + signum)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, forward)
    over, ended, began, peak = None, False, time.time(), 0.0
    # the resident peak, the swap when it was reached, and whether the job is said to be swapped out now
    peak_res, swap_at_peak, swapped = 0.0, 0.0, False
    try:
        while True:
            try:
                rc = job.wait(timeout=CHECK)
                end_leftovers()
                break
            except subprocess.TimeoutExpired:
                pass
            if max_hold is not None and time.time() - began > max_hold * 60:
                ended = True
                end_job()
                rc = 124
                break
            used, resident = group_memory(job.pid, strays)
            peak = max(peak, used)
            if resident > peak_res:
                peak_res, swap_at_peak = resident, swap_gb()
            if swapped and (resident >= peak_res / 2 or resident >= SWAPPED_SHARE * used):
                swapped = False                     # back in memory, or the memory itself went: said again later
            elif not swapped and resident < SWAPPED_SHARE * min(peak_res, used):
                line = swapped_words(what, resident, peak_res, used, swap_gb(), swap_at_peak)
                if line:
                    swapped = True
                    say(line)
                    hook("swapped", chat, what, slot_pid)
            taking(slot_pid, used, peak, resident, peak_res, swapped)
            machine_seen(seen, used)
            if used > MAX_GB:
                over = used
                end_job()
                rc = 137
                break
    finally:
        release(os.getpid())
        (TAKING / f"{slot_pid}.json").unlink(missing_ok=True)
    time.sleep(0.2 if notify_chat else 0)      # the relay prints the job's last lines first
    peak = round(max(peak, peak_of_children()), 2)
    minutes = (time.time() - began) / 60
    why = None
    if ended:
        why = f"its --max-hold of {max_hold:g} min"
        said = f"ENDED {what}: it ran for its --max-hold of {max_hold:g} min (peak memory {peak:g} GB)"
        if inside is None:
            said += (". Its next start waits until the machine is about as free as during its runs that "
                     "finished (--again starts it at once)")
        say(said)
    if over is not None:
        why = f"{over} GB, over the {MAX_GB:g} GB cap"
        say(f"ENDED {what}: it used {over} GB, over the {MAX_GB:g} GB cap. Rework it to use less "
            "(stream, one part at a time), or run it with HEAVY_MAX_GB set to what it needs.")
    if why is None:
        say(f"{what} is done: exit {rc}, peak memory {peak:g} GB, {minutes:.1f} min")
    remember(chat, what, rc, peak, minutes, why, need, seen)
    judge_need(chat, what, need, peak)
    again = next((s for s in streaks(done_jobs()) if (s["chat"], s["what"]) == (chat, what)), None)
    if again is not None and not worth_saying(again["count"]):
        again = None
    if again is not None:
        say(f"AGAIN: {repeat_line(again)}")
    if notify_chat:
        notify(chat, result_line(what, rc, peak, minutes, why, last[0]))
        if again is not None:
            notify(chat, f"From the heavy-job queue: {repeat_line(again)}")
    return rc


def status_data() -> dict:
    """What `status` prints, as data, so a caller chooses without reading text. `machine` is the reading the
    gate used (free_gb, swap_gb, disk_free_pct, disk_free_gb, pressure as normal, raised or critical),
    `short` the kinds and words that hold a job with no declared need now, `slot` the holder or None (with
    its last sample's `resident_gb`, `peak_resident_gb` and `swapped_out`, each None before its first sample, and
    `protected_until`, the time a retry keeps the slot to past its turn, else None),
    `past_turn` the jobs that gave the slot up and still run, and `waiting` each waiter in the order it goes
    next. A waiter's `gate` is None when nothing but the turn holds it, else its reason `kinds` (memory,
    pressure, swap, disk, and retry for a retry waiting until it can finish), the gate's `words`, how many
    `held_s` seconds it has held, the `most_free_gb` seen in that time and the `ask_gb` that waiter's own gate
    asks for (None on a ticket written before this was recorded). `failing` lists the jobs that fail the same way."""
    m = machine()
    free, swap, disk, level, disk_gb = m
    clear_stale()
    now = time.time()
    h = holder()
    out = {
        "machine": {"free_gb": free, "swap_gb": swap, "disk_free_pct": disk, "disk_free_gb": disk_gb,
                    "pressure": {1.0: "normal", 2.0: "raised", 4.0: "critical"}.get(level, f"level {level:g}")},
        "short": {"kinds": sorted({kind for kind, _words in reasons(m)}), "words": short(m)},
        "slot": None, "past_turn": [], "waiting": [], "failing": [],
    }
    if h:
        out["slot"] = {"chat": h["chat"], "what": h["what"], "pid": h["pid"], "since": h["since"],
                       "held_min": round(held_min(h), 1), "need_gb": h.get("need_gb"), "past_turn": past_turn(h),
                       "protected_until": h.get("protect_until") if protected(h) else None, **sampled(h)}
    for j in past_jobs():
        out["past_turn"].append({"chat": j["chat"], "what": j["what"], "pid": j["pid"], "since": j["since"],
                                 "held_min": round(held_min(j), 1)})
    for i, w in enumerate(turn_order(waiters()), 1):
        gate = None
        if w.get("short"):
            at = (w.get("held") or {}).get("at")
            gate = {"kinds": list(w.get("kinds") or []), "words": w["short"],
                    "held_s": round(now - float(at)) if at else None,
                    "most_free_gb": (w.get("held") or {}).get("most_free_gb"),
                    "ask_gb": (w.get("held") or {}).get("ask_gb")}
        out["waiting"].append({"position": i, "chat": w["chat"], "what": w["what"], "pid": w["pid"],
                               "since": w["since"], "need_gb": w.get("need_gb"), "gate": gate})
    for f in failing():
        out["failing"].append({"chat": f["chat"], "what": f["what"], "how": f["how"], "count": f["count"],
                               "last": f["last"]})
    return out


def status(as_json: bool = False) -> int:
    if as_json:
        print(json.dumps(status_data(), indent=2))
        return 0
    m = machine()
    free, swap, disk, level, disk_gb = m
    rated = {1.0: "normal", 2.0: "raised", 4.0: "critical"}.get(level, f"level {level:g}")
    room = f" ({disk_gb:g} GB)" if disk_gb is not None else ""
    print(f"machine: {free} GB memory free, swap {swap} GB, disk {disk}% free{room}, pressure {rated}")
    clear_stale()
    h = holder()
    if h:
        late = ((kept_words(h) or f", past its turn of {TURN_MIN:g} min: the next waiter starts beside it")
                if past_turn(h) else "")
        need = f", declared need {float(h['need_gb']):g} GB" if h.get("need_gb") is not None else ""
        s = sampled(h)
        out = (f", swapped out: {s['resident_gb']:g} GB of its {s['peak_resident_gb']:g} GB resident peak in memory"
               if s["swapped_out"] else "")
        print(f"slot: {h['chat']}: {h['what']} (pid {h['pid']}, since {h['since']}, held "
              f"{_ago(held_min(h))}{need}{out}{late})")
    else:
        print("slot: free")
    for j in past_jobs():
        print(f"past its turn, still running: {j['chat']}: {j['what']} (pid {j['pid']}, since "
              f"{j['since']}, {_ago(held_min(j))})")
    order = turn_order(waiters())
    if order:
        print("next, in turn:")
        for i, w in enumerate(order, 1):
            held = f"; held by its gate: {w['short']}" if w.get("short") else ""
            gate = w.get("held") or {}
            if w.get("short") and gate.get("at"):
                mins = (time.time() - float(gate["at"])) / 60
                most_free = float(gate.get("most_free_gb", 0))
                held += f", for {_ago(mins)}"
                # a ticket written before the gate recorded its ask says only what it knows
                held += (f", the most memory free in that time {most_free:g} GB" if gate.get("ask_gb") is None
                         else ceiling_words(most_free, float(gate["ask_gb"]), mins,
                                            can_declare=w.get("need_gb") is None))
            asks = f", asks {float(w['need_gb']):g} GB free" if w.get("need_gb") is not None else ""
            print(f"  {i}. {w['chat']}: {w['what']} (pid {w['pid']}, waiting since {w['since']}{asks}{held})")
    for s in failing():
        print(f"failing the same way: {s['chat']}: {s['what']} ({s['how']}, {s['count']} times in a row, "
              f"the last at {time.strftime('%H:%M', time.localtime(s['last']))})")
    why = short(m)
    if why:
        print(f"short: {why}")
    return 0


USAGE = ("usage: claude-ops heavy <chat> <what> [--max-hold <minutes>] [--notify] [--need-gb <GB>] [--again]"
         " -- <command...> |"
         " claude-ops heavy hold <chat> <what> --pid <pid> [--max-wait <seconds> [--runs-without gate|any]] |"
         " claude-ops heavy release --pid <pid> | claude-ops heavy status [--json]")


_hook_said = [False]


def hook(event: str, chat: str, what: str, pid: int) -> bool:
    """Tell the HEAVY_HOOK command that this job was `asked`, `admitted`, `released`, `withdrawn` or `swapped`,
    with the chat, the job and the pid that holds or would hold the slot. Without HEAVY_HOOK nobody is
    told. It is only told: a hook that fails, hangs past HOOK_TIMEOUT or cannot start returns False
    and the job goes on, and the first such failure in a process is said."""
    cmd = os.environ.get("HEAVY_HOOK", "").split()
    if not cmd:
        return False
    why = ""
    try:
        r = subprocess.run([*cmd, event, chat, what, str(pid)], capture_output=True, text=True,
                           timeout=HOOK_TIMEOUT)
        if r.returncode != 0:
            why = f"exit {r.returncode}: {(r.stderr or r.stdout).strip()[-160:]}"
    except subprocess.TimeoutExpired:
        why = f"it took longer than {HOOK_TIMEOUT:g} s"
    except (OSError, subprocess.SubprocessError) as e:
        why = str(e)
    if why:
        hook_log(event, chat, what, pid, why)
    if why and not _hook_said[0]:
        _hook_said[0] = True
        say(f"the HEAVY_HOOK command was not told that {what} was {event} ({why}); the job goes on")
    return not why


def hook_log(event: str, chat: str, what: str, pid: int, why: str) -> None:
    """One line in HEAVY_HOOK_LOG, when it is set, for a hook call that failed: a hook that timed out was
    ended before it could write anything, and the job's own output is often kept nowhere. A log that
    cannot be written is left alone, since the hook only tells."""
    path = os.environ.get("HEAVY_HOOK_LOG")
    if not path:
        return
    line = (f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {event} chat={chat} pid={pid} "
            f"what={json.dumps(what)} why={json.dumps(why)}\n")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def _quit(signum, _frame):
    raise SystemExit(128 + signum)     # so a stopped waiter still takes its ticket with it


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, _quit)
    if argv[:1] == ["status"] and argv[1:] in ([], ["--json"]):
        return status(as_json=bool(argv[1:]))
    if (argv[:1] == ["hold"] and len(argv) in (5, 7, 9) and argv[3] == "--pid"
            and (len(argv) == 5 or argv[5] == "--max-wait") and (len(argv) < 9 or argv[7] == "--runs-without")):
        runs_without = argv[8] if len(argv) == 9 else None
        try:
            pid = int(argv[4])
            wait = float(argv[6]) if len(argv) >= 7 else None
        except ValueError:
            wait = -1.0
        if (wait is not None and wait < 0) or (runs_without is not None and runs_without not in RUNS_WITHOUT):
            print(USAGE, file=sys.stderr)
            return 2
        try:
            return 0 if wait_turn(argv[1], argv[2], pid, *declared_need(), max_wait=wait) else 1
        except GaveUp as g:
            say(gave_up_line(argv[2], g, runs_without))
            if "retry" in g.kinds:
                return EXIT_HELD_RETRY
            return EXIT_GAVE_UP_GATE if g.gate else EXIT_GAVE_UP_HOLDER
    if argv[:1] == ["release"] and len(argv) == 3 and argv[1] == "--pid":
        release(int(argv[2]))
        return 0
    if len(argv) >= 4 and "--" in argv[2:]:
        cut = argv.index("--", 2)
        opts, cmd, minutes, tell, need, again = argv[2:cut], argv[cut + 1:], None, False, None, False
        while opts and cmd:
            if opts[0] == "--notify":
                tell, opts = True, opts[1:]
            elif opts[0] == "--again":
                again, opts = True, opts[1:]
            elif opts[0] == "--need-gb" and len(opts) >= 2:
                need, opts = opts[1], opts[2:]
            elif opts[0] == "--max-hold" and len(opts) >= 2:
                try:
                    minutes = float(opts[1])
                except ValueError:
                    minutes = -1.0
                if minutes <= 0:
                    break
                opts = opts[2:]
            else:
                break
        if not opts and cmd:
            return run(argv[0], argv[1], cmd, max_hold=minutes, notify_chat=tell, need_gb=need, again=again)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
