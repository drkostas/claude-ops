"""proclist reads the processes from the kernel, says what ps says, and says so when it could not look."""
from __future__ import annotations

import os
import pty
import signal
import subprocess
import sys
import time

import pytest

from claude_ops import config as cc
from claude_ops import chat, iterm, killguard, proclist, update

mac = pytest.mark.skipif(sys.platform != "darwin", reason="these readings are of the macOS kernel")


def _no_program(*_a, **_k):
    raise AssertionError("a program was started")


@pytest.fixture
def children():
    """One that runs, with a space in its words, and one that has ended and is not collected."""
    runs = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # proclist marker"], start_new_session=True)
    ended = subprocess.Popen(["/usr/bin/true"])
    end = time.monotonic() + 20
    while time.monotonic() < end and not (proclist.one(ended.pid) or proclist.Process(0, 0, 0, 0, True, "")).ended:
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
def test_the_readings_of_iterm_and_of_a_chat_start_no_ps(children, monkeypatch, tmp_path):
    runs, ended = children
    tmux, real, me = tmp_path / "tmux", subprocess.Popen, os.getpid()
    tmux.write_text(f"#!/bin/sh\ncase \"$*\" in *list-panes*) printf 'work\\t{os.getppid()}\\n';; "
                    f"*) printf '/dev/ttys001\\t{runs.pid}\\t5\\t0\\tclaude-a\\n';; esac\n")
    tmux.chmod(0o755)

    # below subprocess.run, because these functions hold that one as a default from when they were defined
    def only_tmux(argv, *a, **k):
        assert argv[0] == str(tmux), f"a program was started: {argv}"
        return real(argv, *a, **k)
    monkeypatch.setattr(subprocess, "Popen", only_tmux)
    monkeypatch.setattr(chat, "TMUX", str(tmux))
    assert iterm._children(me, None) >= 2 and iterm._children(me, None, besides=(runs.pid,)) == iterm._children(me, None) - 1
    assert iterm._children(runs.pid, None) == 0, "none is a number, and not an answer that is missing"
    table = {pid: (stat, age, line) for pid, stat, age, line in iterm.Processes().table()}
    assert table[runs.pid][0] == "R" and 0 <= table[runs.pid][1] < 120 and table[runs.pid][2].endswith("# proclist marker")
    assert table[ended.pid][0] == "Z"
    runs.send_signal(signal.SIGSTOP)
    end = time.monotonic() + 20
    while time.monotonic() < end and not proclist.one(runs.pid).stopped:
        time.sleep(0.01)
    assert {pid: stat for pid, stat, _age, _line in iterm.Processes().table()}[runs.pid] == "T", "a stopped one, as ps says it"
    runs.send_signal(signal.SIGCONT)
    assert chat.pane_owner(me) == "work" and chat.pane_owner(1) is None
    assert chat.parent_of(runs.pid)[0] == str(me) and chat.parent_of(runs.pid)[1] == table[runs.pid][2].split(" -c ")[0]
    assert iterm.doubled_clients(tmux=str(tmux)) == {} and isinstance(update.running_claude(), dict)


@mac
def test_the_folder_of_a_process_is_known_with_no_lsof(monkeypatch, tmp_path):
    there = tmp_path / "a folder"
    there.mkdir()
    runs = subprocess.Popen(["/bin/sleep", "60"], cwd=there)
    try:
        monkeypatch.setattr(subprocess, "Popen", _no_program)
        real = os.path.realpath(there)
        assert proclist.folder(runs.pid) == update.process_folder(runs.pid) == iterm.cwd_of(runs.pid) == real
        there.rmdir()
        assert proclist.folder(runs.pid) == real, "a folder that was removed keeps its path"
        assert proclist.folder(1) is None and proclist.folder(2 ** 22 + 7) is None
    finally:
        runs.kill()
        runs.wait()


def test_a_list_nobody_could_read_is_not_an_empty_one(monkeypatch, tmp_path):
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\nexit 0\n")
    tmux.chmod(0o755)
    assert iterm.doubled_clients(tmux=str(tmux)) == {}, "tmux with no client, and the processes are read"
    monkeypatch.setattr(killguard, "process_table", lambda commands=True: None)
    assert iterm._children(1, None) == -1 and iterm.doubled_clients(tmux=str(tmux)) is None


def test_every_process_is_listed_by_ps_only_where_the_kernel_gives_no_list():
    """`ps` over every process waits on a loaded machine, so each such call stands behind a reading of `proclist`. A new
    one belongs there too, or it is counted here with the reason. sessions.py asks `ps` in _programs_of_ps, only when
    `proclist.listing` gives no list."""
    import re
    from pathlib import Path
    src = Path(proclist.__file__).parent
    lists = {f.name: n for f in sorted(src.rglob("*.py"))
             if (n := len(re.findall(r"""["'](?:/bin/)?ps["'],\s*["']-(?:A|ax|e)""", f.read_text(encoding="utf-8"))))}
    assert lists == {"config.py": 1, "killguard.py": 1, "iterm.py": 2, "mcp_containers.py": 1, "sessions.py": 1,
                     "update.py": 1}, lists


@mac
def test_a_few_processes_are_read_without_the_others(children, monkeypatch):
    runs, ended = children
    whole, asked = cc.processes_read(), []
    monkeypatch.setattr(subprocess, "Popen", _no_program)
    monkeypatch.setattr(proclist, "listing", lambda: pytest.fail("the whole list was read"))
    monkeypatch.setattr(proclist, "arguments", lambda pid, real=proclist.arguments: asked.append(pid) or real(pid))
    few = cc.processes_asked()
    line, pid = [], runs.pid
    while pid and pid in few:
        line.append(pid)
        pid = few[pid]["ppid"]
    assert line[:2] == [runs.pid, os.getpid()] and line[-1] == 1
    for p in (*line, ended.pid):
        assert {k: v for k, v in few[p].items() if k != "cpu"} == {k: v for k, v in whole[p].items() if k != "cpu"}, p
    assert few[ended.pid]["comm"] == proclist.DEFUNCT and few[runs.pid]["cpu"] >= 0
    assert asked == line, "each once, however often it is asked for, and one that has ended has no words"
    assert few and few.get(2 ** 22) is None and 2 ** 22 not in few and few.get(None, 7) == 7 and few.get(-1) is None
    with pytest.raises(KeyError):
        few[2 ** 22]


@mac
def test_a_caller_that_goes_through_them_gets_the_whole_table_once(monkeypatch):
    read, me = [], os.getpid()
    monkeypatch.setattr(cc, "processes_read", lambda *, env=None: read.append(env) or {7: {"ppid": 1}, me: {"ppid": 7}})
    few = cc.processes_asked(env={"A": "b"})
    assert few[me]["ppid"] == os.getppid() and few and read == []
    assert sorted(few) == [7, me] and len(few) == 2 and few[me] == {"ppid": 7} and 1 not in few and read == [{"A": "b"}]


@mac
def test_a_process_the_kernel_says_nothing_about_is_looked_for_in_the_whole_table(monkeypatch):
    few = cc.processes_asked()

    def refuses(pid):
        raise OSError(12, "no memory")

    monkeypatch.setattr(proclist, "one", refuses)
    monkeypatch.setattr(cc, "processes_read", lambda *, env=None: {7: {"ppid": 1}})
    assert few[7] == {"ppid": 1} and 8 not in few and not cc.unread(few)
    assert cc.processes_asked() == {7: {"ppid": 1}}
    assert proclist.alive(os.getpid()) is True, "a state that cannot be read counts as running"


@mac
def test_a_table_nobody_could_read_says_so(monkeypatch):
    few, me = cc.processes_asked(), os.getpid()
    monkeypatch.setattr(cc, "processes_read", lambda *, env=None: None)
    assert 2 ** 22 not in few and few[me] and not cc.unread(few), "a process the kernel knows nothing of does not run"

    def refuses(pid):
        raise OSError(12, "no memory")

    monkeypatch.setattr(proclist, "one", refuses)
    assert 8 not in few and cc.unread(few) and bool(few), "and here the kernel refused and no list came either"
    assert few[me]["ppid"] == os.getppid() and list(few) == [me], "what was read before still holds, and only that"
    counted = cc._Asked(None)
    assert len(counted) == 0 and cc.unread(counted)


def test_an_empty_table_is_one_nobody_could_read():
    assert cc.unread({}) and not cc.unread({1: {"ppid": 0}})


def test_a_kernel_that_refuses_is_not_a_process_that_does_not_run(monkeypatch):
    refuses = type("Kernel", (), {"sysctl": staticmethod(lambda *a: -1)})()
    monkeypatch.setattr(proclist, "_libraries", lambda: (refuses, None))
    with pytest.raises(OSError, match="did not say whether process 7 runs"):
        proclist.one(7)


@mac
def test_a_kernel_that_does_not_know_this_process_is_not_asked_one_by_one(monkeypatch):
    whole, real = {1: {"ppid": 0}}, proclist.one
    monkeypatch.setattr(cc, "processes", lambda *, env=None: whole)
    for wrong in (lambda pid: None, lambda pid: real(pid)._replace(ppid=0), lambda pid: real(pid)._replace(uid=1)):
        monkeypatch.setattr(proclist, "one", wrong)
        assert cc.processes_asked() is whole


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
            proclist.processor_seconds(os.getpid()), proclist.command_lines([os.getpid()]),
            proclist.one(os.getpid())) == (None,) * 6
    # a stand-in, because a real `ps` of every process can take longer than its limit on an overloaded machine
    asked, row = [], f"{os.getpid()} {os.getppid()} Thu Oct  9 12:00:00 2026 0:01.00 python\n"
    monkeypatch.setattr(cc, "_run", lambda argv, env: asked.append(argv[:2]) or row)
    for table in (cc.processes_read(), cc.processes_asked()):
        assert table is not None and table[os.getpid()]["ppid"] == os.getppid()
    assert asked == [["/bin/ps", "-A"]] * 2
    assert os.getpid() in update.command_lines([os.getpid()])


@pytest.fixture
def not_collected():
    """A program that has ended while its parent, this process, has not asked for its result."""
    p = subprocess.Popen([sys.executable, "-c", ""])
    os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)         # waits for the end and leaves it there
    yield p.pid
    p.wait()


def test_a_program_that_ended_and_was_not_collected_is_not_alive(not_collected):
    """A signal of 0 still answers for it, so a check by the signal alone keeps whatever it held for as long as its parent
    lives."""
    os.kill(not_collected, 0)
    assert proclist.alive(not_collected) is False


def test_alive_tells_running_gone_and_no_answer(monkeypatch):
    done = subprocess.Popen([sys.executable, "-c", ""])
    done.wait()
    assert proclist.alive(os.getpid()) is True and proclist.alive(str(os.getpid())) is True
    assert proclist.alive(1) is True, "another user's process"
    assert proclist.alive(done.pid) is False
    for nothing in (None, "", "x", 0, -1, -os.getpgrp(), 2 ** 80):      # 0 and below are groups of processes
        assert proclist.alive(nothing) is None, nothing
    monkeypatch.setattr(proclist, "_ended", lambda pid: False)          # its state could not be read
    assert proclist.alive(os.getpid()) is True


def test_a_group_runs_for_as_long_as_one_member_does(monkeypatch):
    p = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, start_new_session=True)
    real = proclist.listing
    try:
        for ask in (real, lambda: None):        # the kernel's list, and the signal where there is none
            monkeypatch.setattr(proclist, "listing", ask)
            assert proclist.group_alive(p.pid) is True and proclist.group_alive(os.getpgrp()) is True
    finally:
        p.stdin.close()
        p.wait()
    for ask in (real, lambda: None):
        monkeypatch.setattr(proclist, "listing", ask)
        assert proclist.group_alive(p.pid) is False
    for nothing in (None, "x", 0, 1, -5):
        assert proclist.group_alive(nothing) is None, nothing


def test_what_an_ended_program_held_is_free(not_collected, tmp_path, monkeypatch):
    """The heavy slot, a watcher's lock, a held worktree and a browser slot, each held by a program that has ended."""
    from claude_ops import heavy, slots, watch
    from claude_ops.hooks import held_worktrees
    assert heavy.same_job(not_collected, time.time()) is False
    monkeypatch.setattr(heavy, "SLOT", tmp_path / "slot")
    monkeypatch.setattr(heavy, "TAKING", tmp_path / "taking")
    for pid, left in ((not_collected, False), (os.getpid(), True)):
        (tmp_path / "slot").mkdir(exist_ok=True)
        (tmp_path / "slot" / "who.json").write_text(f'{{"pid": {pid}, "at": {time.time()}}}')
        heavy.clear_stale()
        assert (tmp_path / "slot").is_dir() is left, pid
    for pid, taken in ((not_collected, True), (os.getpid(), False), (1, False), ("", True)):
        lock = tmp_path / f"lock{pid}"
        lock.mkdir()
        (lock / "pid").write_text(str(pid))
        with watch.lock(lock) as mine:
            assert mine is taken, pid
    assert held_worktrees._alive(not_collected) is False and held_worktrees._alive(1) is True
    (tmp_path / "playwright-1").mkdir()
    (tmp_path / "playwright-1" / "SingletonLock").symlink_to(f"host-{not_collected}")
    assert slots.read(tmp_path / "playwright-1")["state"] == "stale"


def test_no_module_asks_by_the_signal_alone():
    """One place asks whether a process runs. A second copy of the question would forget the ended one again."""
    import re
    from pathlib import Path
    src = Path(proclist.__file__).parent
    asks = {str(f.relative_to(src)): n for f in sorted(src.rglob("*.py"))
            if (n := len(re.findall(r"os\.kill\([^\n]*,\s*0\)", f.read_text(encoding="utf-8"))))}
    assert asks == {"proclist.py": 1}, asks


@mac
def test_the_file_of_a_program_is_read_for_any_user(children):
    runs, ended = children
    assert proclist.path(1) == "/sbin/launchd", "it belongs to root"
    assert os.path.basename(proclist.path(runs.pid)).lower().startswith("python")
    assert proclist.path(2 ** 30) is None, "no such process"


@mac
def test_the_count_of_starts_rises_with_what_this_test_starts(monkeypatch):
    before = proclist.starts()
    for _ in range(20):
        subprocess.run(["/usr/bin/true"], check=True)
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE):       # the newest one still runs when it is read
        after = proclist.starts()
    assert 0 < before and before + 20 < after < proclist.STARTS_LIMIT == 2 ** 31
    monkeypatch.setattr(subprocess, "Popen", _no_program)
    assert proclist.starts() > 0, "no program is started to read it"


def test_the_count_is_unknown_when_the_kernel_does_not_say(monkeypatch):
    monkeypatch.setattr(proclist, "listing", lambda: None)
    assert proclist.starts() is None
    monkeypatch.setattr(proclist, "listing", lambda: {2 ** 30: None})      # a list that does not hold this process
    assert proclist.starts() is None
    monkeypatch.setattr(proclist, "_libraries", lambda: None)
    assert proclist.starts() is None and proclist.path(1) is None


@mac
def test_a_process_with_a_terminal_is_told_from_one_with_none(monkeypatch):
    pid, fd = pty.fork()
    if pid == 0:
        os.write(1, b"x")
        time.sleep(60)
        os._exit(0)
    bare = None
    try:
        assert os.read(fd, 1) == b"x", "the child writes once its terminal is its own"
        bare = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True, stdin=subprocess.DEVNULL)
        monkeypatch.setattr(subprocess, "Popen", _no_program)
        got = cc.terminals([pid, bare.pid, 2 ** 22])
        assert got is not None, "the reading failed"
        assert got.get(pid) is True, f"no terminal read for the one that has one: {got}"
        assert got == {pid: True, bare.pid: False}, "and a process that does not run is left out"
        assert proclist.one(pid).terminal is not None and proclist.one(bare.pid).terminal is None
    finally:
        monkeypatch.undo()
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        os.close(fd)
        if bare:
            bare.kill()
            bare.wait()


def test_where_there_is_no_such_kernel_ps_says_which_have_a_terminal(monkeypatch):
    monkeypatch.setattr(proclist, "_libraries", lambda: None)
    said = []

    def ps(code, out, err=""):
        def run(argv, **_k):
            said.append(argv)
            return subprocess.CompletedProcess(argv, code, out, err)
        monkeypatch.setattr(subprocess, "run", run)
        return cc.terminals([7, 8, 9])

    assert ps(0, "    7 pts/0\n    8 ?\n    9 ??\n") == {7: True, 8: False, 9: False}
    assert said[-1] == ["/bin/ps", "-o", "pid=,tty=", "-p", "7,8,9"]
    assert ps(1, "") == {}, "none of them runs"
    assert ps(1, "", "ps: unknown option") is None and ps(2, "") is None, "a ps that failed is not an answer"

    def late(argv, **_k):
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(subprocess, "run", late)
    assert cc.terminals([7]) is None and cc.terminals([]) == {}


@mac
def test_a_kernel_that_refuses_gives_no_answer_about_terminals(monkeypatch):
    def refuses(pid):
        raise OSError(12, "no memory")

    monkeypatch.setattr(proclist, "one", refuses)
    assert proclist.terminals([os.getpid()]) is None
