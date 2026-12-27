"""Tests for claude_ops.stopping. Each runs a small program, because the end of a process is what is tested."""
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from claude_ops.stopping import exit_on_stop

HEAD = """
import signal, sys, threading, time
from claude_ops.stopping import end_after, exit_on_stop
def ready(): print("ready", flush=True)
"""
#: the handler raises while the main thread holds the lock that the clean-up needs, as in a database driver
STUCK = """
lock = threading.Lock()
try:
    lock.acquire(); ready(); time.sleep(60)
finally:
    print("cleaning", flush=True)
    lock.acquire()
    print("never", flush=True)
"""


def run(body, *, stops=1, limit=30, **kw):
    """Start the program, stop it when it is ready, and answer its code, its words, its errors and the seconds."""
    p = subprocess.Popen([sys.executable, "-c", HEAD + textwrap.dedent(body)], text=True,
                         stdout=subprocess.PIPE, **{"stderr": subprocess.PIPE, **kw})
    try:
        assert p.stdout.readline() == "ready\n"
        t = time.monotonic()
        for n in range(stops):
            if n:
                assert p.stdout.readline() == "cleaning\n"
            os.kill(p.pid, signal.SIGTERM)
        out, err = p.communicate(timeout=limit)
        return p.returncode, out, err or "", time.monotonic() - t
    finally:
        p.kill()
        p.wait()


def test_a_clean_up_that_waits_for_ever_is_ended_and_says_where_it_stood():
    code, out, err, took = run("exit_on_stop(within=1)\n" + STUCK)
    assert code == 1 and out == "cleaning\n" and took >= 1
    assert "Timeout" in err and "<module>" in err


def test_the_plain_handler_does_wait_for_ever():
    """The fault itself, so the test above cannot pass on a program that would have ended anyway."""
    with pytest.raises(subprocess.TimeoutExpired):
        run("signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))\n" + STUCK, limit=3)


def test_a_healthy_clean_up_runs_whole_and_the_code_names_the_signal():
    code, out, err, _ = run("""
        exit_on_stop(within=20)
        try: ready(); time.sleep(60)
        finally: time.sleep(.3); print("clean", flush=True)
    """)
    assert (code, out, err) == (143, "clean\n", "")


def test_a_second_stop_does_not_cut_the_clean_up():
    code, out, _, _ = run("""
        exit_on_stop(within=20)
        try: ready(); time.sleep(60)
        finally: print("cleaning", flush=True); time.sleep(.5); print("clean", flush=True)
    """, stops=2)
    assert (code, out) == (143, "clean\n")


def test_an_exit_that_somebody_swallowed_still_ends_the_program():
    code, _, err, _ = run("""
        exit_on_stop(within=1)
        try: ready(); time.sleep(60)
        except BaseException: pass
        time.sleep(60)
    """)
    assert code == 1 and "Timeout" in err


def test_a_handler_of_the_programs_own_takes_the_limit():
    code, out, err, _ = run("""
        def mine(*_): end_after(1); sys.exit(143)
        signal.signal(signal.SIGTERM, mine)
    """ + textwrap.indent(STUCK, " " * 8))
    assert code == 1 and out == "cleaning\n" and "Timeout" in err


def test_a_closed_standard_error_ends_it_too():
    code, out, _, _ = run("sys.stderr.close(); sys.stderr = None\nexit_on_stop(within=1)\n" + STUCK)
    assert code != 143 and code != 0 and "never" not in out


@pytest.mark.parametrize("within", [0, -1])
def test_a_limit_of_nothing_is_refused(within):
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(ValueError):
        exit_on_stop(within=within)
    assert signal.getsignal(signal.SIGTERM) is before
