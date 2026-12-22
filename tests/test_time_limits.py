"""The tests' own guard: a program over its time limit ends while a test stands in for os.kill."""

import os
import subprocess
import threading

import pytest


def test_a_program_over_its_limit_ends_while_os_kill_is_replaced(monkeypatch):
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    said = []

    def run():
        try:
            subprocess.run(["sleep", "600"], capture_output=True, timeout=0.2, check=False)
        except subprocess.TimeoutExpired:
            said.append("over its limit")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(30)
    assert said == ["over its limit"]
    assert sent == []   # the stand-in is the package's to call, never subprocess's


def test_the_stand_in_still_sees_the_package_s_own_calls(monkeypatch):
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    os.kill(1, 0)
    assert sent == [(1, 0)]


def test_a_program_that_already_ended_is_not_signalled():
    p = subprocess.Popen(["true"])
    p.wait()
    p.kill()
    with pytest.raises(ProcessLookupError):
        os.kill(p.pid, 0)
