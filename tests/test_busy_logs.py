"""The busy-logs hook: a second look at the log of a running job is stopped, and nothing else is."""
import io
import json
import os
import subprocess
import time

import pytest

from claude_ops import jobs, proclist
from claude_ops.hooks import busy_logs as bl

T = 1_700_000_000.0


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A state folder of its own, one log with one job that runs (as far as the stand-in says)."""
    monkeypatch.setenv("CLAUDE_OPS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(jobs, "is_lost", lambda row, **how: row.get("pid") == 0)
    (tmp_path / "build.log").write_text("working\n")
    (tmp_path / "other.log").write_text("x\n")
    job(tmp_path, "a", T - 60, 111)
    return tmp_path


def job(place, name, started, pid, argv=("make", "all"), log="build.log"):
    os.makedirs(jobs.folder(), exist_ok=True)
    with open(os.path.join(jobs.folder(), f"{name}.json"), "w") as f:
        json.dump({"argv": list(argv), "log": str(place / log), "started": started, "pid": pid}, f)


def call(place, command="tail -5 build.log", session="s1", tool="Bash"):
    given = {"file_path": str(place / "build.log")} if tool == "Read" else {"command": command}
    return {"tool_name": tool, "tool_input": given, "cwd": str(place), "session_id": session}


def twice(place, wake="true", later=60, **how):
    assert bl.check(call(place, **how), wake, now=T) == (0, "")
    return bl.check(call(place, **how), wake, now=T + later)


def test_the_second_read_is_refused_with_a_wake(place):
    code, words = twice(place)
    assert code == 2 and words.startswith("Blocked: make has run since ") and "\n" not in words
    assert "A wake waits" in words and "10 minutes" in words and "earlier run" not in words
    assert words.endswith(" The same call may be sent again when you need it now.")
    assert bl.check(call(place), "true", now=T + 600) == (0, "")          # a refusal did not count as a read


def test_the_refusal_comes_once_and_the_call_sent_again_passes(place):
    assert twice(place)[0] == 2                                           # refused at T + 60
    assert bl.check(call(place), "true", now=T + 61) == (0, "")           # the same call sent again
    assert bl.check(call(place, command="cat build.log"), "true", now=T + 400) == (0, "")
    assert bl.check(call(place), "true", now=T + 659) == (0, "")          # still within ten minutes of the refusal
    assert bl.check(call(place), "true", now=T + 661)[0] == 2             # a new ten minutes, a new refusal
    assert bl.check(call(place, session="s2"), "true", now=T + 662) == (0, "")


def test_the_wake_check_knows_the_session(place, monkeypatch):
    asked = []

    def run(argv, **how):
        asked.append((argv, (how.get("env") or {}).get("CLAUDE_OPS_SESSION_ID")))
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(bl.subprocess, "run", run)
    twice(place, "waker", session="s7")
    assert asked == [(["waker", str(place / "build.log")], "s7")]


def test_each_refusal_and_each_call_sent_again_is_counted(place, capsys):
    job(place, "a", T - 60, 111, ["python3", "/w/run.py", "--key", "s3cret"])
    assert twice(place)[0] == 2
    assert bl.check(call(place), "true", now=T + 70) == (0, "")
    assert bl.check(call(place), "true", now=T + 80) == (0, "")
    with open(bl.COUNT()) as f:
        text = f.read()
    rows = [json.loads(line) for line in text.splitlines()]
    assert [(r["kind"], r["program"]) for r in rows] == [("refused", "run.py"), ("sent again", "run.py"),
        ("sent again", "run.py")]
    assert all(set(r) == {"at", "kind", "program"} for r in rows)
    assert "s3cret" not in text and "build.log" not in text and "tail" not in text
    assert os.stat(bl.COUNT()).st_mode & 0o777 == 0o600
    assert bl.main(["--count"]) == 0 and capsys.readouterr().out == "refused 1\nsent again 2\n"
    assert bl.count("2999-01-01T00:00:00Z") == {"refused": 0, "sent again": 0}
    assert bl.count("2000-01-01T00:00:00") == {"refused": 1, "sent again": 2}


@pytest.mark.parametrize("wake", [None, "false", "", "/no/such/program", "'unfinished"])
def test_without_a_wake_it_passes_with_the_facts(place, wake):
    code, words = twice(place, wake)
    assert code == 0 and "make has run since" in words
    if wake is None:
        assert "--wake-check" in words
    else:                                       # the session cannot change the hook's settings, so it is not told to
        assert "--wake-check" not in words and "No wake waits for it" in words and "told when the job ends" in words


def test_after_ten_minutes_and_in_another_session_it_passes(place):
    assert twice(place, later=601) == (0, "")
    assert bl.check(call(place, session="s2"), "true", now=T + 602) == (0, "")


def test_a_new_job_in_the_same_log_begins_anew_and_knows_the_earlier_length(place):
    assert bl.check(call(place), "true", now=T) == (0, "")
    os.unlink(os.path.join(jobs.folder(), "a.json"))
    end = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(T + 240))
    (place / "build.log").write_text(f"detach end: exit 0 at {end} (pid 111)\nworking\n")
    job(place, "b", T + 300, 222)
    assert bl.check(call(place), "true", now=T + 310) == (0, "")
    code, words = bl.check(call(place), "true", now=T + 320)
    assert code == 2 and "took 5 minutes" in words                       # from T - 60 to T + 240


def test_an_old_end_line_does_not_end_a_running_job(place):
    (place / "build.log").write_text("detach end: exit 0 at 2020-01-01T00:00:00+0000 (pid 5)\nworking\n")
    code, words = twice(place)
    assert code == 2 and "earlier run" not in words


def test_a_lost_job_and_a_log_of_no_job_pass(place):
    job(place, "a", T - 60, 0)
    assert twice(place) == (0, "")
    assert twice(place, command="tail other.log") == (0, "")


@pytest.mark.parametrize("command", [
    "tail build.log", "cat build.log | grep -n working | head -3", "grep -c -e x build.log", "grep -nm 1 x build.log",
    "sed -n '$p' build.log", "wc -l < build.log", "ls -l build.log", "stat -f %z build.log",
    "tail -n 5 ~/build.log 2>/dev/null",
    "head -c100 ./build.log; tail build.log"])
def test_a_line_that_only_reads_the_log_is_judged(place, command):
    assert twice(place, command=command)[0] == 2


@pytest.mark.parametrize("command", [
    "tail build.log > copy.txt", "tail build.log | tee copy.txt", "tail build.log other.log", 'tail -5 "$LOG"',
    "tail -5 $LOG", "tail build.*", "cat $(ls build.log)", "tail build.log && make", "cd . && tail build.log",
    "sed -i s/a/b/ build.log", "sed -n 'w copy.txt' build.log", "tail build.log; ls",
    "grep -r working", "echo build.log", "tail build.log 2>err.txt", "tail build.log 2>> err.txt"])
def test_a_line_that_does_more_or_cannot_be_read_passes(place, command):
    assert twice(place, command=command) == (0, "")


def test_the_read_tool_is_judged(place):
    assert twice(place, tool="Read")[0] == 2
    assert bl.only_read({"tool_name": "Write", "tool_input": {"file_path": "/a"}}) == []


@pytest.mark.parametrize("argv, name", [
    (["/usr/bin/make", "KEY=s3cret"], "make"), (["python3", "-u", "/w/run.py", "--key", "s3cret"], "run.py"),
    (["env", "TOKEN=s3cret", "bash", "-eu", "-o", "pipefail", "/w/go.sh", "s3cret"], "go.sh"),
    (["env", "-u", "s3cret", "sleep", "9"], "sleep"), (["bash", "-lc", "curl s3cret"], "bash"),
    (["python3", "-c", "print('s3cret')"], "python3"), (["python3.14", "-m", "pytest", "-k", "s3cret"], "pytest"),
    (["env", "-S", "curl s3cret"], "env"), (["sh", "a key=s3cret"], "a program")])
def test_only_the_name_of_the_program_is_said(place, argv, name):
    job(place, "a", T - 60, 111, argv)
    words = twice(place)[1]
    assert words.startswith(f"Blocked: {name} has run") and "s3cret" not in words


def test_a_broken_memory_counts_as_empty_and_old_files_go(place):
    memory = bl._memory("s1")
    os.makedirs(os.path.dirname(memory))
    for name, text in ((memory, "{broken"), (bl._memory("old"), "{}")):
        with open(name, "w") as f:
            f.write(text)
    os.utime(bl._memory("old"), (T - 90000, T - 90000))
    assert twice(place)[0] == 2
    assert not os.path.exists(bl._memory("old"))


def test_a_wake_check_that_hangs_means_no_wake(place, monkeypatch):
    asked = []

    def hang(argv, **how):
        asked.append((argv, how["timeout"]))
        raise subprocess.TimeoutExpired(argv, how["timeout"])

    monkeypatch.setattr(bl.subprocess, "run", hang)
    code, words = twice(place, "waker --for")
    assert code == 0 and "No wake waits for it" in words
    assert asked == [(["waker", "--for", str(place / "build.log")], 5.0)]


def test_main_refuses_on_stderr_and_notes_on_stdout(place, monkeypatch, capsys):
    def run(*argv):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(place))))
        return bl.main(list(argv)), capsys.readouterr()

    assert run()[0] == 0
    rc, said = run()
    assert rc == 0 and "additionalContext" in said.out and said.err == ""
    rc, said = run("--wake-check", "true")
    assert rc == 2 and said.err.startswith("Blocked:") and said.out == ""
    monkeypatch.setattr(bl, "check", lambda *a: 1 / 0)
    assert run()[0] == 0


def test_with_no_job_it_is_quick_and_looks_at_no_process(place, monkeypatch, capsys):
    os.unlink(os.path.join(jobs.folder(), "a.json"))
    looked = []
    watched = [(jobs, "is_lost"), (proclist, "alive"), (proclist, "one"), (proclist, "listing"), (subprocess, "Popen")]
    for owner, name in watched:
        monkeypatch.setattr(owner, name, lambda *a, **k: looked.append(1))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call(place))))
    began = time.perf_counter()
    assert bl.main(["--wake-check", "true"]) == 0
    assert time.perf_counter() - began < 0.3 and looked == []
