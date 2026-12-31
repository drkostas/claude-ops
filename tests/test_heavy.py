"""The heavy-job queue: the turn across chats, the gate, the memory cap, holds for CI jobs, and the
clearing of what died. Every run uses its own state folder and stand-in machine readings."""
import importlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import claude_ops
from claude_ops.stand_in import stand_in
from claude_ops import waiting

ROOMY = "20 2 50"          # free GB, swap GB, disk %: a machine with room
#: the package under test, for the child processes: an installed claude-ops elsewhere must not answer
SRC = str(Path(claude_ops.__file__).resolve().parents[1])



# records below are written hours back for processes the test has just started; a job's process starts
# before its record, so these tests read every process as started at the epoch (same_job)
PROCESSES_STARTED = "0"

def test_a_slot_given_back_while_it_is_looked_at_is_no_error(monkeypatch, tmp_path):
    """clear_stale finds the slot's folder, then reads its age. A holder that gives the slot back in
    between (its record goes first, then the folder) used to end the waiter that looked with
    FileNotFoundError, so that waiter's job never ran."""
    from claude_ops import heavy as h
    slot = tmp_path / "slot"
    slot.mkdir()
    monkeypatch.setattr(h, "SLOT", slot)

    def given_back():
        shutil.rmtree(slot)          # the release, between the look at the folder and the look at its age
        return None
    monkeypatch.setattr(h, "holder", given_back)
    h.clear_stale()
    assert not slot.exists()


def test_a_job_that_queues_itself_is_refused_before_it_waits(tmp_path):
    """A job that ran a test runner which waits in a queue of its own held the slot while it waited there, past
    its turn, and every heavy job behind it waited too. With HEAVY_SELF_QUEUED, a command that names such a
    program, as a word, in an inline script or in a script it runs, is refused before it waits."""
    state = tmp_path / "heavy"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "HEAVY_DIR": str(state), "HEAVY_FAKE_MACHINE": "50 0 50", "PYTHONPATH": SRC,
           "HEAVY_SELF_QUEUED": "queue_me.sh, other_runner"}
    ran = tmp_path / "ran"
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text(f"#!/bin/bash\n# runs the changed suites\nbash ./queue_me.sh --changed\ntouch {ran}\n")
    near = tmp_path / "near.sh"
    near.write_text(f"#!/bin/bash\n# my-queue_me.sh and queue_me.sh.bak are other programs\ntouch {ran}\n")
    plain = tmp_path / "plain.sh"
    plain.write_text(f"#!/bin/bash\ntouch {ran}\n")
    commented = tmp_path / "commented.sh"
    commented.write_text(f"#!/bin/bash\n# this wraps queue_me.sh, some day\n  # and other_runner too\ntouch {ran}\n")

    def heavy(*cmd, **extra):
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "job", "--", *cmd],
                           capture_output=True, text=True, timeout=60, env={**env, **extra})
        return r.returncode, r.stdout + r.stderr

    rc, out = heavy("bash", str(wrapper))
    assert rc == 2 and "REFUSED job: it runs queue_me.sh" in out and "run it with claude-ops detach" in out, out
    assert not ran.exists() and not (state / "slot").exists(), f"nothing ran and no slot was taken: {out}"
    rc, out = heavy(str(tmp_path / "other_runner"), "--all")
    assert rc == 2 and "it runs other_runner" in out, f"the program itself, by its path: {out}"
    rc, out = heavy("bash", "-c", "cd /tmp && other_runner --all")
    assert rc == 2 and "it runs other_runner" in out, f"and inside an inline script: {out}"
    rc, out = heavy("bash", str(near))
    assert rc == 0 and ran.exists(), f"a name inside a longer one is another program: {out}"
    ran.unlink()
    rc, out = heavy("bash", str(commented))
    assert rc == 0 and ran.exists(), f"a script that names one only in a comment runs: {out}"
    ran.unlink()
    rc, out = heavy("bash", str(plain))
    assert rc == 0 and ran.exists(), f"a script that names none of them runs: {out}"
    ran.unlink()
    data = tmp_path / "messages.json"
    data.write_text('[{"text": "please run queue_me.sh again"}]')
    rc, out = heavy("bash", str(plain), str(data))
    assert rc == 0 and ran.exists(), f"a data file that names one is only read, so the job runs: {out}"
    ran.unlink()
    bare = tmp_path / "bare"
    bare.write_text("bash ./queue_me.sh\n")
    rc, out = heavy("bash", "-e", str(bare))
    assert rc == 2 and "it runs queue_me.sh" in out, f"a script with no #! and no ending, run by a shell: {out}"
    rc, out = heavy("bash", str(wrapper), HEAVY_SELF_QUEUED="")
    assert rc == 0 and ran.exists(), f"without HEAVY_SELF_QUEUED nothing is refused: {out}"
    ran.unlink()
    # a job inside another heavy job takes no slot, so it may run one
    (state / "slot").mkdir(parents=True, exist_ok=True)
    (state / "slot" / "who.json").write_text(json.dumps(
        {"chat": "o-chat", "what": "outer", "pid": os.getpid(), "since": "03:21", "at": time.time()}))
    rc, out = heavy("bash", str(wrapper), HEAVY_HELD=str(os.getpid()))
    assert rc == 0 and ran.exists() and "REFUSED" not in out, f"inside a holder it runs: {out}"


def test_a_held_job_says_a_new_waiting_line_only_when_the_kinds_of_reason_change(monkeypatch, tmp_path):
    """The gate's words carry figures that move on almost every poll, and a job the gate held for
    hours printed a waiting line each time one moved. A held job now says a line when a kind of reason
    comes or goes, and the turn's words (who holds the slot) once while they stay the same."""
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        monkeypatch.delenv(k)
    for k, v in {"HEAVY_DIR": str(tmp_path), "HEAVY_MIN_FREE_GB": "6", "HEAVY_MAX_SWAP_GB": "14",
                 "HEAVY_SWAP_DISK_FACTOR": "3", "HEAVY_MIN_DISK_GB": "20",
                 "HEAVY_FAKE_CAUSE": "4242 bigapp 3G 2.5"}.items():   # its machine is a stand-in, so is the cause
        monkeypatch.setenv(k, v)
    sys.modules.pop("claude_ops.heavy", None)
    h = importlib.import_module("claude_ops.heavy")
    monkeypatch.setattr(h, "POLL", 0)
    said = []
    monkeypatch.setattr(h, "say", said.append)
    h.SLOT.mkdir(parents=True)
    (h.SLOT / "who.json").write_text(json.dumps(
        {"chat": "other", "what": "build", "pid": os.getpid(), "since": "00:00", "at": time.time()}))
    roomy = (20, 2, 50, 1, 500)
    readings = [roomy, roomy, roomy,              # the slot is held: one line for the three polls
                (5.9, 2, 50, 1, 500),              # the holder is gone and memory is short: a line
                (5.8, 2, 50, 1, 500),              # the same kind with other figures: no line
                (5.7, 2, 50, 1, 500),
                (5.6, 19, 50, 1, 50),              # swap comes too: a line
                (5.5, 19.2, 50, 1, 50),            # the same two kinds: no line
                (5.4, 2, 50, 1, 500),              # swap goes: a line
                roomy]                             # room, and the slot is free: it takes the slot
    calls = []

    def machine():
        calls.append(1)
        if len(calls) == 4:
            shutil.rmtree(h.SLOT)
        return readings[min(len(calls), len(readings)) - 1]
    monkeypatch.setattr(h, "machine", machine)

    assert h.wait_turn("t", "quiet", os.getpid())
    assert len(calls) == len(readings), f"it took the slot at the first reading with room ({len(calls)})"
    assert len(said) == 4, f"one line for each change of what holds it, not for each reading: {said}"
    assert "slot is held by other: build" in said[0]
    assert "5.9 GB of memory free" in said[1] and "swap" not in said[1]
    assert "5.7" not in " ".join(said) and "19.2" not in " ".join(said), \
        f"a figure moving under the same kinds says nothing: {said}"
    assert "5.6 GB of memory free" in said[2] and "swap at 19" in said[2]
    assert "5.4 GB of memory free" in said[3] and "swap" not in said[3]
    assert h.wait_key([("memory", "a"), ("swap", "b")], "") == h.wait_key([("swap", "c"), ("memory", "d")], "")
    assert h.wait_key([], "the slot is held by a: b") != h.wait_key([], "the slot is held by c: d")
    h.release(os.getpid())
    sys.modules.pop("claude_ops.heavy", None)


def waits_saying(job, log, words, most=90):
    """Wait until `log` holds `words`, which `job` writes as it waits, or until it ends. A machine that takes many
    seconds to start a program is slow and not wrong, so the test goes on at the words and never after a fixed time."""
    end = time.time() + most
    while time.time() < end and job.poll() is None:
        if log.exists() and words in log.read_text():
            return True
        time.sleep(0.05)
    return False


def test_a_waiter_beside_a_job_past_its_turn_counts_the_room_that_job_may_take_again(tmp_path):
    """A build past its turn that shrank between two steps let a second job in, then grew back, and both
    crawled on swap. A waiter beside it counts the room it may take again (its sampled peak less what it
    uses now) as memory that is not free."""
    state = tmp_path / "heavy"
    holder = subprocess.Popen(["sleep", "900"])
    try:
        (state / "slot").mkdir(parents=True)
        (state / "slot" / "who.json").write_text(json.dumps(
            {"chat": "s-chat", "what": "big build", "pid": holder.pid, "since": "03:21", "at": time.time() - 7200}))
        (state / "taking").mkdir()
        sample = state / "taking" / f"{holder.pid}.json"
        sample.write_text(json.dumps({"now_gb": 2.0, "peak_gb": 9.0, "at": time.time()}))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
               "HEAVY_DIR": str(state), "HEAVY_FAKE_MACHINE": "10 0 50", "HEAVY_POLL": "0.2", "PYTHONPATH": SRC,
               "HEAVY_LOG": str(tmp_path / "heavy.log"), "HEAVY_FAKE_STARTED": PROCESSES_STARTED}
        waiter = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "second", "--", "echo", "ran"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        assert waits_saying(waiter, tmp_path / "heavy.log", "waiting, only 3 GB of memory free"), (
            "with 10 GB free and 7 GB the build may take again, the second job waits")
        sample.write_text(json.dumps({"now_gb": 8.5, "peak_gb": 9.0, "at": time.time()}))
        out = waiter.communicate(timeout=120)[0]
        assert ("waiting, only 3 GB of memory free once s-chat: big build, past its turn, takes back the 7 GB "
                "under its peak of 9 GB (needs 6)") in out, out
        assert waiter.returncode == 0 and "ran" in out and "past its turn" in out, out
        # ⭐ the same line is in HEAVY_LOG, with the waiter's pid, so a reader of one file sees every job's take-back
        logged = (tmp_path / "heavy.log").read_text().splitlines()
        assert any(f"pid={waiter.pid} waiting, only 3 GB of memory free once s-chat: big build, past its turn, "
                   "takes back the 7 GB" in ln for ln in logged), logged
        # without a sample (a job from before samples were written) it starts beside it as before
        sample.unlink()
        (state / "slot").mkdir(exist_ok=True)
        (state / "slot" / "who.json").write_text(json.dumps(
            {"chat": "s-chat", "what": "big build", "pid": holder.pid, "since": "03:21", "at": time.time() - 7200}))
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "third", "--", "echo", "ran3"],
                           capture_output=True, text=True, timeout=30, env=env)
        assert r.returncode == 0 and "ran3" in r.stdout + r.stderr and "takes back" not in r.stdout + r.stderr
    finally:
        holder.kill()
        holder.wait()


def test_a_job_that_gave_the_slot_up_still_counts_for_the_next_waiter(tmp_path):
    """Once a waiter takes over, the job past its turn moves to past/<pid>.json and the slot's holder is within its
    turn. A third waiter still counts what the job in past/ may take again, and every such job together."""
    state = tmp_path / "heavy"
    old, new, other = (subprocess.Popen(["sleep", "900"]) for _ in range(3))
    try:
        (state / "slot").mkdir(parents=True)
        (state / "slot" / "who.json").write_text(json.dumps(
            {"chat": "n-chat", "what": "newer job", "pid": new.pid, "since": "05:21", "at": time.time() - 60}))
        (state / "past").mkdir()
        (state / "past" / f"{old.pid}.json").write_text(json.dumps(
            {"chat": "s-chat", "what": "big build", "pid": old.pid, "since": "03:21", "at": time.time() - 7200}))
        (state / "taking").mkdir()
        sample = state / "taking" / f"{old.pid}.json"
        sample.write_text(json.dumps({"now_gb": 2.0, "peak_gb": 9.0, "at": time.time()}))
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
               "HEAVY_DIR": str(state), "HEAVY_FAKE_MACHINE": "10 0 50", "HEAVY_POLL": "0.2", "PYTHONPATH": SRC,
               "HEAVY_TURN_MIN": "60", "HEAVY_FAKE_STARTED": PROCESSES_STARTED,
               "HEAVY_LOG": str(tmp_path / "heavy.log")}
        os.environ["HEAVY_DIR"] = str(state)   # the words for two jobs, read in this process, with this folder
        os.environ["HEAVY_FAKE_STARTED"] = PROCESSES_STARTED
        sys.modules.pop("claude_ops.heavy", None)
        h = importlib.import_module("claude_ops.heavy")
        (state / "past" / f"{other.pid}.json").write_text(json.dumps(
            {"chat": "o-chat", "what": "other build", "pid": other.pid, "since": "04:00", "at": time.time() - 5000}))
        (state / "taking" / f"{other.pid}.json").write_text(json.dumps({"now_gb": 3.0, "peak_gb": 4.0, "at": time.time()}))
        back, words = h.taking_back(h.holder())
        assert back == 8.0 and words == ("2 jobs past their turn take back 8 GB, the most s-chat: big build with 7 GB "
                                         "under its peak of 9 GB"), (back, words)
        (state / "past" / f"{other.pid}.json").unlink()
        (state / "taking" / f"{other.pid}.json").unlink()
        # the newer job holds the slot within its turn, so the waiter waits for the slot; once it is gone, the
        # waiter would take it, and the job in past/ still counts
        new.kill(); new.wait()
        waiter = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "third", "--", "echo", "ran"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        assert waits_saying(waiter, tmp_path / "heavy.log", "only 3 GB of memory free"), (
            "with 10 GB free and 7 GB the job in past/ may take again, the third job waits")
        sample.write_text(json.dumps({"now_gb": 9.0, "peak_gb": 9.0, "at": time.time()}))
        out = waiter.communicate(timeout=120)[0]
        assert ("only 3 GB of memory free once s-chat: big build, past its turn, takes back the 7 GB under its "
                "peak of 9 GB (needs 6)") in out, out
        assert waiter.returncode == 0 and "ran" in out, out
    finally:
        os.environ.pop("HEAVY_DIR", None)
        os.environ.pop("HEAVY_FAKE_STARTED", None)
        sys.modules.pop("claude_ops.heavy", None)   # the tests after import it again with their own folder
        for p in (old, new, other):
            p.kill()
            p.wait()


def test_a_running_job_writes_its_sample_and_takes_it_away(tmp_path):
    """What a waiter reads: the job's memory now and its peak so far, while it runs, and nothing after."""
    state = tmp_path / "heavy"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "HEAVY_DIR": str(state), "HEAVY_FAKE_MACHINE": ROOMY, "HEAVY_POLL": "0.2", "HEAVY_CHECK": "0.2",
           "PYTHONPATH": SRC}
    job = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "sampled", "--", "sleep", "3"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    def sample():
        files = list((state / "taking").glob("*.json")) if (state / "taking").is_dir() else []
        return json.loads(files[0].read_text()) if files else None
    # the job keeps its sample for its 3 s, so the wait also ends when the job does
    seen = waiting.until(lambda: sample() or (job.poll() is not None and "ended"), most=30)
    seen = seen if isinstance(seen, dict) else None
    job.communicate(timeout=30)
    assert seen is not None and {"now_gb", "peak_gb", "at"} <= set(seen) and seen["peak_gb"] >= seen["now_gb"], seen
    assert not list((state / "taking").glob("*.json")), "and the sample goes when the job ends"
    # one left by a job killed before it could remove it goes at the next look
    dead = subprocess.Popen(["true"])
    dead.wait()
    (state / "taking" / f"{dead.pid}.json").write_text(json.dumps({"now_gb": 1, "peak_gb": 5, "at": 0}))
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "after", "--", "true"],
                       capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0 and not (state / "taking" / f"{dead.pid}.json").exists()


def _fresh(monkeypatch, tmp_path, **extra):
    """claude_ops.heavy imported again with its own state folder and these settings, and nothing else of
    HEAVY_* from the caller's environment."""
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        monkeypatch.delenv(k)
    for k, v in {"HEAVY_DIR": str(tmp_path / "heavy"), "HEAVY_POLL": "0.2", **extra}.items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("claude_ops.heavy", None)
    return importlib.import_module("claude_ops.heavy")


def test_a_declared_need_is_held_between_its_floor_and_the_cap_and_the_gate_asks_it(monkeypatch, tmp_path):
    """A job that knows its size says so, and the gate asks that much free memory instead of
    HEAVY_MIN_FREE_GB. A need below the floor or over the cap is held to them, and one that is not a number
    is said and left out."""
    h = _fresh(monkeypatch, tmp_path, HEAVY_MIN_FREE_GB="6", HEAVY_MAX_GB="8")
    said = []
    monkeypatch.setattr(h, "say", said.append)
    assert h.declared_need() == (None, None) and h.gate_gb("sheet render", None) == 6
    assert h.declared_need("1.5") == (1.5, ("--need-gb", "--need-gb 1.5"))
    monkeypatch.setenv("HEAVY_NEED_GB", "2")
    assert h.declared_need() == (2.0, ("HEAVY_NEED_GB", "HEAVY_NEED_GB=2"))
    assert h.declared_need("1") == (1.0, ("--need-gb", "--need-gb 1")), "--need-gb is read before HEAVY_NEED_GB"
    assert not said
    assert h.declared_need("0.1")[0] == 0.5 and "held to 0.5 GB" in said[-1]
    assert h.declared_need("20")[0] == 8 and "8 GB memory cap" in said[-1]
    for bad in ("lots", "nan", "inf"):
        assert h.declared_need(bad) == (None, None) and "is not a number of GB" in said[-1], bad
    tight = (4.4, 0, 50, 1, 500)
    assert h.reasons(tight) == [("memory", "only 4.4 GB of memory free (needs 6)")]
    assert h.reasons(tight, h.gate_gb("sheet render", 1.5)) == [], "a job that needs 1.5 GB has room in 4.4"
    assert h.reasons(tight, 5) == [("memory", "only 4.4 GB of memory free (needs 5)")]
    note = h.held_note("only 0.4 GB of memory free (needs 1)", {"memory"}, 61, 0.9, 1.0,
                       ("--need-gb", "--need-gb 1"))
    assert ("That is this job's own limit (--need-gb 1)" in note and "short of the 1 GB it asks for" in note
            and "Lower --need-gb to what the job needs" in note), note
    assert "would have started" not in note, "a job that declared its need has nothing left to declare"
    assert "--need-gb <GB>" not in note, "a job that declared its need is not told to declare one"
    monkeypatch.setenv("HEAVY_MIN_FREE_GB", "16")
    note = h.held_note("only 9 GB of memory free (needs 16)", {"memory"}, 61, 9, 16, None)
    assert "That is this job's own limit (HEAVY_MIN_FREE_GB=16)" in note and "HEAVY_NEED_GB" not in note, note
    monkeypatch.delenv("HEAVY_MIN_FREE_GB")
    note = h.held_note("only 5.2 GB of memory free (needs 6)", {"memory"}, 61, 5.8, 6.0, None)
    assert note.endswith(". It starts when the machine has more free memory, or stop the job. A job that needs less "
                         "memory can say so with --need-gb <GB> or HEAVY_NEED_GB, and then waits only until that much "
                         "is free"), note
    note = h.held_note("only 5.2 GB of memory free (needs 6)", {"memory"}, 61, 5.8, 6.0, None, "", 0.05)
    assert note.endswith("and then waits only until that much is free (its last run under this name that exited 0 "
                         "peaked at 0.05 GB)"), note
    note = h.held_note("swap 19 GB used", {"swap"}, 61, 20, None, None)
    assert "--need-gb" not in note, "and a job the machine's disk holds is told nothing about memory"


def test_the_ceiling_of_a_wait_says_the_gap_and_never_that_waiting_is_hopeless(monkeypatch, tmp_path):
    """A gate that has held a job keeps the most memory it saw free, and the words say how far that got
    from what the job asks, how long it has been that way, and the whole number of GB a job could ask for
    instead and start at once.

    ⛔ They never say that waiting cannot help, and the absence is asserted here on purpose. Measured over
    nine days of one busy machine's gate log, of the eight waits that reached the hour note every ceiling
    was 0.1 to 0.6 GB short of the ask and five of the eight ran anyway, three within 46 minutes, so a
    line telling a job to give up would have been wrong five times out of eight. The gap is true of every
    case and needs no stretch of time chosen for it.
    """
    h = _fresh(monkeypatch, tmp_path, HEAVY_MIN_FREE_GB="6")
    said = h.ceiling_words(5.7, 6, 60)
    assert "in that time was 5.7 GB, 0.3 GB short of the 6 GB it asks for" in said, said
    assert "which it has not reached in 1 h 0 min" in said, said
    assert "a job that asked for 5 GB would have started" in said, said
    assert "free and reclaimable, which is what this gate counts" in said, \
        "the words name which measure of free they are, so a reader meeting another one knows they differ"
    for claim in ("hopeless", "give up", "cannot", "will not", "pointless", "no use"):
        assert claim not in said, f"⛔ the words must not tell a job to stop waiting ({claim!r} in {said!r})"

    # a ceiling under one whole GB leaves nothing honest to declare, and a job that already declared its
    # need has nothing left to declare either
    assert "would have started" not in h.ceiling_words(0.9, 1.0, 61)
    assert "0.1 GB short of the 1 GB it asks for" in h.ceiling_words(0.9, 1.0, 61)
    assert "would have started" not in h.ceiling_words(5.7, 6, 60, can_declare=False)

    # ⭐ a ceiling that reached the ask says the other thing worth knowing: memory HAS been free in this
    # wait, so the gate can open again with nothing on the machine changing, and the job was held by
    # something else at the moment it looked
    reached = h.ceiling_words(10.6, 6, 70)
    assert "reached 10.6 GB, at or above the 6 GB it asks for" in reached, reached
    assert "the gate can open again with nothing changing" in reached, reached
    assert "short of" not in reached and "would have started" not in reached, reached


def test_last_peak_is_the_newest_run_of_that_name_that_exited_0(monkeypatch, tmp_path):
    """A job held for memory with no declared need is told the peak of the last run of its name that exited 0,
    so it can declare that much."""
    h = _fresh(monkeypatch, tmp_path)
    runs = [{"what": "merge", "rc": 0, "peak_gb": 0.05, "end": 100.0},
            {"what": "merge", "rc": 0, "peak_gb": 0.07, "end": 200.0},
            {"what": "merge", "rc": 1, "peak_gb": 0.01, "end": 300.0},
            {"what": "merge", "rc": 0, "peak_gb": 0, "end": 400.0},
            {"what": "build", "rc": 0, "peak_gb": 5.0, "end": 500.0}]
    assert h.last_peak("merge", runs) == 0.07, "a failed run and a run with no peak read are left out"
    assert h.last_peak("build", runs) == 5.0
    assert h.last_peak("never ran", runs) is None
    assert h.last_peak("merge", [{"what": "merge", "rc": "x", "peak_gb": 1, "end": 1.0}]) is None
    assert h.need_words() == h.NEED_HINT and h.need_words(0.07).endswith("peaked at 0.07 GB)")


def test_a_peak_over_the_declared_need_is_said_and_the_next_run_of_that_name_waits_for_it(monkeypatch, tmp_path):
    """A declaration is not trusted blindly. A run that peaks more than a quarter over its need says so in one
    line, and the next run of that job name asks the larger of its need and that peak, never more than the
    cap. A run that stays within its need again drops the kept peak."""
    h = _fresh(monkeypatch, tmp_path, HEAVY_MIN_FREE_GB="6", HEAVY_MAX_GB="8")
    said = []
    monkeypatch.setattr(h, "say", said.append)
    assert h.judge_need("c", "bench parts", None, 3.0) is None and not h.PEAKS.exists(), "no need, no judgement"
    assert h.judge_need("c", "bench parts", 1.0, 1.25) is None and h.gate_gb("bench parts", 1.0) == 1.0, \
        "a quarter over is still within"
    line = h.judge_need("c", "bench parts", 1.0, 1.4)
    assert line == ("bench parts took 1.4 GB, more than a quarter over the 1 GB it declares, so its next run waits "
                    "for 1.4 GB free. Declare what it takes, or make it use less.") and said[-1] == line, line
    assert h.kept_peak("bench parts") == 1.4 and h.gate_gb("bench parts", 1.0) == 1.4
    assert h.gate_gb("bench parts", 2.0) == 2.0, "a need larger than the kept peak is asked as it is"
    assert h.gate_gb("bench sheets", 1.0) == 1.0, "a peak is kept per job name"
    assert h.judge_need("c", "bench parts", 1.0, 0.9) is None and h.kept_peak("bench parts") == 0
    assert "within the 1 GB it declares, so its next run asks 1 GB again" in said[-1]
    h.judge_need("c", "bench parts", 1.0, 20.0)
    assert h.gate_gb("bench parts", 1.0) == 8, "never more than the memory cap"


def test_a_job_that_declares_its_need_starts_where_an_undeclared_one_waits(tmp_path):
    """With 4.4 GB free an undeclared job waits for 6, and the same job declaring 1 GB runs at once, by
    --need-gb or by HEAVY_NEED_GB. What it declared is kept with what it took, and a waiter's ask shows in
    status."""
    state = tmp_path / "heavy"
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "HEAVY_DIR": str(state), "HEAVY_FAKE_MACHINE": "4.4 0 50", "HEAVY_POLL": "0.2", "PYTHONPATH": SRC}

    def heavy(*args, **extra):
        return subprocess.run([sys.executable, "-m", "claude_ops.heavy", *args], capture_output=True,
                              text=True, timeout=60, env={**env, **extra})

    said = tmp_path / "undeclared.log"
    with said.open("w") as log:
        undeclared = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "small part", "--",
                                       "echo", "ran"], stdout=log, stderr=subprocess.STDOUT, env=env)
    try:
        # it has read the machine once it says why it waits, which a loaded machine reaches late
        waiting.until(lambda: "GB of memory free" in said.read_text() or undeclared.poll() is not None, most=60)
        assert undeclared.poll() is None, "an undeclared job waits for 6 GB with 4.4 free"
    finally:
        undeclared.terminate()
        undeclared.wait(timeout=30)
    assert "only 4.4 GB of memory free (needs 6)" in said.read_text(), said.read_text()
    r = heavy("t-chat", "small part", "--need-gb", "1", "--", "echo", "ran-declared")
    assert r.returncode == 0 and "ran-declared" in r.stdout and "declared need 1 GB" in r.stderr, r.stdout + r.stderr
    r = heavy("t-chat", "small part", "--", "echo", "ran-by-env", HEAVY_NEED_GB="1")
    assert r.returncode == 0 and "ran-by-env" in r.stdout, r.stdout + r.stderr
    done = [json.loads(f.read_text()) for f in (state / "done").glob("*.json")]
    assert sorted(d["need_gb"] for d in done) == [1.0, 1.0], done
    r = heavy("t-chat", "odd need", "--need-gb", "-", "--", "echo", "x", HEAVY_FAKE_MACHINE="20 0 50")
    assert r.returncode == 0 and "is not a number of GB" in r.stderr, "a need that is no number runs as undeclared"
    waiter = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "small part", "--need-gb", "1",
                               "--", "echo", "ran"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env={**env, "HEAVY_FAKE_MACHINE": "0.8 0 50"})
    try:
        def status():
            st = heavy("status", HEAVY_FAKE_MACHINE="0.8 0 50").stdout
            return st if "asks 1 GB free" in st and "(needs 1)" in st else ""    # the ticket first, then its gate's words
        st = waiting.until(status, most=30) or heavy("status", HEAVY_FAKE_MACHINE="0.8 0 50").stdout
        assert "t-chat: small part" in st and "asks 1 GB free" in st and "(needs 1)" in st, st
    finally:
        waiter.terminate()
        waiter.communicate(timeout=30)


def test_a_run_over_its_need_makes_the_next_run_wait_for_its_peak(monkeypatch, tmp_path):
    """The whole path in one process: a run that declares 1 GB and peaks at 1.4 GB says so and keeps the
    peak, the next run of that name waits for 1.4 GB, and a run within its need asks the need again. The
    sampled memory stands in for a real job's, so the figures are the test's own."""
    import signal
    h = _fresh(monkeypatch, tmp_path, HEAVY_FAKE_MACHINE="20 0 50", HEAVY_CHECK="0.1")
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    said = []
    monkeypatch.setattr(h, "say", said.append)
    peak = [1.4]
    monkeypatch.setattr(h, "group_memory", stand_in(h.group_memory, lambda pgid, seen=None: (peak[0], peak[0])))
    monkeypatch.setattr(h, "peak_of_children", lambda: peak[0])
    try:
        assert h.run("t-chat", "invented sheet job", ["sleep", "0.4"], need_gb="1") == 0
        assert any("invented sheet job took 1.4 GB, more than a quarter over the 1 GB it declares" in x
                   for x in said), said
        assert h.gate_gb("invented sheet job", 1.0) == 1.4
        monkeypatch.setenv("HEAVY_FAKE_MACHINE", "1.2 0 50")
        note_log = tmp_path / "held.log"
        held = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "invented sheet job",
                                 "--need-gb", "1", "--", "echo", "ran"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                env={**os.environ, "PYTHONPATH": SRC, "HEAVY_LOG": str(note_log)})
        try:
            # it says two lines, its last run's peak and then the gate that holds it. A fixed 1.5 s ended it
            # between the two on a loaded machine, so the test waits for the second
            _Queue.said_until(note_log, lambda s: "(needs 1.4)" in s)
            assert held.poll() is None, "with 1.2 GB free the next run waits for the 1.4 GB its last run took"
        finally:
            held.terminate()
            out = held.communicate(timeout=30)[0]
        assert ("took 1.4 GB on its last run, over the 1 GB it declares, so it waits for 1.4 GB free" in out
                and "(needs 1.4)" in out), out
        monkeypatch.setenv("HEAVY_FAKE_MACHINE", "20 0 50")
        peak[0] = 0.9
        assert h.run("t-chat", "invented sheet job", ["true"], need_gb="1") == 0
        assert h.kept_peak("invented sheet job") == 0 and h.gate_gb("invented sheet job", 1.0) == 1.0
    finally:
        for s, f in handlers.items():
            signal.signal(s, f)
        sys.modules.pop("claude_ops.heavy", None)


class _Queue:
    """What the queue tests share: one state folder each, a job run through the queue, a waiter started in the
    background, the module loaded again under settings, and waits on a condition rather than on the clock. A
    fixed sleep is either too short on a loaded machine (the check reads red) or too long everywhere else."""

    def __init__(self, monkeypatch, state: Path):
        self.mp, self.state, self.failures, self.procs = monkeypatch, state, [], []

    def check(self, cond, msg):
        if not cond:
            self.failures.append(msg)

    def env(self, **extra):
        e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
             "HEAVY_DIR": str(self.state), "HEAVY_FAKE_MACHINE": ROOMY, "HEAVY_POLL": "0.2",
             "PYTHONPATH": SRC}
        e.update(extra)
        return e

    def heavy(self, *args, timeout=60, **extra):
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", *args], capture_output=True,
                           text=True, timeout=timeout, env=self.env(**extra))
        return r.returncode, r.stdout + r.stderr

    def start(self, *args, **extra):
        return self.spawn([sys.executable, "-m", "claude_ops.heavy", *args], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, env=self.env(**extra))

    def spawn(self, args, **kw):
        """A process the test starts, ended at the test's end if it is still running, so a check that fails
        part way leaves no worker or waiter behind it."""
        p = subprocess.Popen(args, **kw)
        self.procs.append(p)
        return p

    def module(self, **extra):
        """claude_ops.heavy loaded again under these settings. `from claude_ops import heavy` would
        hand back the package's attribute, the module an earlier import made, with its folders and
        limits from that time, so it is imported by name."""
        for k, v in {"HEAVY_DIR": str(self.state), **extra}.items():
            self.mp.setenv(k, v)
        sys.modules.pop("claude_ops.heavy", None)
        return importlib.import_module("claude_ops.heavy")

    @staticmethod
    def soon(cond, timeout=30.0):
        end = time.time() + timeout
        while time.time() < end and not cond():
            time.sleep(0.05)
        return cond()

    def waiting(self):
        return len(list((self.state / "queue").glob("*.json")))     # a job that took the slot has no ticket

    def status_until(self, cond, timeout=30.0, **extra):
        """status, read again until `cond` holds for it or `timeout` passes. A waiter writes its
        ticket at its first poll, which a loaded machine reaches later than a fixed sleep allowed."""
        end = time.time() + timeout
        while True:
            st = self.heavy("status", **extra)[1]
            if cond(st) or time.time() > end:
                return st
            time.sleep(0.2)

    @staticmethod
    def said_until(log, cond, timeout=30.0):
        """A waiter's HEAVY_LOG, read again until `cond` holds for it or `timeout` passes. say() flushes
        each line to the waiter's output before it writes the line to that log, so a line the log holds
        is in the output too. A fixed sleep after the moment the line was due read red on a loaded machine."""
        end = time.time() + timeout
        while True:
            try:
                text = log.read_text(encoding="utf-8")
            except OSError:
                text = ""
            if cond(text) or time.time() > end:
                return text
            time.sleep(0.2)


@pytest.fixture
def hq(monkeypatch, tmp_path):
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        monkeypatch.delenv(k)
    q = _Queue(monkeypatch, tmp_path)
    yield q
    for p in q.procs:
        if p.poll() is None:
            p.kill()
            p.wait()
    sys.modules.pop("claude_ops.heavy", None)     # the tests after import it again with their own folders


def test_a_job_runs_its_exit_code_comes_back_and_the_slot_is_free(hq):
    rc, out = hq.heavy("t", "small", "--", "bash", "-c", "echo hello-from-job; exit 3")
    hq.check(rc == 3 and "hello-from-job" in out, f"a job runs and its exit code comes back (rc={rc})")
    rc, out = hq.heavy("status")
    hq.check(rc == 0 and "slot: free" in out, "and the slot is free after it")
    rc, out = hq.heavy("nonsense")
    hq.check(rc == 2 and "usage" in out, "a call it cannot read says how to call it")
    assert not hq.failures, hq.failures


def test_a_finished_job_says_what_it_took_and_tells_its_chat(hq):
    STATE = hq.state
    rc, out = hq.heavy("t", "alloc", "--", sys.executable, "-c",
                       "b = bytearray(300_000_000); b[::4096] = b'x' * len(b[::4096]); print('allocated')")
    done = sorted((STATE / "done").glob("*.json"))
    rec = json.loads(done[-1].read_text()) if done else {}
    hq.check(rc == 0 and "alloc is done: exit 0, peak memory" in out and rec.get("what") == "alloc"
             and float(rec.get("peak_gb", 0)) >= 0.25 and rec.get("rc") == 0,
             f"⭐ a finished job says its peak memory, and done/<pid>.json keeps it: {out.strip()[-90:]!r} {rec}")
    told = STATE / "told.txt"
    fake = STATE / "later.sh"
    fake.write_text(f'printf "%s|" "$@" >> {told}; echo >> {told}\n')
    rc, out = hq.heavy("n-chat", "render", "--notify", "--", "bash", "-c", "echo first; echo the-last-line; exit 5",
                       HEAVY_NOTIFY=f"bash {fake}")
    said = told.read_text() if told.exists() else ""
    hq.check(rc == 5 and "the-last-line" in out
             and said.startswith("n-chat|From the heavy-job queue: render finished with exit 5")
             and "its last line: the-last-line" in said,
             f"--notify runs HEAVY_NOTIFY with the chat and one line: exit code, peak and last line: {said!r}")
    rc, out = hq.heavy("n-chat", "both", "--max-hold", "5", "--notify", "--", "true", HEAVY_NOTIFY=f"bash {fake}")
    hq.check(rc == 0 and told.read_text().count("n-chat|From") == 2,
             "--max-hold and --notify go together, in either order")
    rc, out = hq.heavy("--need-gb", "1", "n-chat", "order", "--", "true")
    hq.check(rc == 2 and "come first" in out and "I read --need-gb" in out,
             f"an option before the two names is named as the fault: {out[-300:]!r}")
    rc, out = hq.heavy("n-chat", "x", "--loud", "--", "true")
    hq.check(rc == 2 and "usage" in out, "an option it does not know is refused")
    assert not hq.failures, hq.failures


def _failure(what, end, rc=0, ended=None, chat="r-chat"):
    return {"chat": chat, "what": what, "rc": rc, "ended": ended, "end": end}


#: three runs of one job ended over the memory cap, at different peaks
_OVER_CAP = [_failure("sheets", t, 137, f"{gb} GB, over the 8 GB cap") for t, gb in ((1, 9.4), (2, 8.8), (3, 9.9))]


def test_the_same_failure_again_and_again_is_one_failure_counted(hq):
    h = hq.module(HEAVY_REPEAT_FAILS="3")
    rec, cap = _failure, _OVER_CAP
    got = h.streaks(cap)
    hq.check(len(got) == 1 and got[0]["count"] == 3 and got[0]["how"] == "over the 8 GB memory cap"
             and got[0]["first"] == 1 and got[0]["last"] == 3,
             f"⭐ three runs ended over the cap, at different peaks, are one failure three times: {got}")
    hq.check(h.streaks(cap[:2]) == [], "two are not yet a run of failures")
    hq.check(h.streaks([*cap, rec("sheets", 4)]) == [], "a success after them ends the run")
    hq.check(h.streaks([rec("sheets", 0, 3), *cap]) and h.streaks([rec("sheets", 0, 3), *cap])[0]["count"] == 3,
             "a failure of another kind before them does not count")
    mixed = [rec("x", 1, 1), rec("x", 2, 2), rec("x", 3, 1)]
    hq.check(h.streaks(mixed) == [], "exit codes that differ are not the same failure")
    hq.check(h.streaks([rec("x", t, 1, chat=c) for t, c in ((1, "a"), (2, "b"), (3, "a"))]) == [],
             "the same job name from two chats is two jobs")
    hq.check(h.streaks(list(reversed(cap)))[0]["count"] == 3, "the records may come in any order")
    hq.check(h.failed_how(rec("m", 1, 124, "its --max-hold of 5 min")) == "ended at its --max-hold"
             and h.failed_how(rec("m", 1, 0)) is None, "a --max-hold end is its own kind, a success is none")
    got = h.streaks([{**r, "session": f"s{r['end']}"} for r in cap])
    hq.check(got and got[0]["session"] == "s3", f"a run of failures names the session of its last run: {got}")
    hq.check([n for n in range(1, 30) if h.worth_saying(n)] == [3, 6, 12, 24],
             "it is said at the third failure and each time the count doubles")
    assert not hq.failures, hq.failures


def test_the_third_run_that_fails_the_same_way_is_said_and_listed(hq):
    STATE = hq.state
    h = hq.module(HEAVY_REPEAT_FAILS="3")
    told2 = STATE / "told-again.txt"
    fake2 = STATE / "later-again.sh"
    fake2.write_text(f'printf "%s|" "$@" >> {told2}; echo >> {told2}\n')
    outs = [hq.heavy("r-chat", "flaky", "--notify", "--", "bash", "-c", "exit 7", HEAVY_NOTIFY=f"bash {fake2}")[1]
            for _ in range(3)]
    said = told2.read_text() if told2.exists() else ""
    hq.check("AGAIN" not in outs[0] + outs[1] and "AGAIN: flaky has failed the same way 3 times in a row (exit 7)" in outs[2],
             f"⭐ the third run that fails the same way says so, the first two do not: {outs[2].strip()[-160:]!r}")
    hq.check("r-chat|From the heavy-job queue: flaky has failed the same way 3 times in a row" in said,
             f"and with --notify its chat is told: {said[-200:]!r}")
    st = hq.heavy("status")[1]
    hq.check("failing the same way: r-chat: flaky (exit 7, 3 times in a row" in st,
             f"status lists it: {st.strip()[-160:]!r}")
    st = hq.heavy("status", HEAVY_REPEAT_HOURS="0")[1]
    hq.check("failing the same way" not in st, "only within HEAVY_REPEAT_HOURS")
    # read while flaky still fails: in one shared folder this passed on other jobs' failures, which a test of
    # its own does not have
    hq.check(h.failing(folder=STATE / "done", within_hours=1, at_least=1)
             and h.failing(folder=STATE / "nowhere") == [], "a reader may name the done folder")
    hq.heavy("r-chat", "flaky", "--", "true")
    st = hq.heavy("status")[1]
    hq.check("failing the same way: r-chat: flaky" not in st, "and a success takes it off the list")
    recs = [j for j in h.done_jobs() if j["what"] == "flaky"]
    hq.check(len(recs) == 4 and all("end" in j and "how" in j for j in recs)
             and sum(j["how"] == "exit 7" for j in recs) == 3,
             f"each record keeps when it ended and how it failed (read from {h.DONE}): {recs}")
    assert not hq.failures, hq.failures


def test_a_jobs_own_time_limit_is_in_its_record_and_stays_there_past_its_turn(hq):
    """--max-hold is the time the job asked for. It stands in the slot's record and in status --json, moves with the
    record when the job is past its turn, and is null for a job that gave none."""
    who = hq.state / "slot" / "who.json"

    def status():
        rc, out = hq.heavy("status", "--json", HEAVY_TURN_MIN="0.02")
        assert rc == 0, out
        return json.loads(out)
    long_job = hq.start("a-chat", "long build", "--max-hold", "120", "--", "sleep", "120")
    assert hq.soon(who.exists, timeout=30)
    assert hq.soon(lambda: status()["slot"]["past_turn"], timeout=30)
    assert json.loads(who.read_text())["max_hold_min"] == 120 and status()["slot"]["max_hold_min"] == 120
    beside = hq.start("b-chat", "no limit", "--", "sleep", "120", HEAVY_TURN_MIN="0.02")
    assert hq.soon(lambda: (status()["slot"] or {}).get("chat") == "b-chat", timeout=30), status()
    st = status()
    assert [(j["what"], j["max_hold_min"]) for j in st["past_turn"]] == [("long build", 120)], st
    assert st["slot"]["max_hold_min"] is None and "max_hold_min" in json.loads(who.read_text()), st
    for p in (beside, long_job):
        p.terminate()
        p.wait(timeout=30)


def test_the_session_that_started_a_job_is_kept_beside_its_name(hq):
    # A script may pass a project's name rather than a chat's; a reader then tells the conversation
    # from CLAUDE_CODE_SESSION_ID, which the job's records carry (an invented id here)
    STATE = hq.state
    sid = "0d0e0f10-1111-4222-8333-444455556666"
    held = hq.start("a-project", "deploy build", "--", "sleep", "30", CLAUDE_CODE_SESSION_ID=sid)
    who = STATE / "slot" / "who.json"
    hq.soon(who.exists, timeout=20)
    try:
        slot_rec = json.loads(who.read_text())
    except (OSError, ValueError):
        slot_rec = {}
    held.kill(); held.wait()
    hq.check(slot_rec.get("chat") == "a-project" and slot_rec.get("session") == sid,
             f"⭐ the slot names the session that started the job beside the name it was given: {slot_rec}")
    hq.heavy("a-project", "deploy check", "--", "true", CLAUDE_CODE_SESSION_ID=sid)
    recs = [json.loads(f.read_text()) for f in sorted((STATE / "done").glob("*.json"), key=lambda f: f.stat().st_mtime)]
    mine = [r for r in recs if r.get("what") == "deploy check"]
    hq.check(mine and mine[-1].get("session") == sid, f"and so does its done record: {mine[-1:]}")
    hq.heavy("a-project", "no session", "--", "true")
    mine = [json.loads(f.read_text()) for f in (STATE / "done").glob("*.json")]
    mine = [r for r in mine if r.get("what") == "no session"]
    hq.check(mine and mine[-1].get("session") is None, "a job no Claude Code session started records none")
    assert not hq.failures, hq.failures


def test_the_gate_holds_a_job_for_each_reason_and_says_it(hq):
    h = hq.module(HEAVY_MIN_FREE_GB="6", HEAVY_MAX_SWAP_GB="14", HEAVY_MIN_DISK_GB="20")
    hq.check(h.short((20, 2, 50, 1, 500)) == "", "a machine with room is not short")
    why = h.short((3, 18.5, 8, 1, 15))
    hq.check("memory free" in why and "swap at 18.5" in why and "disk at 15 GB free" in why,
             f"a short machine says each reason ({why})")
    hq.check([k for k, _w in h.reasons((3, 18.5, 8, 4, 15))] == ["memory", "pressure", "swap", "disk"],
             "and each reason has its kind")
    hq.check(h.short((20, 19, 50, 1, 500)) == "",
             "swap far over its limit with memory free and room on the disk holds nothing: swap is history")
    # ⭐ the room swap needs grows with the swap, not with the size of the disk: 115 GB free of a 1 TB
    # disk is 11.5%, and a share of the disk held every job there while 19 GB of swap could never fill it
    hq.check(h.short((20, 17.3, 11.5, 1, 115)) == "",
             "⭐ high swap with the disk above 3 times the swap passes, whatever share of the disk that is")
    why = h.short((20, 19, 30, 1, 50))
    hq.check("swap at 19" in why and "50 GB of disk free" in why and "needs 3 times the swap, 57 GB" in why,
             f"⭐ high swap with the disk under 3 times the swap holds, and says both sizes ({why})")
    # ⭐ the floor is in GB for the same reason the swap rule is: 400 GB free of a 4 TB disk is 10%, and
    # a share of the disk held every job there while no job could write anything like 400 GB
    hq.check(h.short((20, 2, 9.9, 1, 400)) == "" and h.short((20, 19, 9.9, 1, 400)) == "",
             "⭐ a small SHARE of a large disk holds nothing, whatever the swap, now the floor is in GB")
    hq.check("disk at 19 GB free" in h.short((20, 2, 80, 1, 19)) and "disk at 19 GB free" in h.short((20, 19, 80, 1, 19)),
             "⭐ under HEAVY_MIN_DISK_GB always holds, whatever the swap and whatever share of the disk that is")
    hq.check(h.short((20, 19, 11)) == "" and h.short((20, 19, 11, 1)) == "",
             "a reading without the disk's GB has nothing for either disk rule to compare, and holds nothing")
    # each limit at its edge: a comparison moved by one (`<` to `<=`) must turn a check red
    hq.check(h.short((6, 2, 50, 1, 500)) == "" and "memory free" in h.short((5.9, 2, 50, 1, 500)),
             "exactly HEAVY_MIN_FREE_GB free is enough, a little under is not")
    hq.check(h.short((20, 2, 10, 1, 20)) == "" and "disk at 19.9 GB free" in h.short((20, 2, 10, 1, 19.9)),
             "exactly HEAVY_MIN_DISK_GB free is enough, a little under is not")
    hq.check(h.short((20, 14, 30, 1, 20)) == "" and "swap at 14.1" in h.short((20, 14.1, 30, 1, 20)),
             "swap exactly at HEAVY_MAX_SWAP_GB beside a short disk is allowed, a little over is not")
    hq.check(h.short((20, 19, 30, 1, 57)) == "" and "swap at 19" in h.short((20, 19, 30, 1, 56.9)),
             "high swap beside exactly 3 times the swap free is allowed, a little under is not")
    hq.check("critical" in h.short((20, 2, 50, 4, 500)) and h.short((20, 2, 50, 2, 500)) == "",
             "macOS rating the pressure critical holds a job; raised does not, the free memory decides")
    h = hq.module(HEAVY_MAX_SWAP_GB="14", HEAVY_SWAP_DISK_FACTOR="2")
    hq.check(h.short((20, 19, 30, 1, 38)) == "" and "needs 2 times the swap, 38 GB" in h.short((20, 19, 30, 1, 37.9)),
             "⭐ HEAVY_SWAP_DISK_FACTOR sets how many times the swap must be free, at its edge too")
    h = hq.module()
    if sys.platform == "darwin":        # the memory readings come from macOS's own tools
        m = h.machine()
        hq.check(len(m) == 5 and isinstance(m[4], float) and m[4] > 0,
                 f"the machine's own reading has the data volume's free GB ({m})")
    assert not hq.failures, hq.failures


def test_the_note_after_a_long_hold_names_what_held_the_job(hq):
    # module() only sets, so each limit is taken away before the next: a setting in the environment is the
    # job's own limit
    h = hq.module()
    swap_why = h.short((20, 19, 30, 1, 50))
    note = h.held_note(swap_why, {"swap"}, 400, 20)
    hq.check(note.startswith("the gate has held this job for") and swap_why in note
             and "That is the machine, not a limit this job set" in note and "more free disk" in note
             and "memory free in that time" not in note and "HEAVY_MIN_FREE_GB" not in note,
             f"⭐ a job the machine's swap and disk held is told so, with no advice about memory ({note})")
    h = hq.module(HEAVY_MIN_FREE_GB="50")
    note = h.held_note(h.short((10.6, 2, 50, 1, 500)), {"memory"}, 70, 10.6)
    hq.check("this job's own limit (HEAVY_MIN_FREE_GB=50)" in note
             and "in that time was 10.6 GB, 39.4 GB short of the 50 GB it asks for" in note
             and "a job that asked for 10 GB would have started" in note
             and "Lower HEAVY_MIN_FREE_GB" in note,
             f"⭐ a job held by a limit set in its own environment is told that, and which setting to lower ({note})")
    hq.mp.delenv("HEAVY_MIN_FREE_GB")
    h = hq.module()
    note = h.held_note(h.short((3, 2, 50, 1, 500)), {"memory"}, 70, 3.4)
    hq.check("That is the machine" in note and "short of the 6 GB it asks for" in note and "more free memory" in note
             and "a job that asked for 3 GB would have started" in note,
             f"and a machine short of memory with the default limit is the machine ({note})")
    assert not hq.failures, hq.failures


def test_a_job_runs_with_swap_history_and_waits_while_memory_is_short(hq):
    rc, out = hq.heavy("t", "swap-history", "--", "echo", "ran-with-swap", HEAVY_FAKE_MACHINE="20 19 50")
    hq.check(rc == 0 and "ran-with-swap" in out, "a job runs while swap is high and memory is free")
    p = hq.start("t", "gated", "--", "true", HEAVY_FAKE_MACHINE="3 2 50")
    # its ticket says the gate holds it: proof that it was looked at and held, where a second on the clock
    # proved only that a slow machine had not reached it yet
    st = hq.status_until(lambda s: "held by its gate" in s)
    hq.check("held by its gate" in st and p.poll() is None, f"⛔ a job does not start while memory is short: {st[-160:]!r}")
    p.terminate(); p.wait(timeout=10)
    hq.check(not list((hq.state / "queue").glob("*.json")), "and a waiter that is stopped takes its ticket with it")
    assert not hq.failures, hq.failures


def test_a_job_that_grows_past_the_cap_is_ended_and_told_why(hq):
    if sys.platform != "darwin":        # the cap reads proc_pid_rusage
        pytest.skip("the memory cap reads proc_pid_rusage, which only macOS has")
    grow = ("import time\nb=[]\nfor i in range(60):\n    b.append(bytearray(64*1024*1024)); "
            "b[-1][::4096]=b'x'*len(b[-1][::4096]); time.sleep(0.25)\nprint('finished')")
    rc, out = hq.heavy("t", "grow", "--", sys.executable, "-c", grow, HEAVY_MAX_GB="0.4", HEAVY_CHECK="1",
                       timeout=120)
    hq.check(rc == 137 and "ENDED grow" in out and "finished" not in out,
             f"a job that passes the memory cap is ended and told why (rc={rc}: {out.strip()[-160:]})")
    hq.check(hq.heavy("status")[1].count("slot: free") == 1, "and the slot is free after it")
    assert not hq.failures, hq.failures


def test_the_turn_goes_round_robin_across_chats_oldest_first_within_one(hq):
    STATE = hq.state
    log = STATE / "order.log"
    go = STATE / "go"
    # the order is turn_order's, from the tickets and which chat held the slot last, so a job needs to run
    # only long enough to write its name
    job = ["bash", "-c", f'echo "$0" >> {log}; sleep 0.1']
    # busy-1 holds the slot until every job below is in the queue, however slow the machine is
    first = hq.start("busy", "first", "--", "bash", "-c",
                     f'echo busy-1 >> {log}; until [ -e {go} ]; do sleep 0.1; done')
    hq.check(hq.soon(lambda: log.exists() and "busy-1" in log.read_text()), "busy-1 holds the slot")
    a = []
    for i in (1, 2, 3):
        # each only once the one before is in the queue: started 0.3 s apart on a slow runner,
        # a2's ticket was written before a1's, and a2 ran first
        a.append(hq.start("chat-a", f"a{i}", "--", *job, f"a{i}"))
        hq.check(hq.soon(lambda i=i: hq.waiting() == i), f"a{i} waits in the queue")
    b = hq.start("chat-b", "b1", "--", *job, "b1")           # queued after all three of chat-a
    hq.check(hq.soon(lambda: hq.waiting() == 4), "b1 waits in the queue")
    go.touch()
    jobs = {"busy-1": first, "a1": a[0], "a2": a[1], "a3": a[2], "b1": b}
    for q in jobs.values():
        try:
            q.wait(timeout=120)
        except subprocess.TimeoutExpired:
            q.kill(); q.wait()
    order = log.read_text().split()
    # a job that never ran is named, with its exit code and what it printed, rather than a bare
    # ValueError from order.index() (it failed about one full run in three on a loaded machine)
    missing = {n: (q.returncode, q.stdout.read()[-400:]) for n, q in jobs.items() if n not in order}
    hq.check(not missing, f"every job of the turn ran: the log holds {order}; these did not: {missing}")
    if not missing:
        hq.check(order[0] == "busy-1" and order.index("b1") < order.index("a2"),
                 f"⭐ a chat that queues three jobs takes turns with a chat that queued one later: {order}")
        hq.check(order.index("a1") < order.index("a2") < order.index("a3"), "and each chat's jobs keep their order")
    assert not hq.failures, hq.failures


def test_a_ci_job_holds_the_slot_for_its_worker_and_release_gives_it_back(hq):
    worker = hq.spawn(["sleep", "30"])
    rc = hq.heavy("hold", "ci-runner", "CI job", "--pid", str(worker.pid))[0]
    st = hq.heavy("status")[1]
    hq.check(rc == 0 and f"ci-runner: CI job (pid {worker.pid}" in st, "a CI job holds the slot for its worker")
    p = hq.start("t", "behind-ci", "--", "true")
    # its ticket in the queue, not a second on the clock: under load the waiter took longer than a
    # second to start, so "it has not finished" was no proof that it waited (a deploy gate, 2026-10-27)
    hq.check(hq.soon(lambda: hq.waiting() == 1) and p.poll() is None, "and a job waits behind it")
    hq.heavy("release", "--pid", str(worker.pid))
    try:
        said = p.communicate(timeout=60)[0]
    except subprocess.TimeoutExpired:
        p.kill()
        said = p.communicate()[0]
    hq.check(p.returncode == 0, f"release gives the slot back, and the next job runs "
                                f"(rc={p.returncode}: {said.strip()[-200:]!r})")
    hq.heavy("hold", "ci-runner", "CI job", "--pid", str(worker.pid))
    worker.kill(); worker.wait()
    rc, st = hq.heavy("status")
    hq.check("slot: free" in st, "⛔ a held slot whose worker died is free to the next caller")
    assert not hq.failures, hq.failures


def test_a_heavy_job_inside_a_heavy_job_runs_at_once(hq):
    STATE = hq.state
    rc, out = hq.heavy("t", "outer", "--", "bash", "-c", "echo held=$HEAVY_HELD", timeout=30)
    hq.check(rc == 0 and any(l.startswith("held=") and l[5:].isdigit() for l in out.splitlines()),
             f"a job is told the slot is held for it (HEAVY_HELD): {out.strip()[-80:]!r}")
    rc, out = hq.heavy("chat-b", "an emulator", "--", "bash", "-c", 'echo "names=$HEAVY_CHAT|$HEAVY_WHAT"', timeout=30)
    hq.check(rc == 0 and "names=chat-b|an emulator" in out.splitlines(),
             f"and the names it was queued under (HEAVY_CHAT, HEAVY_WHAT), so it can say whose its files are: "
             f"{out.strip()[-80:]!r}")
    rc, out = hq.heavy("t", "outer", "--", sys.executable, "-m", "claude_ops.heavy", "t", "inner", "--", "bash", "-c",
                       "echo inner-ran", timeout=30)
    hq.check(rc == 0 and "inner-ran" in out and "inside t: outer" in out,
             f"⭐ a heavy.sh called inside a heavy job runs at once instead of waiting on itself (rc={rc})")
    # the worker calls heavy only once the hold for it is in place, which the test says by a file
    held = STATE / "held-for-worker"
    worker = hq.spawn(["bash", "-c", (f"until [ -e {held} ]; do sleep 0.05; done; "
                                     f"{sys.executable} -m claude_ops.heavy t in-ci -- echo ci-nested")],
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=hq.env(HEAVY_HELD=""))
    rc, _ = hq.heavy("hold", "ci-runner", "CI job", "--pid", str(worker.pid))
    held.touch()
    wout, _ = worker.communicate(timeout=30)
    hq.check(rc == 0 and "ci-nested" in wout,
             f"and so does one called by a process whose ancestor holds the slot (a step of a CI job): {wout.strip()[-80:]!r}")
    hq.heavy("release", "--pid", str(worker.pid))
    holder_proc = hq.spawn(["sleep", "30"])
    hq.heavy("hold", "other", "unrelated", "--pid", str(holder_proc.pid))
    p = hq.start("t", "stranger", "--", "true")
    hq.check(hq.soon(lambda: hq.waiting() == 1) and p.poll() is None, "a job outside the holder still waits its turn")
    hq.heavy("release", "--pid", str(holder_proc.pid)); holder_proc.kill(); holder_proc.wait()
    p.wait(timeout=20)
    assert not hq.failures, hq.failures


def test_a_waiter_held_by_its_own_limits_does_not_hold_up_the_others(hq):
    big = hq.start("big-chat", "needs 50 GB", "--", "true", HEAVY_MIN_FREE_GB="50")
    st = hq.status_until(lambda s: "held by its gate" in s and "needs 50" in s)
    hq.check("held by its gate" in st and "needs 50" in st,
             f"status says a waiter is held by its gate: {st.strip()[-160:]!r}")
    rc, out = hq.heavy("small-chat", "small", "--", "echo", "small-ran", timeout=120)
    hq.check(rc == 0 and "small-ran" in out,
             "⭐ a job behind it runs while the big one waits for room only it needs")
    hq.check(big.poll() is None, "and the big one is still waiting")
    big.terminate(); big.wait(timeout=10)
    assert not hq.failures, hq.failures


def test_a_limit_out_of_reach_is_said_once(hq):
    note_log = hq.state / "out-of-reach.log"
    out_of_reach = hq.start("big-chat", "needs 50 GB", "--", "true", HEAVY_MIN_FREE_GB="50",
                            HEAVY_OWN_LIMIT_NOTE_MIN="0.01", HEAVY_FAKE_MACHINE="10.6 2 50",
                            HEAVY_LOG=str(note_log))
    st = hq.status_until(lambda s: "in that time was 10.6 GB" in s)
    # the note is said at the first poll 0.6 s (0.01 min) after its limits began to hold it. A sleep
    # timed from that moment still ended before a loaded machine's poll, so the test waits for the line
    hq.said_until(note_log, lambda s: "39.4 GB short of the 50 GB it asks for" in s)
    hq.check("held by its gate" in st and "in that time was 10.6 GB, 39.4 GB short of the 50 GB it asks for" in st,
             f"status shows how long and the most memory free beside the waiter: {st.strip()[-190:]!r}")
    hq.check("the 6 GB" not in st,
             "⭐ and it names the WAITER's ask (50), never its own HEAVY_MIN_FREE_GB: status runs in another "
             f"process, so a reader that took its own default would print the wrong number: {st.strip()[-190:]!r}")
    out_of_reach.terminate()
    said = out_of_reach.communicate(timeout=60)[0]
    hq.check(said.count("in that time was 10.6 GB, 39.4 GB short of the 50 GB it asks for") == 1
             and "Lower HEAVY_MIN_FREE_GB" in said,
             f"⭐ the waiter is told once the most memory it saw free and how to act: {said.strip()[-230:]!r}")
    assert not hq.failures, hq.failures


def test_a_ticket_whose_waiter_died_leaves_the_queue(hq):
    gone = subprocess.Popen(["true"]); gone.wait()
    (hq.state / "queue").mkdir(exist_ok=True)
    (hq.state / "queue" / f"{time.time_ns():020d}.{gone.pid}.json").write_text(json.dumps(
        {"chat": "dead", "what": "x", "waiter": gone.pid, "pid": gone.pid, "since": "00:00"}))
    st = hq.heavy("status")[1]
    hq.check("dead: x" not in st and not list((hq.state / "queue").glob("*.json")),
             "a ticket whose waiter died leaves the queue")
    assert not hq.failures, hq.failures


def test_a_turn_has_an_end(hq):
    STATE = hq.state
    session = hq.spawn(["sleep", "120"])
    rc, out = hq.heavy("hold", "a-chat", "emulator session", "--pid", str(session.pid))
    hq.check(rc == 0, "a long session holds the slot")
    rc, st = hq.heavy("status")
    hq.check("slot: a-chat: emulator session" in st and "held 0 min" in st and "past its turn" not in st,
             f"status says how long the slot has been held: {st.splitlines()[1][:110]!r}")
    early = hq.start("b-chat", "next job", "--", "echo", "ran-beside", HEAVY_TURN_MIN="1")
    hq.check(hq.soon(lambda: hq.waiting() == 1) and early.poll() is None,
             "before its turn ends, the holder keeps the next job waiting")
    early.terminate(); early.wait(timeout=10)
    st = hq.status_until(lambda s: "past its turn of 0.02 min" in s, HEAVY_TURN_MIN="0.02")
    hq.check("past its turn of 0.02 min" in st, f"status marks a holder past its turn: {st.splitlines()[1][:140]!r}")
    beside = hq.start("b-chat", "next job", "--", "bash", "-c",
                      f"echo ran-beside; until [ -e {STATE}/stop-beside ]; do sleep 0.2; done",
                      HEAVY_TURN_MIN="0.02")   # runs until the checks below are done, however slow the machine
    st = hq.status_until(lambda s: "slot: b-chat: next job" in s, HEAVY_TURN_MIN="0.02")
    hq.check("slot: b-chat: next job" in st and "past its turn, still running: a-chat: emulator session" in st,
             f"⭐ past its turn, the next waiter takes the slot and starts beside it: {st.strip()[-170:]!r}")
    hq.check(session.poll() is None, "and the job past its turn is never stopped for it")
    rc, out = hq.heavy("release", "--pid", str(session.pid))
    rc, st = hq.heavy("status", HEAVY_TURN_MIN="0.02")
    hq.check("slot: b-chat: next job" in st and "a-chat" not in st,
             "its own release gives back nothing the new holder holds, and it leaves the list")
    (STATE / "stop-beside").touch()
    out = beside.communicate(timeout=30)[0]
    hq.check(beside.returncode == 0 and "ran-beside" in out and "past its turn" in out,
             f"the job that started beside it says why: {out.strip()[:150]!r}")
    session.kill(); session.wait()
    assert not hq.failures, hq.failures


def test_a_job_given_max_hold_is_ended_there_and_told_why(hq):
    # it would sleep ten minutes, so an answer inside the timeout is the proof that it was ended
    rc, out = hq.heavy("c-chat", "forgotten session", "--max-hold", "0.01", "--", "sleep", "600", timeout=120,
                       HEAVY_CHECK="0.3")
    hq.check(rc == 124 and "--max-hold of 0.01 min" in out,
             f"⭐ a job given --max-hold is ended there and told why (rc={rc}): {out.strip()[-80:]!r}")
    rc, out = hq.heavy("c-chat", "x", "--max-hold", "soon", "--", "true")
    hq.check(rc == 2 and "usage" in out, "a --max-hold that is not a number of minutes is refused")
    rc, st = hq.heavy("status")
    hq.check("slot: free" in st, "and the slot is free after it")
    assert not hq.failures, hq.failures


def test_a_waiter_stopped_while_it_tells_asked_takes_its_ticket_with_it(tmp_path):
    """The hook is a program, so on a busy machine telling it "asked" takes seconds. A waiter stopped in that time is
    told withdrawn and leaves no ticket, as one stopped later. The hook here stays until the test has stopped it."""
    told, go, hook = tmp_path / "told.txt", tmp_path / "go", tmp_path / "hook.sh"
    hook.write_text(f'echo "$1 $2" >> {told}\n'
                    f'[ "$1 $2" = "asked two" ] && while [ ! -e {go} ] && kill -0 $PPID; do sleep 0.05; done\nexit 0\n')
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "HEAVY_DIR": str(tmp_path / "heavy"),
           "HEAVY_FAKE_MACHINE": ROOMY, "HEAVY_POLL": "0.2", "PYTHONPATH": SRC, "HEAVY_HOOK": f"bash {hook}",
           "HEAVY_HOOK_TIMEOUT": "60"}
    holds = [subprocess.Popen(["sleep", "120"]) for _ in range(2)]
    argv = [sys.executable, "-m", "claude_ops.heavy", "hold"]
    try:
        subprocess.run([*argv, "one", "first", "--pid", str(holds[0].pid)], env=env, check=True, timeout=60,
                       capture_output=True)
        waiter = subprocess.Popen([*argv, "two", "second", "--pid", str(holds[1].pid)], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        waiting.until(lambda: "asked two" in told.read_text(), most=60)
        waiter.terminate()
        assert waiter.wait(timeout=60) == 128 + signal.SIGTERM
    finally:
        go.touch()
        for p in holds:
            p.kill()
            p.wait()
    assert told.read_text().splitlines() == ["asked one", "admitted one", "asked two", "withdrawn two"]
    assert [p.name for p in (tmp_path / "heavy").rglob(f"*.{waiter.pid}.json")] == []


def test_heavy_hook(monkeypatch):
    """HEAVY_HOOK is told asked, admitted, released and withdrawn, and never holds up a job."""
    failures = []
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        monkeypatch.delenv(k)
    STATE = Path(tempfile.mkdtemp(prefix="heavy-hook-test-"))
    told = STATE / "hook.txt"
    fake = STATE / "hook.sh"
    fake.write_text(f'printf "%s|" "$@" >> {told}; echo >> {told}\n')

    def check(cond, msg):
        if not cond:
            failures.append(msg)

    def env(**extra):
        e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
             "HEAVY_DIR": str(STATE), "HEAVY_FAKE_MACHINE": ROOMY, "HEAVY_POLL": "0.2", "PYTHONPATH": SRC,
             "HEAVY_HOOK": f"bash {fake}", "HEAVY_HOOK_TIMEOUT": "60"}
        e.update(extra)
        return e

    def heavy(*args, timeout=60, **extra):
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", *args], capture_output=True,
                           text=True, timeout=timeout, env=env(**extra))
        return r.returncode, r.stdout + r.stderr

    def start(*args, **extra):
        return subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", *args], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=env(**extra))

    def lines():
        got = told.read_text().splitlines() if told.exists() else []
        told.unlink(missing_ok=True)
        return [ln.rstrip("|").split("|") for ln in got]

    def wait_for(cond, s=20):
        t0 = time.time()
        while time.time() - t0 < s and not cond():
            time.sleep(0.1)
        return cond()

    # --- a job it runs: asked, admitted, released, all for the same pid ---------------------------
    rc, out = heavy("h-chat", "job one", "--", "true")
    got = lines()
    check(rc == 0 and [g[:3] for g in got] == [["asked", "h-chat", "job one"], ["admitted", "h-chat", "job one"],
                                                ["released", "h-chat", "job one"]]
          and len({g[3] for g in got}) == 1, f"⭐ a job it runs is asked, admitted and released, in that order: {got}")

    # --- a hold for a process that already runs, and its release -----------------------------------
    worker = subprocess.Popen(["sleep", "60"])
    rc, _ = heavy("hold", "ci-runner", "CI job", "--pid", str(worker.pid))
    got = lines()
    check(rc == 0 and got == [["asked", "ci-runner", "CI job", str(worker.pid)],
                              ["admitted", "ci-runner", "CI job", str(worker.pid)]],
          f"a hold is asked and admitted for the pid it holds for, not the waiter's: {got}")
    heavy("release", "--pid", str(worker.pid))
    heavy("release", "--pid", str(worker.pid))
    got = lines()
    check(got == [["released", "ci-runner", "CI job", str(worker.pid)]],
          f"⭐ and released once, however many times it is given back: {got}")

    # --- a waiter that stops without the slot is withdrawn -------------------------------------------
    heavy("hold", "ci-runner", "first", "--pid", str(worker.pid))
    lines()
    second = subprocess.Popen(["sleep", "60"])
    waiter = start("hold", "other", "second", "--pid", str(second.pid))
    check(wait_for(lambda: told.exists() and "asked|other|second" in told.read_text()), "the second waiter asks")
    second.kill()
    second.wait()
    out = waiter.communicate(timeout=30)[0]
    got = lines()
    check(waiter.returncode == 1 and got == [["asked", "other", "second", str(second.pid)],
                                              ["withdrawn", "other", "second", str(second.pid)]],
          f"⭐ a waiter whose holder ended is withdrawn: {got} {out[-80:]!r}")
    third = subprocess.Popen(["sleep", "60"])
    waiter = start("hold", "other", "third", "--pid", str(third.pid))
    check(wait_for(lambda: told.exists() and "asked|other|third" in told.read_text()), "the third waiter asks")
    waiter.terminate()
    waiter.communicate(timeout=30)
    got = lines()
    check(got[-1:] == [["withdrawn", "other", "third", str(third.pid)]],
          f"and so is a waiter that was stopped, as a CI hook stops one that waited too long: {got}")
    third.kill()
    heavy("release", "--pid", str(worker.pid))
    worker.kill()
    lines()

    # --- a job past its turn is released when it ends --------------------------------------------------
    for k, v in {"HEAVY_DIR": str(STATE), "HEAVY_HOOK": f"bash {fake}"}.items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("claude_ops.heavy", None)
    from claude_ops import heavy as h
    h.PAST.mkdir(parents=True, exist_ok=True)
    (h.PAST / "424242.json").write_text(json.dumps({"chat": "p-chat", "what": "long job", "pid": 424242}))
    check(h.release(424242) is False and lines() == [["released", "p-chat", "long job", "424242"]]
          and not (h.PAST / "424242.json").exists(),
          "a job past its turn holds no slot, and is still released when it ends")

    # --- a job inside a heavy job takes no slot and tells nothing ------------------------------------
    inner = f"{sys.executable} -m claude_ops.heavy h-chat inner -- true"
    rc, out = heavy("h-chat", "outer", "--", "bash", "-c", inner)
    got = lines()
    check(rc == 0 and [g[:3] for g in got] == [["asked", "h-chat", "outer"], ["admitted", "h-chat", "outer"],
                                                ["released", "h-chat", "outer"]],
          f"a job run inside a heavy job tells nothing: {got}")

    # --- a hook that fails or hangs never holds up a job ------------------------------------------------
    bad = STATE / "bad.sh"
    bad.write_text("echo nobody home >&2; exit 3\n")
    rc, out = heavy("h-chat", "job two", "--", "bash", "-c", "echo ran-anyway", HEAVY_HOOK=f"bash {bad}")
    check(rc == 0 and "ran-anyway" in out and out.count("was not told") == 1 and "nobody home" in out,
          f"⭐ a hook that fails is said once, and the job runs: {out.strip()[-200:]!r}")
    slow = STATE / "slow.sh"
    slow.write_text("sleep 600\n")     # longer than heavy() below waits, so an answer means it was left behind
    t0 = time.time()
    rc, out = heavy("h-chat", "job three", "--", "true", HEAVY_HOOK=f"bash {slow}", HEAVY_HOOK_TIMEOUT="0.3")
    check(rc == 0 and "longer than 0.3 s" in out,
          f"and one that hangs is left behind after HEAVY_HOOK_TIMEOUT ({time.time() - t0:.1f} s): {out.strip()[-120:]!r}")
    rc, out = heavy("h-chat", "job four", "--", "true", HEAVY_HOOK="")
    check(rc == 0 and not told.exists() and "HEAVY_HOOK" not in out, "without HEAVY_HOOK nobody is told and nothing is said")

    # --- ⭐ every failed hook call is a line in HEAVY_HOOK_LOG -------------------------------------------
    # a hook that timed out was ended before it could write anything, and the job's own output is
    # often kept nowhere, so its stderr line alone left no trace anyone could read
    log = STATE / "hook-failures.log"
    rc, out = heavy("h-chat", "job five", "--", "true", HEAVY_HOOK=f"bash {slow}", HEAVY_HOOK_TIMEOUT="0.3",
                    HEAVY_HOOK_LOG=str(log))
    said = log.read_text().splitlines() if log.exists() else []
    check(rc == 0 and [ln.split()[1] for ln in said] == ["asked", "admitted", "released"]
          and all('what="job five"' in ln and "chat=h-chat" in ln and "longer than 0.3 s" in ln for ln in said),
          f"⭐ each failed call is one line with the event, the chat, the job and why, not only the first: {said}")
    rc, out = heavy("h-chat", "job six", "--", "true", HEAVY_HOOK=f"bash {bad}", HEAVY_HOOK_LOG=str(log))
    said = log.read_text().splitlines()
    check(len(said) == 6 and "exit 3: nobody home" in said[-1],
          f"and a hook that exits with an error says its own words there: {said[-1:]}")
    rc, out = heavy("h-chat", "job seven", "--", "true", HEAVY_HOOK=f"bash {bad}",
                    HEAVY_HOOK_LOG=str(STATE / "no-such-folder" / "x.log"))
    check(rc == 0, "a log that cannot be written never stops the job")

    assert not failures, "\n".join(failures)



# --- a job's children in a group or session of their own ----------------------------------------------
# A build tool can start its worker in a session of its own, so the worker leaves the job's process group.
# The stand-in here is a python child that calls setsid under a bash job that waits for it. It gives up
# the caller's output pipes at once, so a child that outlives the job cannot hold the test's run until its
# own sleep ends (which reads as ended).
#: the child: a session of its own, its pid in the pidfile, then a wait (seconds, or "orphan": until its parent has
#: ended, noted in <pidfile>.orphaned), then `gb` taken
_OWN_SESSION = ("import os, signal, sys, time\n"
                "parent = os.getppid()\n"
                "if sys.argv[2] == 'deaf':\n    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "os.setsid()\n"
                "n = os.open(os.devnull, os.O_WRONLY); os.dup2(n, 1); os.dup2(n, 2)\n"
                "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
                "if sys.argv[4] == 'orphan':\n"
                "    end = time.time() + 60\n"
                "    while os.getppid() == parent and time.time() < end:\n        time.sleep(0.05)\n"
                "    open(sys.argv[1] + '.orphaned', 'w').write(str(os.getppid()))\n"
                "else:\n    time.sleep(float(sys.argv[4]))\n"
                "b = bytearray(int(float(sys.argv[3]) * 1024 ** 3)); b[::4096] = b'x' * len(b[::4096])\n"
                "time.sleep(60)")

#: the child's parent in the job's group: it returns once heavy has written two samples (HEAVY_DIR/taking) after
#: the child wrote its pidfile, so heavy has seen the child in a sample while this parent lived. The first sample
#: after the pidfile may have read the process table before it, the second cannot. A fixed sleep here was too
#: short on a loaded machine, where the child's start or the sampler lagged past it.
_SAMPLED = ("import glob, json, os, sys, time\n"
            "pidfile, end = sys.argv[1], time.time() + 60\n"
            "def last():\n"
            "    ats = [0.0]\n"
            "    for f in glob.glob(os.path.join(os.environ['HEAVY_DIR'], 'taking', '*.json')):\n"
            "        try:\n            ats.append(json.load(open(f))['at'])\n"
            "        except (OSError, ValueError, KeyError):\n            pass\n"
            "    return max(ats)\n"
            "while not (os.path.exists(pidfile) and open(pidfile).read().strip()) and time.time() < end:\n"
            "    time.sleep(0.05)\n"
            "since = time.time()\n"
            "for _ in range(2):\n"
            "    while last() <= since and time.time() < end:\n        time.sleep(0.05)\n"
            "    since = last()\n")

#: a job whose child's parent in the group ends once heavy has sampled the child (_SAMPLED), while the job runs on
_PARENT_ENDS = '( {child} & "$5" -c "$6" "$1" ); sleep 60'


def _job_with_own_session_child(pidfile, deaf="hears", gb="0", wait_s="0", shape="{child} & wait"):
    """bash -c that starts the setsid child (which waits `wait_s` before it takes `gb`) in the shape given,
    as argv for a job. The default shape waits for the child. A shape may run _SAMPLED as "$5" -c "$6"."""
    child = '"$5" -c "$0" "$1" "$2" "$3" "$4"'
    return ["bash", "-c", shape.format(child=child), _OWN_SESSION, str(pidfile), deaf, gb, wait_s,
            sys.executable, _SAMPLED]


def _pid_in(pidfile, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        time.sleep(0.05)
    raise AssertionError(f"the child never wrote {pidfile}")


def _gone(pid, timeout=10.0):
    """the process has ended (a zombie waiting for the init process to reap it counts as ended)"""
    end = time.time() + timeout
    while time.time() < end:
        stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not stat or stat.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def _kill(pid):
    try:
        os.kill(pid, 9)
    except (ProcessLookupError, PermissionError):
        pass


def _heavy_env(state, **extra):
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
            "HEAVY_DIR": str(state), "HEAVY_FAKE_MACHINE": ROOMY, "HEAVY_CHECK": "0.2", "PYTHONPATH": SRC,
            "HEAVY_FAKE_CAUSE": "4242 bigapp 3G 2.5", **extra}


def test_a_child_in_a_session_of_its_own_is_still_the_jobs(tmp_path):
    """job_tree finds a child that left the job's process group by its parent pid, with the group it is in."""
    import claude_ops.heavy as h
    pidfile = tmp_path / "child.pid"
    job = subprocess.Popen(_job_with_own_session_child(pidfile), start_new_session=True)
    stray = None
    try:
        stray = _pid_in(pidfile)
        members, outside = h.job_tree(job.pid)
        assert job.pid in members and stray not in members, (members, outside)
        assert outside.get(stray) == stray, f"a session leader leads a group of its own: {outside}"
        assert h.job_tree(1) == ([], {}), "the init process's group is never a job"
    finally:
        os.killpg(job.pid, 9)
        job.wait()
        if stray:
            _kill(stray)


def test_a_job_ended_at_its_max_hold_takes_its_children_in_their_own_session_with_it(tmp_path):
    """The job's group gets SIGTERM, and so does its child in a session of its own. A child that ignores
    SIGTERM gets SIGKILL after HEAVY_STOP_GRACE, and heavy says so."""
    pidfile = tmp_path / "child.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "worker build", "--max-hold", "0.03",
                        "--", *_job_with_own_session_child(pidfile, deaf="deaf")],
                       capture_output=True, text=True, timeout=90,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_STOP_GRACE="1"))
    stray = _pid_in(pidfile, timeout=1)
    try:
        assert r.returncode == 124 and "ENDED worker build" in r.stderr, r.stdout + r.stderr
        assert _gone(stray), f"the child in its own session outlived the job: {stray}"
        assert f"ended 1 of worker build's processes outside its group that outlived SIGTERM: [{stray}]" in r.stderr, \
            r.stderr
    finally:
        _kill(stray)


def test_the_memory_cap_counts_and_ends_a_child_in_a_session_of_its_own(tmp_path):
    """A job whose own group holds almost nothing, with a child in a session of its own holding 0.4 GB, passes a
    0.2 GB cap and is ended, child and all. Before job_tree the cap saw only the group's few MB."""
    if sys.platform != "darwin":        # the cap reads proc_pid_rusage
        return
    pidfile = tmp_path / "child.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "worker build", "--",
                        *_job_with_own_session_child(pidfile, gb="0.4")],
                       capture_output=True, text=True, timeout=90,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_MAX_GB="0.2", HEAVY_STOP_GRACE="2"))
    stray = _pid_in(pidfile, timeout=1)
    try:
        assert r.returncode == 137 and "ENDED worker build" in r.stderr and "over the 0.2 GB cap" in r.stderr, \
            r.stdout + r.stderr
        assert _gone(stray), f"the child in its own session outlived the cap: {stray}"
    finally:
        _kill(stray)


def test_a_forwarded_signal_ends_the_tree_before_the_slot_is_released(tmp_path):
    """SIGTERM to heavy itself ends the job's whole tree, including a child in its own session that ignores
    SIGTERM, before heavy exits. The signal path used to send one SIGTERM and exit at once, so the slot was
    released with the tree still alive: on a real job all five descendants were still running four seconds
    later, one of them hung in a filesystem call. The child here is deaf on purpose, so only the escalation
    to SIGKILL can end it and a path that merely forwards SIGTERM cannot pass."""
    pidfile = tmp_path / "child.pid"
    p = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "worker build", "--",
                          *_job_with_own_session_child(pidfile, deaf="deaf")],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         env=_heavy_env(tmp_path / "heavy", HEAVY_STOP_GRACE="2"))
    stray = _pid_in(pidfile)
    try:
        p.send_signal(signal.SIGTERM)
        out = p.communicate(timeout=90)[1]
        assert p.returncode == 128 + signal.SIGTERM, out
        assert _gone(stray), f"the deaf child outlived a forwarded signal: {stray}"
    finally:
        _kill(stray)
        if p.poll() is None:
            p.kill()


def test_a_child_whose_parent_in_the_group_ended_is_still_ended_with_the_job(tmp_path):
    """A child in a session of its own, seen in a sample while its parent in the job's group lived, is ended
    at --max-hold after that parent has gone. By then it is the init process's child, and no walk from the
    group finds it. The parent lives until heavy has sampled the child (_SAMPLED), and --max-hold comes well
    after, so a loaded machine still runs the case the test is about."""
    pidfile = tmp_path / "child.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "worker build", "--max-hold", "0.25",
                        "--", *_job_with_own_session_child(pidfile, wait_s="orphan", shape=_PARENT_ENDS)],
                       capture_output=True, text=True, timeout=90,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_STOP_GRACE="1"))
    stray = _pid_in(pidfile, timeout=1)
    try:
        assert r.returncode == 124 and "ENDED worker build" in r.stderr, r.stdout + r.stderr
        assert (tmp_path / "child.pid.orphaned").exists(), \
            "the child's parent in the group still ran at --max-hold, so this run did not test a child whose parent ended"
        assert _gone(stray), f"the child whose parent had ended outlived the job: {stray}"
    finally:
        _kill(stray)


def test_the_cap_counts_a_child_that_grew_after_its_parent_in_the_group_ended(tmp_path):
    """The child is seen small while its parent lives, its parent ends, and then it takes 0.4 GB. The cap
    of 0.2 GB still counts it and ends the job, child and all. The parent lives until heavy has sampled the
    child (_SAMPLED), and the child grows only once it is orphaned, whatever the machine's load."""
    if sys.platform != "darwin":        # the cap reads proc_pid_rusage
        return
    pidfile = tmp_path / "child.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "worker build", "--max-hold", "1", "--",
                        *_job_with_own_session_child(pidfile, gb="0.4", wait_s="orphan", shape=_PARENT_ENDS)],
                       capture_output=True, text=True, timeout=120,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_MAX_GB="0.2", HEAVY_STOP_GRACE="2"))
    stray = _pid_in(pidfile, timeout=1)
    try:
        assert r.returncode == 137 and "over the 0.2 GB cap" in r.stderr, r.stdout + r.stderr
        assert (tmp_path / "child.pid.orphaned").exists(), "the child grew before its parent in the group ended"
        assert _gone(stray), f"the child outlived the cap: {stray}"
    finally:
        _kill(stray)


def test_what_a_job_leaves_running_is_named_and_ended_unless_it_asks_to_keep_it(tmp_path):
    """A job that exits on its own and leaves a child in a session of its own and a background process in
    its group has both named in one line and ended before the slot is free. One that ignores SIGTERM gets
    SIGKILL after HEAVY_STOP_GRACE. With HEAVY_KEEP_STRAYS=1 they are named and kept."""
    # the job ends once heavy has sampled the child (_SAMPLED), never after a fixed second: on a loaded machine
    # the child's start lagged past that second, the job ended before any sample saw it, and only the group's
    # sleep was counted ("left 1 process(es)")
    shape = '{child} & sleep 30 & "$5" -c "$6" "$1"'
    pidfile = tmp_path / "child.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "daemon build", "--",
                        *_job_with_own_session_child(pidfile, deaf="deaf", shape=shape)],
                       capture_output=True, text=True, timeout=90,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_STOP_GRACE="1"))
    stray = _pid_in(pidfile, timeout=1)
    try:
        assert r.returncode == 0, r.stdout + r.stderr
        # ⛔ ASSERT THE LINE WAS FOUND BEFORE ASSERTING WHAT IS IN IT. Searching with a default of "" turns
        # "no such line was printed" into "the line's content is wrong": the failure then reads as a process
        # id missing from an empty string, with an unrelated line shown beside it, and a reader is sent after
        # the wrong cause. The count is what actually varies here, so the failure has to name the counts that
        # WERE printed.
        want = "left 2 process(es) running when it ended"
        found = [x for x in r.stderr.splitlines() if want in x]
        counts = re.findall(r"left (\d+) process\(es\) running when it ended", r.stderr)
        assert found, (f"no line saying {want!r} was printed; the counts printed were "
                       f"{counts or 'none'}, so the job left a different number of processes than this test "
                       f"expects rather than printing a wrong line.\n{r.stderr}")
        line = found[0]
        assert f"{stray} python" in line.lower() and " sleep 30" in line and "HEAVY_KEEP_STRAYS=1" in line, \
            r.stderr
        assert "and SIGKILL for what outlived SIGTERM by 1 s" in r.stderr, r.stderr
        assert _gone(stray), f"the child left running outlived the job: {stray}"
    finally:
        _kill(stray)

    # a process kept running must not hold the caller's output pipes, or the caller waits for it to end
    kept = tmp_path / "kept.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "server start", "--",
                        *_job_with_own_session_child(kept, shape='{child} >/dev/null 2>&1 & "$5" -c "$6" "$1"')],
                       capture_output=True, text=True, timeout=90,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_KEEP_STRAYS="1"))
    server = _pid_in(kept)
    try:
        assert r.returncode == 0 and "left 1 process(es) running, kept as HEAVY_KEEP_STRAYS=1 asks" in r.stderr, \
            r.stderr
        assert not _gone(server, timeout=0.5), "a job that asks to keep its server keeps it"
    finally:
        _kill(server)

    named_kept = tmp_path / "named.pid"
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "device session", "--",
                        *_job_with_own_session_child(named_kept, shape='{child} & sleep 30 >/dev/null 2>&1 & "$5" -c "$6" "$1"')],
                       capture_output=True, text=True, timeout=90,
                       env=_heavy_env(tmp_path / "heavy", HEAVY_KEEP_STRAYS="sleep", HEAVY_STOP_GRACE="1"))
    worker = _pid_in(named_kept)
    try:
        keep_line = next((x for x in r.stderr.splitlines() if "kept as HEAVY_KEEP_STRAYS=sleep asks" in x), "")
        end_line = next((x for x in r.stderr.splitlines() if "left 1 process(es) running when it ended" in x), "")
        assert r.returncode == 0 and " sleep 30" in keep_line and f"{worker} " in end_line, r.stderr
        assert _gone(worker), "the program not on the list is ended"
        sleeper = int(keep_line.split("asks: ", 1)[1].split()[0])
        assert not _gone(sleeper, timeout=0.5), "and the one named on the list is kept"
        _kill(sleeper)
    finally:
        _kill(worker)


def test_heavy_log_holds_every_line_a_job_says_and_never_stops_the_job(tmp_path):
    """Each job's waits and decisions went only to its own stderr, so the machine's could be read only job by
    job. With HEAVY_LOG set every line a job says is also one line in that file, with the date, the time and
    the pid, and a log that cannot be written leaves the job alone."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "HEAVY_DIR": str(tmp_path / "heavy"), "HEAVY_FAKE_MACHINE": "50 0 50", "PYTHONPATH": SRC}
    log = tmp_path / "heavy.log"
    held = tmp_path / "heavy" / "slot"
    held.mkdir(parents=True)
    holder = subprocess.Popen(["sleep", "60"])
    try:
        (held / "who.json").write_text(json.dumps(
            {"chat": "a-chat", "what": "first", "pid": holder.pid, "since": "03:21", "at": time.time()}))
        waiter = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "b-chat", "second", "--", "true"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  env={**env, "HEAVY_LOG": str(log), "HEAVY_POLL": "0.2"})
        waits_saying(waiter, log, "waiting, the slot is held by a-chat: first")
        holder.terminate()
        holder.wait(timeout=60)
        out = waiter.communicate(timeout=120)[0]
    finally:
        holder.kill()
    lines = log.read_text().splitlines() if log.exists() else []
    assert any(f"pid={waiter.pid} waiting, the slot is held by a-chat: first" in ln for ln in lines), (lines, out)
    assert all(ln[:4].isdigit() and "T" in ln.split()[0] for ln in lines), f"each line starts with its date and time: {lines}"
    rc = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "b-chat", "third", "--", "true"],
                        capture_output=True, text=True,
                        env={**env, "HEAVY_LOG": str(tmp_path / "no-such-folder" / "x.log")}).returncode
    assert rc == 0, "a log that cannot be written never stops the job"


def _hold(state, what, pid, *extra, **env):
    return subprocess.run([sys.executable, "-m", "claude_ops.heavy", "hold", "t-chat", what, "--pid", str(pid), *extra],
                          capture_output=True, text=True, timeout=60,
                          env={**_heavy_env(state, HEAVY_POLL="0.2"), **env})


def test_hold_max_wait_gives_up_on_the_gate_and_withdraws_its_ask(tmp_path):
    """A job the machine's gate holds stops waiting after --max-wait seconds, exits 3 (the gate, not a holder),
    names the kind of reason, removes its ticket and tells HEAVY_HOOK `withdrawn`."""
    state, told = tmp_path / "heavy", tmp_path / "told"
    hook = tmp_path / "hook.sh"
    hook.write_text(f'#!/bin/bash\necho "$@" >> {told}\n')
    hook.chmod(0o755)
    sleeper = subprocess.Popen(["sleep", "600"])
    try:
        r = _hold(state, "short of memory", sleeper.pid, "--max-wait", "1", HEAVY_FAKE_MACHINE="3 2 50",
                  HEAVY_HOOK=str(hook))
        assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
        assert "gave up after" in r.stderr and "gate (memory)" in r.stderr, r.stderr
        gave = [ln for ln in r.stderr.splitlines() if "gave up after" in ln][-1]
        assert gave.endswith("; the biggest process is bigapp (pid 4242) at 3.2 GB, and 2.5 GB is wired"), gave
        waiting = [ln for ln in r.stderr.splitlines() if "heavy: waiting, " in ln]
        assert waiting and waiting[0].endswith("; the biggest process is bigapp (pid 4242) at 3.2 GB, and 2.5 GB is "
                                               "wired. A job that needs less memory can say so with --need-gb <GB> or "
                                               "HEAVY_NEED_GB, and then waits only until that much is free"), r.stderr
        assert not list((state / "queue").glob("*.json")), "its ticket goes with it"
        events = [ln.split()[0] for ln in told.read_text().splitlines()]
        assert events == ["asked", "withdrawn"], events
    finally:
        sleeper.kill()
        sleeper.wait()


def test_a_job_memory_holds_with_no_declared_need_is_told_how_to_declare_one_once(tmp_path):
    """The first waiting line about memory of a job that declared no need says how to declare one, with the peak
    of the last run of its name that exited 0. A job that declared its need is not told."""
    state = tmp_path / "heavy"
    (state / "done").mkdir(parents=True)
    for pid, rc, peak, end in ((11, 0, 0.05, 100.0), (12, 1, 0.01, 200.0)):
        (state / "done" / f"{pid}.json").write_text(json.dumps(
            {"chat": "t-chat", "what": "short of memory", "rc": rc, "peak_gb": peak, "minutes": 1.0, "end": end}))
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        r = _hold(state, "short of memory", sleeper.pid, "--max-wait", "1", HEAVY_FAKE_MACHINE="3 2 50")
        assert r.returncode == 3, (r.returncode, r.stderr)
        waiting = [ln for ln in r.stderr.splitlines() if "heavy: waiting, " in ln]
        assert waiting and waiting[0].endswith("and then waits only until that much is free (its last run under "
                                               "this name that exited 0 peaked at 0.05 GB)"), r.stderr
        assert r.stderr.count("--need-gb <GB>") == 1, r.stderr
        r = _hold(state, "short of memory", sleeper.pid, "--max-wait", "1", HEAVY_FAKE_MACHINE="0.6 2 50",
                  HEAVY_NEED_GB="1")
        assert r.returncode == 3 and "only 0.6 GB of memory free (needs 1)" in r.stderr, (r.returncode, r.stderr)
        assert "--need-gb <GB>" not in r.stderr, r.stderr
    finally:
        sleeper.kill()
        sleeper.wait()


def test_a_job_that_gives_up_at_once_has_still_said_why_it_waited(tmp_path):
    """The waiting line is said before the give-up check, so a job whose whole budget is gone on its first
    pass still says why it waited and how to declare a need. One pass reads the machine, the waiters, the
    turn order and the holder, and the memory cause costs about a second on its own, so on a loaded machine
    that pass can outlast a short --max-wait and the job gave up with no reason and no hint. --max-wait 0 is
    that case with the timing taken out, so the test holds the ORDER rather than a duration."""
    state = tmp_path / "heavy"
    (state / "done").mkdir(parents=True)
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        r = _hold(state, "short of memory", sleeper.pid, "--max-wait", "0", HEAVY_FAKE_MACHINE="3 2 50")
        waiting = [ln for ln in r.stderr.splitlines() if "heavy: waiting, " in ln]
        assert r.returncode == 3 and len(waiting) == 1, (r.returncode, len(waiting), r.stderr)
        assert "memory" in waiting[0] and "--need-gb <GB>" in r.stderr, r.stderr
    finally:
        sleeper.kill()
        sleeper.wait()


def test_hold_max_wait_gives_up_on_a_holder_with_another_code(tmp_path):
    """With room on the machine and the slot held by another job, the same wait ends with exit 4."""
    state = tmp_path / "heavy"
    first, second = subprocess.Popen(["sleep", "60"]), subprocess.Popen(["sleep", "60"])
    try:
        assert _hold(state, "first", first.pid).returncode == 0
        r = _hold(state, "second", second.pid, "--max-wait", "1")
        assert r.returncode == 4, (r.returncode, r.stdout, r.stderr)
        assert "holding the slot" in r.stderr and "gate (" not in r.stderr, r.stderr
        assert not list((state / "queue").glob("*.json"))
        assert json.loads((state / "slot" / "who.json").read_text())["pid"] == first.pid, "the holder is untouched"
    finally:
        for p in (first, second):
            p.kill()
            p.wait()


def test_a_give_up_the_caller_runs_after_says_so_and_not_gave_up():
    """A caller that runs the job anyway after a give-up (`--runs-without gate|any`) is told as one that stopped
    waiting and runs without the slot, so the log does not read as a failed job. `gate` covers only a give-up on
    the machine's gate, `any` covers a holder too, and without it the line is the old one."""
    from claude_ops import heavy as h
    on_gate = h.GaveUp(True, ["disk"], 60.4, "disk at 9.9% free (needs 10%)")
    on_holder = h.GaveUp(False, [], 61, "the slot is held by a build")
    assert h.gave_up_line("CI tests", on_gate) == (
        "CI tests gave up after 60 s, held by the machine's gate (disk): disk at 9.9% free (needs 10%)")
    for runs in ("gate", "any"):
        assert h.gave_up_line("CI tests", on_gate, runs) == (
            "CI tests stopped waiting after 60 s and runs without the slot, held by the machine's gate (disk): "
            "disk at 9.9% free (needs 10%)"), runs
    assert h.gave_up_line("CI tests", on_holder, "gate") == (
        "CI tests gave up after 61 s, held by another job holding the slot or the turn: the slot is held by a build")
    assert h.gave_up_line("CI tests", on_holder, "any") == (
        "CI tests stopped waiting after 61 s and runs without the slot, held by another job holding the slot or "
        "the turn: the slot is held by a build")


def test_hold_runs_without_gate_tells_a_gate_give_up_as_running_without_the_slot(tmp_path):
    """The flag reaches the line from the command, the exit code stays 3, and a word it does not know is usage."""
    state = tmp_path / "heavy"
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        r = _hold(state, "short of memory", sleeper.pid, "--max-wait", "1", "--runs-without", "gate",
                  HEAVY_FAKE_MACHINE="3 2 50")
        assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
        line = [ln for ln in r.stderr.splitlines() if "short of memory stopped waiting after" in ln]
        assert line and "and runs without the slot, held by the machine's gate (memory)" in line[-1], r.stderr
        assert "gave up after" not in r.stderr, r.stderr
        for bad in (["--runs-without", "sometimes"], ["--runs-with", "gate"]):
            assert _hold(state, "x", sleeper.pid, "--max-wait", "1", *bad).returncode == 2, bad
    finally:
        sleeper.kill()
        sleeper.wait()


def test_hold_max_wait_takes_the_slot_when_there_is_room_and_bad_values_are_usage(tmp_path):
    state = tmp_path / "heavy"
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        r = _hold(state, "free", sleeper.pid, "--max-wait", "30")
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert json.loads((state / "slot" / "who.json").read_text())["pid"] == sleeper.pid
        for bad in ("-1", "soon"):
            assert _hold(state, "x", sleeper.pid, "--max-wait", bad).returncode == 2
    finally:
        sleeper.kill()
        sleeper.wait()


def test_status_json_gives_the_machine_the_slot_and_each_waiters_reason_kind(tmp_path):
    """`status --json` is `status` as data. A waiter the gate holds has its reason kinds, the gate's words and the
    most memory it saw free, a waiter held only by the turn has gate null, and the machine is the reading used."""
    state = tmp_path / "heavy"
    holder, waiter = subprocess.Popen(["sleep", "60"]), subprocess.Popen(["sleep", "60"])
    try:
        assert _hold(state, "holds", holder.pid, HEAVY_FAKE_MACHINE="20 2 50").returncode == 0
        gated = subprocess.Popen(
            [sys.executable, "-m", "claude_ops.heavy", "hold", "t-chat", "needs room", "--pid", str(waiter.pid)],
            env={**_heavy_env(state, HEAVY_POLL="0.2"), "HEAVY_FAKE_MACHINE": "3 2 50"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # the waiter is a new python process, so poll for its ticket (a loaded machine starts it slowly)
            deadline, last = time.time() + 30, ""
            while True:
                r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "status", "--json"],
                                   capture_output=True, text=True, timeout=30,
                                   env={**_heavy_env(state), "HEAVY_FAKE_MACHINE": "3 2 50"})
                last = r.stdout + r.stderr
                assert r.returncode == 0, last
                data = json.loads(r.stdout)
                if any(w["gate"] for w in data["waiting"]):
                    break
                assert time.time() < deadline, f"no gated waiter within 30 s, last output: {last}"
                time.sleep(0.2)
            assert data["machine"] == {"free_gb": 3.0, "swap_gb": 2.0, "disk_free_pct": 50.0, "disk_free_gb": None,
                                       "pressure": "normal"}, data["machine"]
            assert data["short"]["kinds"] == ["memory"], data["short"]
            assert data["slot"]["what"] == "holds" and data["slot"]["pid"] == holder.pid
            assert data["past_turn"] == [] and data["failing"] == []
            (w,) = data["waiting"]
            assert w["position"] == 1 and w["what"] == "needs room" and w["pid"] == waiter.pid
            assert w["gate"]["kinds"] == ["memory"] and "only 3.0 GB of memory free" in w["gate"]["words"], w
            assert w["gate"]["most_free_gb"] == 3.0 and w["gate"]["held_s"] >= 0
        finally:
            gated.kill()
            gated.wait()
        # nothing waits and nothing holds, the reading is roomy
        for p in (holder, waiter):
            p.kill()
            p.wait()
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "status", "--json"], capture_output=True,
                           text=True, timeout=30, env=_heavy_env(state))
        data = json.loads(r.stdout)
        assert data["slot"] is None and data["waiting"] == [] and data["short"] == {"kinds": [], "words": ""}
    finally:
        for p in (holder, waiter):
            p.kill()
            p.wait()


TOP_OUT = """Processes: 812 total, 4 running, 808 sleeping, 5390 threads
Load Avg: 17.20, 15.04, 12.33  CPU usage: 30.50% user, 25.21% sys, 44.28% idle
PhysMem: 31G used (13G wired, 11G compressor), 120M unused.

PID    COMMAND          MEM
429    fseventsd        16G+
"""


def test_the_biggest_process_and_the_wired_memory_are_read_from_top_and_vm_stat():
    """biggest_process takes the first row under top's PID COMMAND MEM header, with MEM as top wrote it, and
    wired_gb reads vm_stat's wired pages at its own page size, in GB as machine() counts free memory."""
    from claude_ops import heavy as h
    assert h.biggest_process(TOP_OUT) == (429, "fseventsd", "16G+")
    assert h.biggest_process("PID COMMAND MEM\n31967 com.apple.Virtua 4111M\n") == (31967, "com.apple.Virtua", "4111M")
    assert h.biggest_process("") is None and h.biggest_process("PID COMMAND MEM\n") is None
    assert h._top_bytes("16G+") == 16 * 1024 ** 3 and h._top_bytes("512K") == 512 * 1024 and h._top_bytes("n/a") is None
    vm = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:  7000.\nPages wired down:  848389.\n"
    assert h.wired_gb(vm) == 13.9
    assert h.wired_gb("Pages free: 7000.\n") is None


def test_a_line_about_memory_names_the_standing_cause(monkeypatch):
    """A held note or line about memory or pressure ends with the biggest process and the wired memory, so its
    reader sees what keeps memory short. A reading that fails is said, and a line about swap or disk alone, or
    about another job, carries none."""
    from claude_ops import heavy as h
    monkeypatch.setenv("HEAVY_FAKE_CAUSE", "429 fseventsd 16G 13.9")
    assert h.standing_cause() == "the biggest process is fseventsd (pid 429) at 17.2 GB, and 13.9 GB is wired"
    assert h.cause_if_memory(["memory"]) == "; " + h.standing_cause()
    assert h.cause_if_memory({"pressure", "swap"}) == "; " + h.standing_cause()
    assert h.cause_if_memory(["swap", "disk"]) == "" and h.cause_if_memory([]) == ""
    note = h.held_note("only 4.1 GB of memory free (needs 6)", {"memory"}, 61, 4.4, 6.0, None, h.cause_if_memory({"memory"}))
    assert ("only 4.1 GB of memory free (needs 6); the biggest process is fseventsd (pid 429) at 17.2 GB, and 13.9 GB "
            "is wired. That is the machine") in note, note
    monkeypatch.setenv("HEAVY_FAKE_CAUSE", "")
    assert h.standing_cause() == "the biggest process could not be read, and the wired memory could not be read"
    monkeypatch.delenv("HEAVY_FAKE_CAUSE")
    monkeypatch.setenv("HEAVY_FAKE_MACHINE", "3 0 50")
    assert h.standing_cause() == "the biggest process could not be read, and the wired memory could not be read", \
        "a stand-in machine never reads the real one"


def test_a_cause_that_cannot_be_read_is_said_never_raised(monkeypatch):
    """With no top or vm_stat to run (another system, or a path that is gone), the cause says it could not be
    read, and the line about memory is still said."""
    from claude_ops import heavy as h
    monkeypatch.delenv("HEAVY_FAKE_CAUSE", raising=False)
    monkeypatch.delenv("HEAVY_FAKE_MACHINE", raising=False)
    real = h.subprocess.run

    def missing(cmd, *a, **k):
        if cmd[0] in ("/usr/bin/top", "/usr/bin/vm_stat", "/bin/ps"):
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        return real(cmd, *a, **k)
    monkeypatch.setattr(h.subprocess, "run", missing)
    assert h.standing_cause() == "the biggest process could not be read, and the wired memory could not be read"


@pytest.mark.skipif(sys.platform != "darwin", reason="top -l and vm_stat are macOS's")
def test_the_standing_cause_reads_this_machine(monkeypatch):
    """On macOS the cause is read from top and vm_stat: a process with its pid and size, and the wired memory.

    A loaded machine can keep top from answering inside _try_out's ten seconds, and standing_cause then says the
    process could not be read, which is the honest answer and not a fault. So the sentence must be one of the two
    honest shapes, and the parsing is proved on a reading of top's own, taken here: when that reading came back, it
    must name a process. Only when this machine's top answers nothing at all is the parse left unproved, and then
    the test says so rather than passing in silence."""
    from claude_ops import heavy as h
    monkeypatch.delenv("HEAVY_FAKE_CAUSE", raising=False)
    monkeypatch.delenv("HEAVY_FAKE_MACHINE", raising=False)
    said = h.standing_cause()
    read = r"the biggest process is .+ \(pid \d+\) at [\d.]+ GB"
    assert re.fullmatch(rf"(?:{read}|the biggest process could not be read), and [\d.]+ GB is wired", said), said
    out = h._try_out(["/usr/bin/top", "-l", "1", "-o", "mem", "-n", "1", "-stats", "pid,command,mem"])
    if not out:
        pytest.skip("top gave no answer within ten seconds on this machine, so its parsing is not proved here")
    assert h.biggest_process(out) is not None, out[-400:]


def _inside_a_hold(tmp_path, job, **extra):
    """A process that holds the slot with `hold` and then starts `job` (argv) as a heavy job of its own child, the
    shape of a CI step or of a daemon that takes the slot before it starts its work. Answers the holder's pid, the
    holder's output and exit code, and whether a sample of the job was written for the holder's pid while it ran."""
    state = tmp_path / "heavy"
    env = _heavy_env(state, **extra)
    go = tmp_path / "go"
    script = tmp_path / "holder.sh"
    script.write_text("#!/bin/bash\n"
                      f'while [ ! -e "{go}" ]; do sleep 0.05; done\n'
                      f'"{sys.executable}" -m claude_ops.heavy t-chat "inner job" "$@"\n')
    holder = subprocess.Popen(["bash", str(script), *job], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, env=env)
    sampled = False
    try:
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "hold", "t-chat", "a pass", "--pid",
                            str(holder.pid)], capture_output=True, text=True, timeout=60, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        go.touch()
        end = time.time() + 40
        while holder.poll() is None and time.time() < end:
            sampled = sampled or (state / "taking" / f"{holder.pid}.json").exists()
            time.sleep(0.1)
        out, _ = holder.communicate(timeout=60)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
    return holder.pid, out, holder.returncode, sampled, state


def test_a_job_inside_a_hold_keeps_its_own_max_hold_and_is_sampled_for_the_holder(tmp_path):
    """Nothing caps the work of a hold, so a heavy job started under one runs as any job does. It takes no slot and
    waits for no turn, is ended at its own --max-hold, is told the holder's pid as HEAVY_HELD, and writes its samples
    for the holder's pid, which it removes when it ends. Before, it ran its command directly and --max-hold did
    nothing."""
    pid, out, rc, sampled, state = _inside_a_hold(
        tmp_path, ["--max-hold", "0.03", "--", "bash", "-c", "echo held=$HEAVY_HELD; sleep 20"])
    assert rc == 124 and "ENDED inner job: it ran for its --max-hold of 0.03 min" in out, out
    assert "inside t-chat: a pass, which holds the slot, under its own memory cap" in out, out
    assert f"held={pid}" in out.splitlines(), out
    assert sampled and not (state / "taking" / f"{pid}.json").exists(), \
        f"samples for the holder's pid while it ran, and none after it ended: {sampled}"


def test_a_job_inside_a_hold_is_ended_at_its_own_memory_cap(tmp_path):
    """The memory cap holds inside a hold too: a job whose child takes 0.4 GB under a 0.2 GB cap is ended."""
    if sys.platform != "darwin":        # the cap reads proc_pid_rusage
        return
    pidfile = tmp_path / "child.pid"
    _pid, out, rc, _sampled, _state = _inside_a_hold(
        tmp_path, ["--", *_job_with_own_session_child(pidfile, gb="0.4")], HEAVY_MAX_GB="0.2", HEAVY_STOP_GRACE="2")
    stray = _pid_in(pidfile, timeout=1) if pidfile.exists() else None
    try:
        assert rc == 137 and "ENDED inner job" in out and "over the 0.2 GB cap" in out, out
        assert stray is None or _gone(stray), f"the child in its own session outlived the cap: {stray}"
    finally:
        if stray:
            _kill(stray)


def _old_file(path: Path, mb: float, days: float = 2) -> Path:
    """A file of `mb` MB of real (non-sparse) bytes, last changed `days` days ago."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(int(mb * 1024 * 1024)))
    then = time.time() - days * 86400
    os.utime(path, (then, then))
    return path


@pytest.mark.skipif(sys.platform != "darwin", reason="clones and the private size are APFS's")
def test_a_delete_is_priced_by_what_it_frees_and_a_clone_frees_nothing(tmp_path):
    """The size a disk line gives is what a delete would free now. A plain file frees its bytes. A copy made by
    cloning shares every byte with its original, so deleting either frees nothing, though both still show their
    full size. A file with a second name keeps its data under the other one, so deleting one name frees nothing."""
    from claude_ops import heavy as h
    plain = _old_file(tmp_path / "plain.bin", 4)
    st = plain.stat()
    assert h.freed_bytes(str(plain), st) == st.st_blocks * 512 >= 4 * 1024 * 1024, "a plain file frees its bytes"
    original = _old_file(tmp_path / "original.bin", 4)
    subprocess.run(["/bin/cp", "-c", str(original), str(tmp_path / "clone.bin")], check=True)
    for p in (original, tmp_path / "clone.bin"):
        assert p.stat().st_size == 4 * 1024 * 1024, "a clone still shows its full size"
        assert h.freed_bytes(str(p), p.stat()) == 0, "and frees nothing while its twin holds the same bytes"
    linked = _old_file(tmp_path / "linked.bin", 4)
    os.link(linked, tmp_path / "second-name.bin")
    assert h.freed_bytes(str(linked), linked.stat()) == 0, "a file with a second name frees nothing"


def test_where_the_private_size_cannot_be_read_a_file_is_priced_by_its_blocks(monkeypatch, tmp_path):
    """Another system, or a file macOS will not describe, is priced by the blocks it holds, never by a guess."""
    from claude_ops import heavy as h
    monkeypatch.setattr(h, "_private_size", lambda path: None)
    f = _old_file(tmp_path / "f.bin", 1)
    assert h.freed_bytes(str(f), f.stat()) == f.stat().st_blocks * 512


def test_the_jobs_own_files_are_the_largest_old_ones_it_could_free(monkeypatch, tmp_path):
    """own_files names the files a delete would free the most from, largest first and at most OWN_FILES, among
    those unchanged for OWN_FILES_AGE_H hours and freeing OWN_FILES_MIN_MB. It reads nested folders, never follows
    a link, and reads a file it meets twice (two folders that overlap) once."""
    from claude_ops import heavy as h
    monkeypatch.setattr(h, "OWN_FILES_MIN_MB", 1)
    monkeypatch.setattr(h, "OWN_FILES", 3)
    job = tmp_path / "job"
    for name, mb in (("a.json", 5), ("runs/b.json", 4), ("runs/deep/c.json", 3), ("d.json", 2)):
        _old_file(job / name, mb)
    _old_file(job / "fresh.json", 6, days=0)            # still being written: not named
    _old_file(job / "small.json", 0.5)                  # under the floor: not named
    elsewhere = _old_file(tmp_path / "elsewhere" / "big.bin", 8)
    (job / "link.bin").symlink_to(elsewhere)            # a link to a file outside: never followed
    (job / "linked-dir").symlink_to(elsewhere.parent)
    alias = tmp_path / "alias"
    alias.symlink_to(job)                               # the same folder reached by a second path: read once
    files, complete = h.own_files([str(job), str(alias)])
    assert complete
    assert [os.path.relpath(p, job) for p, _ in files] == ["a.json", "runs/b.json", "runs/deep/c.json"], files
    assert [round(n / 1024 / 1024) for _, n in files] == [5, 4, 3]


def test_a_look_that_runs_out_of_time_says_so(monkeypatch, tmp_path):
    """A look through a large folder stops at its budget, and the words say a larger file may be missed rather
    than presenting what was read as all there is."""
    from claude_ops import heavy as h
    monkeypatch.setattr(h, "OWN_FILES_MIN_MB", 1)
    _old_file(tmp_path / "job" / "a.json", 2)
    files, complete = h.own_files([str(tmp_path / "job")], budget_s=-1)
    assert files == [] and complete is False
    words = h.own_files_words([str(tmp_path / "job")], (files, complete))
    assert "the look stopped after" in words and "may be missed" in words, words


def test_a_disk_line_names_the_files_and_says_nothing_is_deleted(monkeypatch, tmp_path):
    """The words give each file's path in the job's folder and what deleting it would free, say that nothing is
    deleted, name a swap file as the system's own, and say plainly when no file of the job's would free enough."""
    from claude_ops import heavy as h
    job = str(tmp_path / "job")
    found = ([(os.path.join(job, "runs", "a.json"), 2_300_000_000), ("/System/Volumes/VM/swapfile3", 1_073_741_824),
              ("/path/to/other/c.json", 450_000_000)], True)
    words = h.own_files_words([job], found)
    assert words == (f". The job's own files unchanged for 24 hours that would free the most if deleted, in {job}: "
                     "runs/a.json 2.3 GB, /System/Volumes/VM/swapfile3 1.1 GB (the system's own swap or sleep "
                     "file, never to remove), /path/to/other/c.json 450 MB. Nothing is deleted"), words
    assert h.own_files_words([job], ([], True)) == (f". No file in {job} unchanged for 24 hours would free 100 MB or "
                                                     "more if deleted")
    assert h.own_files_words([], ([], True)) == "", "no folder to look in says nothing"
    assert h.is_swap_file("/private/var/vm/sleepimage") and h.is_swap_file("/path/to/swapfile12")
    assert not h.is_swap_file("/path/to/swapfiles.txt") and not h.is_swap_file("/System/Volumes/VMware/a")


def test_only_a_wait_on_the_disk_names_the_files(monkeypatch, tmp_path):
    """Disk and swap are the reasons a delete would ease. A wait for memory, pressure or a holder names none."""
    from claude_ops import heavy as h
    monkeypatch.setattr(h, "own_files_words", lambda folders=None, found=None: ". NAMED")
    assert h.files_if_disk(["disk"]) == ". NAMED" and h.files_if_disk({"swap", "memory"}) == ". NAMED"
    assert h.files_if_disk(["memory", "pressure"]) == "" and h.files_if_disk([]) == ""


def test_the_jobs_folders_are_where_it_runs_and_what_it_names(monkeypatch, tmp_path):
    """The job's own folders are the one it runs in and each one HEAVY_OWN_DIRS names, each once, a missing one
    left out. A stand-in machine reads only the named ones, so a test never looks through the folder it runs from."""
    from claude_ops import heavy as h
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    monkeypatch.chdir(a)
    monkeypatch.delenv("HEAVY_FAKE_MACHINE", raising=False)
    monkeypatch.setenv("HEAVY_OWN_DIRS", os.pathsep.join([str(b), str(a), str(tmp_path / "gone")]))
    real_a, real_b = os.path.realpath(a), os.path.realpath(b)
    assert h.own_folders() == [real_a, real_b], "the folder it runs in first, and a named one that is the same once"
    monkeypatch.setenv("HEAVY_FAKE_MACHINE", "20 2 5 1 10")
    assert h.own_folders() == [real_b, real_a]
    monkeypatch.delenv("HEAVY_OWN_DIRS")
    assert h.own_folders() == []


def test_a_job_held_for_disk_is_told_its_own_files_once(tmp_path):
    """End to end. A job the gate holds for disk names, in its first waiting line, the files of its own that would
    free the most if deleted, and says it once in the whole wait."""
    state, job = tmp_path / "heavy", tmp_path / "job"
    _old_file(job / "results" / "run-1.json", 3)
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        r = _hold(state, "short of disk", sleeper.pid, "--max-wait", "1", HEAVY_FAKE_MACHINE="20 2 5 1 10",
                  HEAVY_OWN_DIRS=str(job), HEAVY_OWN_FILES_MIN_MB="1")
        assert r.returncode == 3, (r.returncode, r.stderr)
        waiting = [ln for ln in r.stderr.splitlines() if "heavy: waiting, " in ln]
        assert waiting and "disk at 10 GB free (needs 20 GB)" in waiting[0], r.stderr
        assert f"would free the most if deleted, in {job}: results/run-1.json 3 MB. Nothing is deleted" in waiting[0], \
            waiting[0]
        assert sum("would free the most" in ln for ln in r.stderr.splitlines()) == 1, r.stderr
    finally:
        sleeper.kill()
        sleeper.wait()


# ---------------------------------------------------------------- start when it can finish


def _run_rec(what, how, least, end, chat="c", load=None):
    """A finished-job record as remember() writes one, with only the fields these rules read."""
    return {"chat": chat, "what": what, "how": how, "least_free_gb": least, "end": end,
            "most_load": load}


def test_the_bar_is_the_least_room_a_successful_run_got_through_with():
    """The LEAST, never the average: the bar has to be one every successful run cleared.

    An average would sit above half of them, so the job would be held out of conditions it has
    already finished in, which is the failure this rule exists to prevent.
    """
    from claude_ops import heavy as h
    recs = [_run_rec("deploy", None, 6.0, 100), _run_rec("deploy", None, 4.0, 90),
            _run_rec("deploy", None, 11.0, 80)]
    assert h.survived_on(recs, "c", "deploy") == 4.0
    # and a failed run's reading is not evidence of what succeeds
    recs.append(_run_rec("deploy", "exit 1", 0.2, 110))
    assert h.survived_on(recs, "c", "deploy") == 4.0, "a failed run must not lower the bar"
    # another job's runs are not this job's evidence
    assert h.survived_on(recs, "c", "other") is None


def test_no_recorded_reading_is_not_a_bar_of_zero():
    """None and 0.0 must not read the same. None means nothing measured, which licenses nothing."""
    from claude_ops import heavy as h
    assert h.survived_on([_run_rec("d", None, None, 1)], "c", "d") is None
    assert h.survived_on([_run_rec("d", None, 0.0, 1)], "c", "d") == 0.0


def test_only_the_newest_run_decides_whether_a_job_is_retrying():
    """A job that starved once and has since finished needs no protecting.

    Reading any past failure as current is how a job stays held long after the cause has gone.
    """
    from claude_ops import heavy as h
    starved = _run_rec("deploy", "ended at its --max-hold", 1.0, 100)
    later_ok = _run_rec("deploy", None, 5.0, 200)
    assert h.starved_last_time([starved], "c", "deploy") is True
    assert h.starved_last_time([starved, later_ok], "c", "deploy") is False, "it finished since"
    # the same two records in either order must give the same answer: the record's own time decides,
    # never its place in the list, which is whatever order the folder happened to be read in
    assert h.starved_last_time([later_ok, starved], "c", "deploy") is False, "order is not time"
    older_ok = _run_rec("deploy", None, 5.0, 50)
    assert h.starved_last_time([older_ok, starved], "c", "deploy") is True, "the starved run is newer here"
    assert h.starved_last_time([starved, older_ok], "c", "deploy") is True, "and in either order"
    assert h.starved_last_time([], "c", "deploy") is False
    # a different failure is not this one
    assert h.starved_last_time([_run_rec("deploy", "exit 2", 1.0, 100)], "c", "deploy") is False


def test_a_job_waits_only_for_the_room_its_own_runs_needed():
    from claude_ops import heavy as h
    ok = _run_rec("deploy", None, 4.0, 90)
    starved = _run_rec("deploy", "ended at its --max-hold", 1.0, 200)
    held = h.cannot_finish_yet("c", "deploy", 2.0, [ok, starved])
    assert held and "at least 4 GB free" in held and "2 GB now" in held, held
    assert "--again" in held, "the way past it is named in the line that holds it"
    # at the bar and above it, it starts
    assert h.cannot_finish_yet("c", "deploy", 4.0, [ok, starved]) is None
    assert h.cannot_finish_yet("c", "deploy", 9.9, [ok, starved]) is None


def test_nothing_known_about_a_job_means_it_starts():
    """⛔ The direction that matters most. Holding on an absence holds for ever, because only a run
    can produce the reading that would release it."""
    from claude_ops import heavy as h
    starved = _run_rec("deploy", "ended at its --max-hold", 1.0, 200)
    assert h.cannot_finish_yet("c", "deploy", 0.1, []) is None, "no history at all"
    assert h.cannot_finish_yet("c", "deploy", 0.1, [starved]) is None, "starved, but no successful reading"
    assert h.cannot_finish_yet("c", "deploy", 0.1, [_run_rec("other", None, 5.0, 1), starved]) is None


def test_a_job_whose_last_run_finished_is_never_held_by_this_rule():
    """However little is free. A short machine is the gate's business, not this rule's, and saying it
    twice would hold an ordinary job for a reason that is not about it."""
    from claude_ops import heavy as h
    recs = [_run_rec("deploy", None, 8.0, 100), _run_rec("deploy", None, 8.0, 300)]
    assert h.cannot_finish_yet("c", "deploy", 0.01, recs) is None


def test_a_retry_keeps_its_slot_so_nothing_big_starts_beside_it():
    """Giving the slot up is what let the machine fill under it last time."""
    from claude_ops import heavy as h
    long_held = {"pid": os.getpid(), "at": time.time() - (h.TURN_MIN + 10) * 60}
    assert h.past_turn(long_held) is True, "an ordinary job past its turn gives the slot up"
    assert h.past_turn({**long_held, "protect": True}) is False, "a retry does not"
    assert h.past_turn({**long_held, "protect": False}) is True
    assert h.past_turn(None) is False


def test_the_history_folder_is_durable_and_an_isolated_caller_keeps_one_folder():
    """Two directions, because each one wrong is its own damage: a caller's own state reaching the
    durable folder, or the durable folder being a temporary one."""
    out = subprocess.run(
        [sys.executable, "-c",
         "import claude_ops.heavy as h; print(h.DONE); print(h.SLOT)"],
        capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": SRC, "HEAVY_DIR": "/tmp/a-caller-of-its-own"})
    done, slot = out.stdout.split()
    assert done == "/tmp/a-caller-of-its-own/done", done
    assert slot == "/tmp/a-caller-of-its-own/slot", slot

    env = {k: v for k, v in os.environ.items() if k not in ("HEAVY_DIR", "HEAVY_HISTORY")}
    out = subprocess.run(
        [sys.executable, "-c",
         "import claude_ops.heavy as h; print(h.DONE); print(h.SLOT)"],
        capture_output=True, text=True, env={**env, "PYTHONPATH": SRC})
    done, slot = out.stdout.split()
    assert not done.startswith("/tmp/"), f"what a job has taken must outlive a restart: {done}"
    assert slot.startswith("/tmp/"), f"a slot names a live process and must not: {slot}"

    # ⛔ the case a real caller is in: its own state folder AND a history it wants kept. Without this
    # a caller that sets HEAVY_DIR keeps a history inside it, so naming HEAVY_HISTORY has to be the
    # way out, and it has to win over HEAVY_DIR rather than be ignored beside it.
    out = subprocess.run(
        [sys.executable, "-c", "import claude_ops.heavy as h; print(h.DONE); print(h.SLOT)"],
        capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": SRC, "HEAVY_DIR": "/tmp/a-caller-of-its-own",
             "HEAVY_HISTORY": "/not-a-temporary-place/kept"})
    done, slot = out.stdout.split()
    assert done == "/not-a-temporary-place/kept/done", done
    assert slot == "/tmp/a-caller-of-its-own/slot", f"its volatile state stays where it put it: {slot}"


@pytest.mark.parametrize("argv, wanted", [
    (["--need-gb", "1", "t-chat", "order", "--", "true"], "I read --need-gb where one of them belongs"),
    (["t-chat", "--need-gb", "1", "order", "--", "true"], "I read --need-gb where one of them belongs"),
    (["t-chat", "job", "true"], "comes after a --"),
    (["t-chat", "job", "--"], "no command after the --"),
    (["t-chat", "job", "--max-hold", "soon", "--", "true"], "--max-hold takes a number of minutes over 0, not soon"),
    (["t-chat", "job", "--max-hold", "0", "--", "true"], "--max-hold takes a number of minutes over 0, not 0"),
    (["t-chat", "job", "--max-wait", "-1", "--", "true"], "--max-wait takes a number of seconds from 0, not -1"),
    (["t-chat", "job", "--need-gb", "--", "true"], "--need-gb takes a value"),
    (["t-chat", "job", "--fast", "--", "true"], "--fast is not an option"),
    (["hold", "t-chat", "job"], "hold is not written like that"),
    ([], "nothing was asked"),
])
def test_a_refused_line_says_what_it_wanted(argv, wanted, tmp_path):
    r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", *argv], capture_output=True, text=True, timeout=60,
                       env=_heavy_env(tmp_path / "heavy"))
    assert r.returncode == 2 and wanted in r.stderr and "usage: claude-ops heavy" in r.stderr, r.stderr


def test_a_job_with_max_wait_leaves_the_queue_and_is_not_run(tmp_path):
    """A job without a deadline stood first in the queue for 80 minutes while the machine held every job, and a
    watcher reported it as stuck. It can say how long it waits, 0 for one look."""
    state, ran = tmp_path / "heavy", tmp_path / "ran"

    def job(wait, machine):
        return subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "job", "--max-wait", wait, "--",
                               "touch", str(ran)], capture_output=True, text=True, timeout=60,
                              env={**_heavy_env(state, HEAVY_POLL="0.2"), "HEAVY_FAKE_MACHINE": machine})
    r = job("0", "3 2 50")
    out = r.stdout + r.stderr
    assert r.returncode == 75 and "The job was not run" in out and "memory" in out, out
    assert not ran.exists() and not (state / "slot").exists(), "nothing ran and no slot was taken"
    assert not [p for p in state.rglob("*") if p.parent.name == "queue"], "and its ticket is gone"
    r = job("0", "50 0 50")
    assert r.returncode == 0 and ran.exists(), f"with room it runs at once: {r.stdout + r.stderr}"
