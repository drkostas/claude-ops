"""standstill — notice a Mac that has stopped answering, and keep a picture of what every program waits for.

A busy Mac is slow. A Mac that stands still answers nobody, and when that lasts about a minute and a half the kernel ends
it on purpose ("watchdog timeout: no checkins from watchdogd"). The report written then shows what happened to run at that
moment and not what held everything up. A standstill that passes shows it, when a picture is taken while it lasts.

    from claude_ops import standstill
    standstill.watch(lambda still: print(standstill.picture("~/Library/Logs/standstill")))

`watch` asks three small things again and again, each in a thread of its own: a file made safe on the disk, a program started
and a user's name looked up. It also notices when it got no turn itself. When one of them has had no answer for `after`
seconds (30) it calls you once, while the standstill still lasts. On a Mac with ten processors and a load of 450 the
slowest of 128 answers took half a second, so 30 seconds is no ordinary busy moment. Time asleep does not count.

`picture` runs macOS's own `spindump`, which needs root, and keeps the newest few files. `held_up(path)` reads one: who the
waiting threads wait for, and which lock it is, most waits first. `taken_at(path)` says when it really began: `spindump` is
a program too, and in a complete standstill it can begin only when that is over. ⚠️ One picture took 15 seconds of one
processor, spread over four to seven minutes on a busy Mac, and 13 to 20 MB. ⚠️ It holds the paths of running programs, so
treat it as private. macOS only.
"""
from __future__ import annotations

import collections
import datetime as dt
import itertools
import os
import pathlib
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping, Sequence

from claude_ops.kernel_memory import _run

#: seconds without an answer that make a standstill, and seconds between two asks
AFTER_S = 30.0
EVERY_S = 10.0
SPINDUMP = "/usr/sbin/spindump"
NAME = "standstill-%Y%m%dT%H%M%SZ.txt"
#: the names `picture` gives, and so the only files it removes
OURS = re.compile(r"^standstill-\d{8}T\d{6}Z\.txt$")
_WAIT = re.compile(r"\(blocked by (.+)\)\s*$")
#: a program that waits for its own child to end waits for nothing that is wrong
_ORDINARY = re.compile(r"^wait4 ")
_NOISE = re.compile(r" \[unique pid \d+\]| thread 0x[0-9a-f]+| with priority \d+")


@dataclass
class Still:
    """One standstill. `asks` are the names of what had no answer, `began` the time of the oldest of those asks, and
    `seconds` how long it had lasted, which is final once `over` is True."""

    asks: list[str]
    began: float
    seconds: float
    over: bool = False


def _file() -> None:
    fd, path = tempfile.mkstemp(prefix="standstill-")
    try:
        os.write(fd, b"x")
        os.fsync(fd)
    finally:
        os.close(fd)
        os.unlink(path)


def _program() -> None:
    subprocess.run(["/usr/bin/true"], env={}, check=False)


def _name() -> None:
    subprocess.run(["/usr/bin/dscacheutil", "-q", "user", "-a", "name", "nobody"], env={}, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


#: the watcher's own turn, which needs no thread: it knows how late it woke
TURN = "a turn on the processor"
ASKS: dict[str, Callable[[], None]] = {"a file made safe on the disk": _file, "a program started": _program,
                                       "a user's name looked up": _name}


@dataclass
class _Ask:
    run: Callable[[], None]
    since: float | None = None                         # when the ask that has no answer yet was made
    slowest: float = 0.0                               # the longest answer since the watcher last looked
    slow_since: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def go(self, every: float, stop: threading.Event) -> None:
        while not stop.is_set():
            with self.lock:
                self.since = time.monotonic()
            try:
                self.run()
            except Exception:  # noqa: BLE001
                pass                                   # a refusal is an answer, and a thread that ended would never give one
            with self.lock:
                took = time.monotonic() - self.since
                if took > self.slowest:
                    self.slowest, self.slow_since = took, self.since
                self.since = None
            stop.wait(every)

    def waited(self) -> tuple[float, float]:
        """(the longest wait since this was last asked, when it began), a wait that still lasts included."""
        with self.lock:
            took, since, self.slowest = self.slowest, self.slow_since, 0.0
            if self.since is not None and time.monotonic() - self.since > took:
                took, since = time.monotonic() - self.since, self.since
            return took, since

    def waits(self) -> bool:
        with self.lock:
            return self.since is not None


def watch(on_still: Callable[[Still], None], *, after: float = AFTER_S, every: float = EVERY_S,
          asks: Mapping[str, Callable[[], None]] = ASKS, on_over: Callable[[Still], None] | None = None,
          stop: threading.Event | None = None) -> None:
    """Ask until `stop` is set. `on_still` is called once for each standstill, as soon as one ask has waited `after`
    seconds, and `on_over` when everything answers again. A standstill so complete that this watcher got no turn either
    is told when it ends, with how long it lasted."""
    stop = stop or threading.Event()
    all_asks = {name: _Ask(run) for name, run in asks.items()}
    for ask in all_asks.values():
        threading.Thread(target=ask.go, args=(every, stop), daemon=True).start()
    now: Still | None = None
    look = min(1.0, after / 5)
    asleep = time.monotonic()
    while not stop.wait(look):
        slow = {n: w for n, a in all_asks.items() if (w := a.waited())[0] >= after}
        if (late := time.monotonic() - asleep - look) >= after:
            slow[TURN] = (late, asleep)
        if slow:
            began = min(since for _, since in slow.values())
            if now is None:
                now = Still(sorted(slow), began, max(took for took, _ in slow.values()))
                on_still(now)
            now.asks = sorted({*now.asks, *slow})
            now.seconds = max(now.seconds, *(since + took - now.began for took, since in slow.values()))
        elif now is not None and not any(all_asks[n].waits() for n in now.asks if n != TURN):
            now.over = True
            if on_over:
                on_over(now)
            now = None
        asleep = time.monotonic()


def picture(folder: str | os.PathLike, *, seconds: int = 2, keep: int = 5, timeout: float = 900,
            prefix: Sequence[str] = ("/usr/bin/sudo", "-n"), env: Mapping[str, str] | None = None,
            program: str = SPINDUMP) -> pathlib.Path | None:
    """What every program on this Mac waits for, over `seconds` seconds, as a file in `folder`, or None when it could not
    be made. The newest `keep` pictures of this function stay. `prefix` is how the command gets root."""
    where = pathlib.Path(folder).expanduser()
    where.mkdir(parents=True, exist_ok=True)
    path = where / dt.datetime.now(dt.timezone.utc).strftime(NAME)
    said = _run([*prefix, program, "-notarget", str(int(seconds)), "100", "-noBinary", "-file", str(path)], timeout, env)
    ours = sorted(p for p in where.iterdir() if OURS.match(p.name))
    for old in ours[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)
    return path if said is not None and path.exists() and path.stat().st_size else None


def taken_at(path: str | os.PathLike) -> dt.datetime | None:
    """When the picture really began, as it says itself, or None when it does not say."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in itertools.islice(f, 40):
            if line.startswith("Date/Time:"):
                try:
                    return dt.datetime.strptime(line.split(":", 1)[1].strip(), "%Y-%m-%d %H:%M:%S.%f %z")
                except ValueError:
                    return None
    return None


def held_up(path: str | os.PathLike, most: int = 8) -> list[tuple[str, int]]:
    """[(what is waited for, how many waits)] of a picture, most waits first. A wait names the program that holds
    things up, and the kernel's lock when it is one. A few waits stand in every picture, so compare with one from a quiet
    moment."""
    seen: collections.Counter[str] = collections.Counter()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if (m := _WAIT.search(line)) and not _ORDINARY.match(m.group(1)):
                seen[_NOISE.sub("", m.group(1))] += 1
    return seen.most_common(most)
