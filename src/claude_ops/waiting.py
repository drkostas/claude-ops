"""waiting: wait for a condition and return the moment it holds, instead of sleeping for a guess.

A test or a script that starts something and then needs it to be ready has two bad options and one
good one. It can sleep for a duration picked to be long enough on a loaded machine, which wastes that
whole duration on an idle one, every run. It can write its own polling loop, which works but is then
written again in the next file, each copy with its own step and its own deadline. Or it can wait on
the condition itself and carry on the moment it holds, which is what this module is for.

    from claude_ops.waiting import until

    if not until(lambda: log.exists()):
        raise AssertionError("the log never appeared")

    # the condition's own value comes back, so a caller can wait FOR something
    line = until(lambda: first_matching_line(log), most=60)

Three things make it cheaper than a loop written by hand, and all three matter when many copies of a
test run beside each other on one machine.

1. The condition is tested before anything sleeps. A condition that already holds costs one call and
   no waiting at all, which is the common case for a check placed after the work that satisfies it.
2. The step starts very short and grows. A condition that holds in a few milliseconds is noticed in a
   few milliseconds, where a fixed step of one or two seconds would not notice it until the step
   ended. A condition that takes half a minute is checked about a hundred times rather than thousands,
   because the step grows to a cap, so a long wait does not spin.
3. The deadline uses the monotonic clock. A deadline computed from the wall clock moves when the
   machine's clock is corrected, so a wait can end early or run long for a reason that has nothing to
   do with what it waits for.

The defaults suit a wait of a few seconds between programs on one machine. Raise `most` for something
genuinely slow, and raise `first` when the condition itself is expensive to test, so that testing it
does not cost more than waiting.
"""

from __future__ import annotations

import argparse
import time
from typing import Callable, TypeVar

T = TypeVar("T")

FIRST_S = 0.005      # the first gap, short enough that a quick condition is noticed at once
STEP_MAX_S = 0.25    # the longest gap, so a slow condition is checked about four times a second
GROWTH = 1.6         # how fast the gap grows, reaching the cap after about eight steps
MOST_S = 30.0


def until(holds: Callable[[], T], *, most: float = MOST_S, first: float = FIRST_S,
          step_max: float = STEP_MAX_S, growth: float = GROWTH,
          sleep: Callable[[float], None] = time.sleep,
          clock: Callable[[], float] = time.monotonic) -> T:
    """`holds()`'s value as soon as it is truthy, or its last value once `most` seconds have passed.

    `holds` is called at once, before any waiting, and then after each gap. The gap starts at `first`
    and is multiplied by `growth` up to `step_max`, so a condition that holds quickly is noticed
    quickly and one that takes a long time is not checked thousands of times.

    The value comes back rather than True, so a caller can wait for a result and use it. A caller that
    only wants to know whether it happened can read the answer as a boolean, since a falsy value is
    exactly what "it did not happen in time" means here.

    A gap is never allowed to run past the deadline, so the last check happens at the deadline rather
    than after it, and the call does not return later than `most` by more than one test of `holds`.

    `sleep` and `clock` are for tests, which pass their own so a wait can be driven without real time.
    """
    value = holds()
    if value:
        return value
    end = clock() + most
    gap = first
    while True:
        left = end - clock()
        if left <= 0:
            return value
        sleep(min(gap, left))
        value = holds()
        if value:
            return value
        gap = min(gap * growth, step_max)


def checks_for(most: float = MOST_S, *, first: float = FIRST_S, step_max: float = STEP_MAX_S,
               growth: float = GROWTH) -> int:
    """How many times `until` would test a condition that never holds, over `most` seconds.

    It is here so that a caller choosing a deadline can see what that deadline costs, and so a test can
    hold the cost down without measuring real time. Nothing in `until` uses it.
    """
    spent, gap, n = 0.0, first, 1
    while spent < most:
        spent += min(gap, most - spent)
        gap = min(gap * growth, step_max)
        n += 1
    return n


#: the seconds in each unit a wait's length may be written in
UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0}


def span(bare: str) -> Callable[[str], float]:
    """The argparse type of a wait's length: `90s`, `40m` or `2h` in seconds, and a number with no unit in the unit
    `bare`. Commands that grew apart keep what a bare number means to each of them, and a unit says it for all."""
    def read(text: str) -> float:
        number, unit = (text[:-1], text[-1]) if text[-1:].lower() in UNITS else (text, bare)
        try:
            value = float(number) * UNITS[unit.lower()]
        except ValueError:
            value = -1.0
        if not 0 <= value < float("inf"):
            raise argparse.ArgumentTypeError(f"{text!r} is not a length of time such as 90s, 40m or 2h")
        return value
    return read


def span_words(seconds: float) -> str:
    """A length of time as a person says it, `40 minutes` or `90 seconds`."""
    for size, word in ((3600, "hour"), (60, "minute"), (1, "second")):
        if seconds >= size and seconds % size == 0:
            n = int(seconds // size)
            return f"{n} {word}{'' if n == 1 else 's'}"
    return f"{seconds:g} seconds"
