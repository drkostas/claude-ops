"""until() waits on the condition and comes back the moment it holds, without using real time.

Every test here drives its own clock and its own sleep, so the suite spends no time waiting and the
behaviour under test is the arithmetic rather than the machine's timing.
"""

from __future__ import annotations

import time

import pytest

from claude_ops.waiting import GROWTH, STEP_MAX_S, checks_for, until


class FakeTime:
    """A clock that only moves when something sleeps, so a wait can be examined exactly."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_a_condition_that_already_holds_costs_no_waiting_at_all():
    t = FakeTime()
    calls = []

    def holds():
        calls.append(1)
        return "ready"

    assert until(holds, sleep=t.sleep, clock=t.clock) == "ready"
    assert t.slept == [], "nothing should have slept"
    assert len(calls) == 1, "the condition is tested once and that is the whole call"


def test_the_condition_s_own_value_comes_back_not_just_true():
    t = FakeTime()
    answers = iter([None, None, {"line": 7}])
    got = until(lambda: next(answers), sleep=t.sleep, clock=t.clock)
    assert got == {"line": 7}, "the caller can wait FOR something, not only for a yes"


def test_a_condition_that_never_holds_returns_its_falsy_value_after_the_deadline():
    t = FakeTime()
    assert until(lambda: None, most=2.0, sleep=t.sleep, clock=t.clock) is None
    assert sum(t.slept) == pytest.approx(2.0), "it waits the deadline and not a moment more"


def test_the_gap_starts_short_so_a_quick_condition_is_noticed_quickly():
    t = FakeTime()
    seen = []

    def holds():
        seen.append(t.now)
        return len(seen) == 3

    assert until(holds, sleep=t.sleep, clock=t.clock) is True
    assert t.slept[0] == pytest.approx(0.005)
    assert sum(t.slept) < 0.02, (
        f"a condition holding on the third check should cost under 20 ms of waiting, not {sum(t.slept)}")


def test_the_gap_grows_and_stops_at_the_cap_so_a_long_wait_does_not_spin():
    t = FakeTime()
    until(lambda: False, most=20.0, sleep=t.sleep, clock=t.clock)
    assert t.slept[1] == pytest.approx(0.005 * GROWTH), "each gap is the one before times the growth"
    assert max(t.slept) <= STEP_MAX_S, "no gap is longer than the cap"
    assert t.slept[-5] == pytest.approx(STEP_MAX_S), "the late gaps sit at the cap"
    # ⭐ the point of the cap: a 20 second wait costs about a hundred checks, not four thousand
    assert 80 < len(t.slept) < 200, f"{len(t.slept)} checks for 20 seconds is the wrong order"


def test_a_gap_never_runs_past_the_deadline():
    t = FakeTime()
    until(lambda: False, most=1.333, sleep=t.sleep, clock=t.clock)
    assert sum(t.slept) == pytest.approx(1.333), (
        "the last gap is shortened to land on the deadline, so the call does not return late")


def test_checks_for_matches_what_a_wait_actually_costs():
    # ⭐ a caller choosing a deadline can see its cost without running it, and this holds the two
    # together, so the published figure cannot drift from the behaviour
    for most in (0.5, 5.0, 20.0, 60.0):
        t = FakeTime()
        n = []
        until(lambda: n.append(1), most=most, sleep=t.sleep, clock=t.clock)
        assert len(n) == checks_for(most), f"at {most} s: ran {len(n)}, published {checks_for(most)}"


def test_it_uses_the_monotonic_clock_by_default_not_the_wall_clock():
    # a deadline taken from the wall clock moves when the machine's clock is corrected, so a wait
    # can end early or run long for a reason that has nothing to do with what it waits for
    import inspect

    sig = inspect.signature(until)
    assert sig.parameters["clock"].default is time.monotonic
    assert sig.parameters["clock"].default is not time.time


def test_an_expensive_condition_can_be_given_a_longer_first_gap():
    t = FakeTime()
    until(lambda: False, most=1.0, first=0.2, sleep=t.sleep, clock=t.clock)
    assert t.slept[0] == pytest.approx(0.2)
    assert len(t.slept) < 10, "testing the condition should not cost more than waiting for it"
