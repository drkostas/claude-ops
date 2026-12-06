"""Seconds each stage of one pass took, for a loop that runs the same few stages every time.

A scheduled pass that runs several stages one after the other usually prints a line only for the work
a stage did. A stage that reads for a long time and finds nothing to act on leaves no time anywhere, so
when the pass becomes slow nothing says which stage did it, and a guess about the cause costs more than
a measurement.

`Stages` times each named stage as it runs, in a `with` block, so a stage that raises is still timed
and its exception still goes to the caller. It answers the whole pass's seconds, the slowest stages as
one line, and every stage in the order it first ran. A stage run more than once (once per item, say)
counts under its name with its seconds added. The caller decides where the numbers go: a log line, a
record, a metric.

    stages = Stages()
    with stages.stage("fetch"):
        fetch()
    with stages.stage("report"):
        report()
    print(f"the pass took {stages.total():.1f} s, slowest {stages.slowest(2)}")
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Callable, Dict, Iterator, List, Tuple


class Stages:
    """The named stages of one pass and the seconds each took. `clock` returns seconds and is
    injectable, so a test needs no sleep."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._begun = clock()
        self._seconds: Dict[str, float] = {}

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Time the block under `name`. The seconds are kept when the block raises."""
        started = self._clock()
        try:
            yield
        finally:
            self._seconds[name] = self._seconds.get(name, 0.0) + (self._clock() - started)

    def total(self) -> float:
        """Seconds from the start of the pass to now, gaps between stages included."""
        return self._clock() - self._begun

    def laps(self) -> List[Tuple[str, float]]:
        """Every stage with its seconds, in the order each first ran."""
        return list(self._seconds.items())

    def slowest(self, n: int = 3) -> str:
        """The `n` slowest stages as one line, longest first, such as 'fetch 41.2 s; report 3.0 s'.
        Stages with the same seconds keep the order they first ran in. An empty line when `n` is
        not positive or no stage ran."""
        if n <= 0:
            return ""
        top = sorted(self._seconds.items(), key=lambda lap: -lap[1])[:n]
        return "; ".join(f"{name} {secs:.1f} s" for name, secs in top)

    def summary(self) -> str:
        """Every stage in the order it first ran, such as 'fetch 41.2 s; report 3.0 s'."""
        return "; ".join(f"{name} {secs:.1f} s" for name, secs in self._seconds.items())
