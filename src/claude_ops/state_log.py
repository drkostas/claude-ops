"""Write a log line about a lasting condition only when the condition changes.

A job that runs every minute and finds the same thing waiting writes the same line every minute, and the lines
that did change are hard to find among the copies. The log already holds what was said last, so nothing else has
to be kept: before a line is written, the newest earlier line about the same thing is read back.

The producer of a line says what it is about. `held` marks a line that states a condition, with the words that
identify its subject (`marks`, all of which must appear in a line) and the words the line ends with while the
condition lasts (`state`). `over` marks the line that says a condition ended. `due` takes a pass's lines and
returns the ones to write. Any other line is returned as it is.

    lines = [held(f"sync {name}: waits, the server is busy", f"sync {name}: ", state="the server is busy")]
    for line in due(lines, ["/path/to/job.log", "/path/to/job.log.1"]):
        print(line)

`paths` are the log and the files its older lines were moved to, newest first. They are read whole, so how far
back a condition is remembered is how much of the log is kept. A line that was cut away, or a log that cannot be
read, means the line is written again.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path

__all__ = ["Held", "Over", "due", "held", "over", "stamp"]


class Held(str):
    """A line stating a condition that lasts. It is a str, so code that collects and tests lines needs no change."""
    marks: tuple[str, ...]
    state: str
    since: datetime | None


class Over(str):
    """A line saying a condition ended, written only while the log still says it holds."""
    marks: tuple[str, ...]
    was: str


def held(line: str, *marks: str, state: str, since: datetime | None = None) -> Held:
    """`line` states a condition of the subject `marks` name, and ends with `state` while it lasts. With `since`,
    only an earlier line stamped at or after it counts, so a condition that ended and came back with the same
    words is written again."""
    out = Held(line)
    out.marks, out.state, out.since = marks, state, since
    return out


def over(line: str, *marks: str, was: str) -> Over:
    """`line` says the condition `was` of the subject `marks` name has ended."""
    out = Over(line)
    out.marks, out.was = marks, was
    return out


def stamp(line: str) -> datetime | None:
    """The time in front of a line written as `2030-01-31T09:00:00+0200 ...`, or None."""
    try:
        return datetime.strptime(line[:24], "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None


def _newest_first(paths: Iterable[str | Path]) -> Iterator[str]:
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except OSError:
            continue
        for raw in reversed(data.split(b"\n")):
            yield raw.decode("utf-8", "replace").rstrip()


def due(lines: Iterable[str], paths: Iterable[str | Path], *,
        time_of: Callable[[str], datetime | None] = stamp) -> list[str]:
    """The lines of `lines` to write now. A `Held` line is left out when the newest earlier line about its subject
    already ends with its state. An `Over` line is left out unless that newest line ends with what it says ended.
    `time_of` reads a line's time, for `since`."""
    paths = list(paths)
    logged: list[str] | None = None
    out: list[str] = []

    def newest(marks: tuple[str, ...], since: datetime | None) -> str | None:
        nonlocal logged
        for line in reversed(out):
            if all(m in line for m in marks):
                return line
        if logged is None:
            logged = list(_newest_first(paths))
        floor = since.replace(microsecond=0) if since is not None else None   # a stamp keeps whole seconds
        # The words are matched first and a time is read only from a line that has them. A condition that lasts is
        # said once and lies further back each day, so reading every newer line's time would cost more each day.
        for line in logged:
            if not all(m in line for m in marks):
                continue
            if floor is None:
                return line
            at = time_of(line)
            if at is not None:
                return line if at >= floor else None
        return None

    for line in lines:
        if isinstance(line, Held):
            last = newest(line.marks, line.since)
            if last is not None and last.endswith(line.state):
                continue
        elif isinstance(line, Over):
            last = newest(line.marks, None)
            if last is None or not last.endswith(line.was):
                continue
        out.append(line)
    return out
