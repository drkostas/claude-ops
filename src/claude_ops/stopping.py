"""stopping: a program that is told to stop cleans up after itself, and it always ends.

SIGTERM ends a Python program at once, so no `finally` block runs and what the program started or wrote
halfway stays behind. The usual repair is a handler that raises SystemExit:

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

It has a fault that shows only now and then. Python runs the handler between any two steps of the main
thread, also right after that thread has taken a lock. When the clean-up then needs the same lock, it waits
for ever, because the only thread that could release it is the one that waits. A database connection is the
common case. The signal lands while a statement holds the connection's lock, the `with` block leaves, its
rollback asks for that lock, and the program stands still for days, holding everything it was told to give
back.

    from claude_ops.stopping import exit_on_stop

    exit_on_stop(within=60)        # at the start of main, in the main thread

The first SIGTERM raises SystemExit, so every `finally` and `with` runs as before and the exit code is 143.
From that moment the program has `within` seconds. When they are over, it writes where each thread stands
to standard error and ends with code 1, without asking Python, so no lock can hold it back. A SystemExit that
something swallowed on its way (an `except BaseException`, a `__del__`) ends the same way.

A second SIGTERM changes nothing. It would raise in the middle of the clean-up and leave the rest undone, and
the end is already sure.

What the program started in other processes is its own to end, in its clean-up. Give `within` more time than
the slowest clean-up that is healthy, and less than what waits for the program would allow.
"""
from __future__ import annotations

import faulthandler
import signal
import sys
from collections.abc import Iterable

__all__ = ["end_after", "exit_on_stop"]


def exit_on_stop(within: float = 60, signals: Iterable[int] = (signal.SIGTERM,)) -> None:
    """Make each of `signals` an exit whose clean-up has `within` seconds. Call it in the main thread."""
    if not within > 0:
        raise ValueError(f"within is the seconds a clean-up may take, more than 0, and it is {within!r}")
    asked = False

    def stop(signum: int, _frame: object) -> None:
        nonlocal asked
        if asked:
            return
        asked = True
        end_after(within)
        sys.exit(128 + signum)

    for s in signals:
        signal.signal(s, stop)


def end_after(seconds: float) -> None:
    """End this process after `seconds` whatever its threads do. A program with a stop handler of its own calls it
    there, just before it raises. Calling it again starts the seconds anew."""
    try:
        faulthandler.dump_traceback_later(seconds, exit=True)
    except (ValueError, AttributeError, RuntimeError, OSError):
        # standard error is closed or is no real file, so nobody can be told where it stood: the system ends it
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, seconds)
