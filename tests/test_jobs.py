"""jobs: what detach started and has not seen end, and which of those were lost."""
from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time

import pytest

from claude_ops import detach, jobs, proclist


@pytest.fixture(autouse=True)
def own_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "0d0e0f10-1111-4222-8333-444455556666")


def _until(what, seconds=60.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(0.02)
    return what()


def _waits(release):
    return [sys.executable, "-c",
            f"import os, time\nend = time.monotonic() + 90\n"
            f"while not os.path.exists({str(release)!r}) and time.monotonic() < end:\n    time.sleep(0.02)\n"
            f"print('file' if {jobs.FILE_ENV!r} in os.environ else 'clean')"]


def test_a_running_job_is_kept_with_what_it_needs_to_start_again_and_goes_when_it_ends(tmp_path):
    release, log = tmp_path / "go", tmp_path / "a log.txt"
    argv = _waits(release)
    pid = detach.detach(argv, str(log), cwd=str(tmp_path))
    row = _until(lambda: next((r for r in jobs.pending() if r["pid"]), None))
    assert (row["pid"], row["argv"], row["cwd"], row["log"]) == (pid, argv, str(tmp_path), str(log))
    assert row["session"] == "0d0e0f10-1111-4222-8333-444455556666"
    assert row["lost"] is False and jobs.lost() == []
    release.touch()
    assert _until(lambda: "detach end: exit 0" in log.read_text())
    assert _until(lambda: jobs.pending() == [])
    assert log.read_text().startswith("clean\n"), "the command does not inherit the name of its job's file"


def test_a_job_ended_by_a_signal_is_not_lost(tmp_path):
    log = tmp_path / "log"
    pid = detach.detach(_waits(tmp_path / "never"), str(log))
    assert _until(lambda: [r for r in jobs.pending() if r["pid"]])
    os.killpg(pid, signal.SIGTERM)
    assert _until(lambda: "detach end: signal SIGTERM" in log.read_text())
    assert _until(lambda: jobs.pending() == [])


def test_a_stop_right_after_the_start_leaves_an_end_line(tmp_path, monkeypatch):
    """The stop is sent as soon as the process exists, before the supervisor's Python has started."""
    log, before, real = tmp_path / "log", signal.pthread_sigmask(signal.SIG_BLOCK, []), subprocess.Popen

    def popen(argv, **k):
        proc = real(argv, **k)
        if detach.SUPERVISOR in argv:
            proc.send_signal(signal.SIGTERM)
        return proc
    monkeypatch.setattr(subprocess, "Popen", popen)
    pid = detach.detach(["/bin/sleep", "60"], str(log))
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == before, "the caller's own signals are as they were"
    assert _until(lambda: "detach end: " in log.read_text() or not proclist.alive(pid))
    assert "detach end: signal SIGTERM" in log.read_text(), "the supervisor itself was ended"
    assert _until(lambda: jobs.pending() == [])


@pytest.mark.parametrize("moment", ["its pid is in the file", "its command starts"])
def test_a_stop_before_the_command_runs_reaches_it(tmp_path, moment):
    """The stop is sent by the supervisor itself at the named moment, so no busy machine is needed to hit it."""
    log, job = tmp_path / "log", tmp_path / "job.json"
    job.write_text("{}")
    lines = ["import os, signal, subprocess, sys", f"sys.path.insert(0, {os.path.dirname(detach.SUPERVISOR)!r})",
             "import detach_supervisor as d", "stop = lambda: os.kill(os.getpid(), signal.SIGTERM)"]
    if moment == "its command starts":
        lines += ["real = subprocess.Popen", "def popen(*a, **k):", "    stop()", "    return real(*a, **k)",
                  "subprocess.Popen = popen"]
    else:
        lines += ["real = d.started", "def started(path):", "    real(path)", "    stop()", "d.started = started"]
    lines += [f"d.run({str(log)!r}, ['/bin/sleep', '30'], {str(job)!r})"]
    done = subprocess.run([sys.executable, "-c", "\n".join(lines)], capture_output=True, text=True, timeout=25)
    assert done.returncode == 0, f"the supervisor itself ended ({done.returncode}): {done.stderr}"
    assert "detach end: signal SIGTERM" in log.read_text() and not job.exists()


def test_a_job_whose_supervisor_alone_was_killed_runs_until_its_command_ends(tmp_path):
    release, log = tmp_path / "go", tmp_path / "log"
    pid = detach.detach(_waits(release), str(log))
    assert _until(lambda: [r for r in jobs.pending() if r["pid"]])
    assert _until(lambda: any(r.pgid == pid and p != pid for p, r in (proclist.listing() or {0: None}).items() if r)
                  or proclist.listing() is None)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    row, = jobs.pending()
    assert proclist.alive(pid) is False and row["lost"] is False, "its command still runs, so it must not be started again"
    release.touch()
    assert _until(jobs.lost), "and once the command is gone too, no end line will come"
    assert "clean" in log.read_text() and "detach end:" not in log.read_text()


def test_a_job_whose_supervisor_was_killed_outright_is_lost_until_it_is_forgotten(tmp_path, capsys):
    log = tmp_path / "log"
    pid = detach.detach(_waits(tmp_path / "never"), str(log), cwd=str(tmp_path))
    assert _until(lambda: [r for r in jobs.pending() if r["pid"]])
    assert jobs.main(["--forget", jobs.pending()[0]["job"]]) == 2, "one that runs is not forgotten"
    os.killpg(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    row, = _until(jobs.lost)
    assert "detach end:" not in log.read_text()
    capsys.readouterr()
    assert jobs.main(["--lost", "--json"]) == 0
    assert [r["job"] for r in json.loads(capsys.readouterr().out)] == [row["job"]]
    assert jobs.command(row).startswith(f"claude-ops detach --log {log} --cwd {tmp_path} -- ")
    assert jobs.main(["--forget", row["job"]]) == 0
    assert jobs.pending() == []
    assert jobs.main(["--forget", row["job"]]) == 2


ROW = {"job": "x", "argv": ["a"], "cwd": "/", "log": "/l", "session": None, "started": 1000.0, "pid": 42}


@pytest.mark.parametrize("change, alive, began, lost", [
    ({}, True, 1001.0, False),
    ({}, False, None, True),
    ({}, True, 1000.0 + jobs.SAME_S + 1, True),     # after a restart the pid belongs to another program
    ({}, True, 1000.0 + jobs.SAME_S - 1, False),    # a supervisor that a loaded machine started late
    ({}, True, None, False),                        # the start could not be read, so it is not called lost
    ({}, None, 1000.0 + jobs.SAME_S + 1, False),    # nothing could be asked about the process at all
    ({"pid": None, "started": 5000.0 - jobs.START_S + 1}, False, None, False),   # it may still be starting
    ({"pid": None, "started": 5000.0 - jobs.START_S - 1}, False, None, True),
])
def test_what_counts_as_lost(change, alive, began, lost):
    assert jobs.is_lost({**ROW, **change}, now=5000.0, alive=lambda _p: alive, started_at=lambda _p: began,
                        group_alive=lambda _p: False) is lost


@pytest.mark.parametrize("group, booted, lost", [
    (True, 500.0, False),       # the command goes on without its supervisor
    (None, 500.0, False),       # nothing could be asked about the group
    (False, 500.0, True),
    (True, 2000.0, True),       # the machine started again since, so the group is another program's
    (True, None, False),
])
def test_a_supervisor_that_is_gone_leaves_the_question_to_its_group(group, booted, lost):
    assert jobs.is_lost(ROW, now=5000.0, alive=lambda _p: False, started_at={1: booted}.get,
                        group_alive=lambda _p: group) is lost


def test_a_young_job_is_not_asked_about_when_old_ones_are_swept(monkeypatch):
    now = time.time()
    jobs.remember(["young"], "/tmp/l", now=now - 86400)
    jobs.remember(["old"], "/tmp/l", now=now - (jobs.KEEP_DAYS + 1) * 86400)
    asked = []
    monkeypatch.setattr(jobs, "is_lost", lambda r, **_k: asked.append(r["argv"]) or True)
    assert jobs.sweep(now=now) == 1 and asked == [["old"]]


def test_the_start_of_a_real_process_is_read():
    assert abs(jobs._started_at(os.getpid()) - time.time()) < 86400


def test_the_file_is_the_users_own_and_a_failure_to_write_it_never_stops_a_job(tmp_path, monkeypatch):
    path = jobs.remember(["a"], str(tmp_path / "l"))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the folder should be")
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(blocked))
    log = tmp_path / "log"
    detach.detach([sys.executable, "-c", "print('ran')"], str(log))
    assert _until(lambda: "detach end: exit 0" in log.read_text())
    assert jobs.pending() == []


def test_a_broken_file_is_left_out_and_an_old_lost_job_is_swept():
    os.makedirs(jobs.folder())
    with open(os.path.join(jobs.folder(), "broken.json"), "w") as f:
        f.write("{")
    now = time.time()
    old = jobs.remember(["old"], "/tmp/l", now=now - (jobs.KEEP_DAYS + 1) * 86400)
    new = jobs.remember(["new"], "/tmp/l", now=now - (jobs.KEEP_DAYS - 1) * 86400)
    assert {tuple(r["argv"]) for r in jobs.lost()} == {("old",), ("new",)}
    assert jobs.sweep() == 1
    assert not os.path.exists(old) and os.path.exists(new)


def test_forget_takes_a_name_and_no_path(tmp_path):
    outside = tmp_path / "state" / "other.json"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("{}")
    assert jobs.forget("../other") is False and outside.exists()
