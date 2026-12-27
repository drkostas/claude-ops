"""stages.Stages: the seconds each named stage of a pass took, from a clock the test controls."""
from __future__ import annotations

import pytest

from claude_ops.stages import Stages


class Clock:
    """A clock that moves only when the test says so."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.now += seconds


def test_each_stage_is_timed_in_the_order_it_first_ran():
    clock = Clock()
    stages = Stages(clock)
    with stages.stage("fetch"):
        clock.wait(41.2)
    with stages.stage("report"):
        clock.wait(3.0)
    assert [name for name, _ in stages.laps()] == ["fetch", "report"]
    assert dict(stages.laps()) == pytest.approx({"fetch": 41.2, "report": 3.0})
    assert stages.summary() == "fetch 41.2 s; report 3.0 s"


def test_slowest_names_the_longest_first_and_stops_at_n():
    clock = Clock()
    stages = Stages(clock)
    for name, secs in (("a", 2.0), ("b", 30.0), ("c", 9.0), ("d", 0.4)):
        with stages.stage(name):
            clock.wait(secs)
    assert stages.slowest(2) == "b 30.0 s; c 9.0 s"
    assert stages.slowest(10) == "b 30.0 s; c 9.0 s; a 2.0 s; d 0.4 s"
    assert stages.slowest() == "b 30.0 s; c 9.0 s; a 2.0 s"


def test_slowest_is_empty_when_nothing_ran_or_n_is_not_positive():
    clock = Clock()
    stages = Stages(clock)
    assert stages.slowest(3) == ""
    with stages.stage("a"):
        clock.wait(1.0)
    assert stages.slowest(0) == ""
    assert stages.slowest(-1) == ""


def test_equal_seconds_keep_the_order_the_stages_first_ran():
    clock = Clock()
    stages = Stages(clock)
    for name in ("first", "second", "third"):
        with stages.stage(name):
            clock.wait(5.0)
    assert stages.slowest(3) == "first 5.0 s; second 5.0 s; third 5.0 s"


def test_a_stage_run_again_adds_its_seconds_under_one_name():
    clock = Clock()
    stages = Stages(clock)
    for _ in range(3):
        with stages.stage("item"):
            clock.wait(4.0)
    with stages.stage("other"):
        clock.wait(5.0)
    assert stages.laps() == [("item", pytest.approx(12.0)), ("other", pytest.approx(5.0))]
    assert stages.slowest(1) == "item 12.0 s"


def test_a_stage_that_raises_is_timed_and_its_exception_goes_on():
    clock = Clock()
    stages = Stages(clock)
    with pytest.raises(ValueError, match="boom"):
        with stages.stage("read"):
            clock.wait(7.5)
            raise ValueError("boom")
    assert stages.slowest(1) == "read 7.5 s"
    with stages.stage("after"):
        clock.wait(1.0)
    assert [name for name, _ in stages.laps()] == ["read", "after"]


def test_total_counts_the_gaps_between_stages():
    clock = Clock()
    stages = Stages(clock)
    clock.wait(2.0)
    with stages.stage("a"):
        clock.wait(3.0)
    clock.wait(5.0)
    assert stages.total() == pytest.approx(10.0)
    assert dict(stages.laps()) == pytest.approx({"a": 3.0})


def test_the_default_clock_moves_forward():
    stages = Stages()
    with stages.stage("a"):
        pass
    assert stages.total() >= 0.0
    assert stages.laps()[0][1] >= 0.0
