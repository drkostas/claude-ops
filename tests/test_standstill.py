import datetime as dt
import os
import sys
import threading
import time

import pytest

from claude_ops import standstill as ss


def told(asks, *, after=0.3, every=0.02, for_s=1.2):
    """What a watch over `asks` says in `for_s` seconds: [("still" or "over", asks, seconds)]."""
    said, stop = [], threading.Event()
    keep = lambda kind: lambda s: said.append((kind, list(s.asks), s.seconds))
    t = threading.Thread(target=ss.watch, args=(keep("still"),),
                         kwargs=dict(after=after, every=every, asks=asks, on_over=keep("over"), stop=stop))
    t.start()
    time.sleep(for_s)
    stop.set()
    t.join(5)
    assert not t.is_alive()
    return said


def test_an_ask_without_an_answer_is_told_once_while_it_lasts_and_once_when_it_is_over():
    began, held, when = time.monotonic(), threading.Event(), []

    def disk():
        if not held.is_set():
            time.sleep(0.8)
            held.set()

    said, stop = [], threading.Event()
    t = threading.Thread(target=ss.watch, args=(lambda s: (said.append(("still", list(s.asks))), when.append(held.is_set())),),
                         kwargs=dict(after=0.3, every=0.02, asks={"disk": disk, "name": lambda: None}, stop=stop,
                                     on_over=lambda s: said.append(("over", list(s.asks), s.seconds, s.over))))
    t.start()
    while len(said) < 2 and time.monotonic() - began < 10:
        time.sleep(0.02)
    time.sleep(0.3)
    stop.set()
    t.join(5)
    assert said[0] == ("still", ["disk"]) and when == [False]           # told while the disk still had not answered
    assert said[1][:2] == ("over", ["disk"]) and said[1][3] and 0.75 <= said[1][2] < 5
    assert len(said) == 2


def test_a_slow_answer_below_the_limit_is_none():
    assert told({"disk": lambda: time.sleep(0.05)}, after=2.0, for_s=0.8) == []


def test_an_ask_that_refuses_has_answered():
    def refuses():
        raise OSError("no more processes")
    assert told({"program": refuses}, after=2.0, for_s=0.6) == []


def test_a_watcher_that_got_no_turn_itself_says_so(monkeypatch):
    class Late(threading.Event):
        waits = 0

        def wait(self, timeout=None):
            Late.waits += 1
            if Late.waits > 3:
                self.set()
            time.sleep(0.5 if Late.waits == 2 else 0.01)
            return self.is_set()

    said = []
    ss.watch(lambda s: said.append((s.asks, round(s.seconds, 1))), after=0.3, asks={}, stop=Late(),
             on_over=lambda s: said.append("over"))
    assert said[0][0] == [ss.TURN] and said[0][1] >= 0.4 and said[1] == "over"


@pytest.mark.skipif(sys.platform != "darwin", reason="they ask macOS")
def test_the_real_asks_answer():
    for name, ask in ss.ASKS.items():
        ask()


@pytest.fixture
def program(tmp_path):
    p = tmp_path / "spindump"
    p.write_text('#!/bin/bash\necho "$@" > "${@: -1}"\n')
    p.chmod(0o755)
    return str(p)


def test_a_picture_is_kept_and_the_oldest_of_ours_goes(tmp_path, program):
    where = tmp_path / "pictures"
    where.mkdir()
    for day in (1, 2, 3):
        (where / f"standstill-2020010{day}T000000Z.txt").write_text("x")
    (where / "standstill-notes.txt").write_text("somebody else's")
    path = ss.picture(where, seconds=3, keep=2, prefix=(), program=program)
    assert path.read_text().split()[:3] == ["-notarget", "3", "100"]
    assert sorted(os.listdir(where)) == ["standstill-20200103T000000Z.txt", path.name, "standstill-notes.txt"]


def test_no_picture_is_none(tmp_path):
    assert ss.picture(tmp_path / "a", prefix=(), program="/nowhere/spindump") is None
    assert ss.picture(tmp_path / "b", prefix=(), program="/usr/bin/false") is None


def test_who_holds_things_up(tmp_path):
    p = tmp_path / "picture.txt"
    lock = "  *1 ??? (kernel + 610496) [0xff] (blocked by turnstile with priority 46 waiting for editor [17] [unique pid 99] thread 0x1e, kernel mutex owned by kernel_task [0] thread 0x65)\n"
    p.write_text(lock * 3
                 + "  1 __wait4 + 8 (libsystem) [0x1] (blocked by wait4 on any child process)\n" * 9
                 + "  1 mach_msg + 8 (libsystem) [0x1] (blocked by turnstile waiting for WindowServer [263] after 2 hops)\n"
                 + "  1 main + 8 (a program about being blocked by nobody)\n")
    assert ss.held_up(p) == [("turnstile waiting for editor [17], kernel mutex owned by kernel_task [0]", 3),
                             ("turnstile waiting for WindowServer [263] after 2 hops", 1)]


def test_a_picture_says_when_it_really_began(tmp_path):
    p = tmp_path / "standstill-20260102T100000Z.txt"
    p.write_text("Date/Time:        2026-01-02 12:01:40.417 +0200\nEnd time:         2026-01-02 12:01:42.422 +0200\n")
    assert ss.taken_at(p).astimezone(dt.timezone.utc).isoformat() == "2026-01-02T10:01:40.417000+00:00"
    p.write_text("no header\n")
    assert ss.taken_at(p) is None


def test_an_ask_that_fails_in_any_way_is_an_answer():
    calls, over = [], threading.Event()

    def broken():
        calls.append(1)
        if len(calls) >= 3:
            over.set()
        raise ValueError("not an OSError")

    stop, still = threading.Event(), []
    t = threading.Thread(target=ss.watch, args=(still.append,), daemon=True,
                         kwargs={"after": 30, "every": 0.01, "asks": {"broken": broken}, "stop": stop})
    t.start()
    assert over.wait(20) and still == []
    stop.set()
    t.join(20)
