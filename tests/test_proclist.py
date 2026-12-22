"""proclist reads the processes from the kernel, says what ps says, and says so when it could not look."""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from claude_ops import config as cc
from claude_ops import killguard, proclist, update

mac = pytest.mark.skipif(sys.platform != "darwin", reason="these readings are of the macOS kernel")


def _no_program(*_a, **_k):
    raise AssertionError("a program was started")


@pytest.fixture
def children():
    """One that runs, with a space in its words, and one that has ended and is not collected."""
    runs = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # proclist marker"], start_new_session=True)
    ended = subprocess.Popen(["/usr/bin/true"])
    end = time.monotonic() + 20
    while time.monotonic() < end and not (proclist.listing() or {ended.pid: proclist.Process(0, 0, 0, 0, True, "")})[ended.pid].ended:
        time.sleep(0.01)
    yield runs, ended
    runs.kill()
    runs.wait()
    ended.wait()


@mac
def test_every_reader_answers_with_no_program_started(children, monkeypatch):
    runs, ended = children
    monkeypatch.setattr(subprocess, "Popen", _no_program)       # which subprocess.run starts them with
    procs, table = cc.processes_read(), killguard.process_table()
    assert procs[runs.pid]["ppid"] == os.getpid() == table[runs.pid][0]
    assert table[runs.pid][1] == runs.pid, "it leads its own group"
    assert table[runs.pid][2].endswith("# proclist marker")
    assert procs[runs.pid]["comm"] == table[runs.pid][2].split(" -c ")[0]
    assert procs[runs.pid]["cpu"] >= 0 and abs(procs[runs.pid]["started"].timestamp() - time.time()) < 60
    assert procs[ended.pid]["comm"] == table[ended.pid][2] == proclist.DEFUNCT
    assert procs[1]["ppid"] == 0 and procs[1]["comm"].endswith("launchd") and procs[1]["cpu"] is None
    assert update.command_lines([runs.pid, ended.pid]) == {runs.pid: table[runs.pid][2]}


@mac
def test_it_says_what_ps_says(children):
    """Parents, owners and start times of every process, and the program of the user's own ones. A process that changed
    between the readings is left out, so ps stands between two of them."""
    before = cc.processes_read()
    said = subprocess.run(["/bin/ps", "-A", "-o", cc.PS_FIELDS], capture_output=True, text=True, check=True).stdout
    after, rows, ps = cc.processes_read(), proclist.listing(), cc.parse_ps(said)
    same = [p for p in ps if p in rows and p in before and p in after and before[p]["comm"] == after[p]["comm"]
            and before[p]["started"] == after[p]["started"]]
    assert len(same) > 0.7 * len(ps)
    assert [p for p in same if ps[p]["started"] != after[p]["started"]] == []
    assert [p for p in same if ps[p]["ppid"] not in (before[p]["ppid"], after[p]["ppid"])] == []
    own = [p for p in same if rows[p].uid == os.getuid()]
    # a program can rename itself between two looks (a database server does), so a few may differ
    assert len(own) > 5 and sum(ps[p]["comm"] != after[p]["comm"] for p in own) <= 0.01 * len(own) + 2
    assert ps[os.getpid()]["started"].isoformat() == after[os.getpid()]["started"].isoformat()


@mac
def test_one_that_cannot_be_read_is_asked_again_and_then_named_as_ps_names_it(children, monkeypatch):
    runs, _ended = children
    asked, real = [], proclist.arguments

    def arguments(pid, room=None):
        if pid != runs.pid:
            return real(pid, room)
        asked.append(pid)
        return None if len(asked) < fails else real(pid, room)

    monkeypatch.setattr(proclist, "arguments", arguments)
    fails = 2
    assert proclist.snapshot()[runs.pid][1][-1].endswith("# proclist marker"), "the second time it answered"
    asked, fails = [], 99
    row, words = proclist.snapshot()[runs.pid]
    assert words is None and len(asked) == 2
    assert proclist.program(runs.pid, row, words) == f"({row.name})"
    assert proclist.command_lines([runs.pid]) is None, "it runs, so leaving it out would say that it does not"
    assert proclist.command_lines([2 ** 22]) == {}, "and this one does not run"


@mac
def test_a_list_that_does_not_know_this_process_is_not_believed(monkeypatch):
    real = proclist._parse
    monkeypatch.setattr(proclist, "_parse", lambda raw: {p: r for p, r in real(raw).items() if p != os.getpid()})
    assert proclist.listing() is None
    monkeypatch.setattr(proclist, "_parse", lambda raw: {p: r._replace(pgid=r.pgid + 1) for p, r in real(raw).items()})
    assert proclist.listing() is None


def test_where_there_is_no_such_kernel_every_answer_is_none_and_ps_is_asked(monkeypatch):
    monkeypatch.setattr(proclist, "_libraries", lambda: None)
    assert (proclist.listing(), proclist.snapshot(), proclist.arguments(os.getpid()),
            proclist.processor_seconds(os.getpid()), proclist.command_lines([os.getpid()])) == (None,) * 5
    procs = cc.processes_read()
    assert procs is not None and procs[os.getpid()]["ppid"] == os.getppid()
    assert os.getpid() in update.command_lines([os.getpid()])
