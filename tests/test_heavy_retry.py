"""A job ended at its --max-hold starts again only once the machine is about as free as during its runs that
finished, keeps the slot to its end once it runs, and the history it is judged by outlives an emptied HEAVY_DIR.

Every machine reading here is a stand-in (machine() and load_now() replaced, or HEAVY_FAKE_MACHINE and
HEAVY_FAKE_LOAD for a process), and each held direction is checked just inside and just outside its figure.
"""
import importlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import claude_ops

#: the package under test, for the child processes: an installed claude-ops elsewhere must not answer
SRC = str(Path(claude_ops.__file__).resolve().parents[1])
#: how a done record says its run was ended at its --max-hold (the words run() keeps)
ENDED = "its --max-hold of 30 min"


def _fresh(monkeypatch, tmp_path, **extra):
    """claude_ops.heavy imported again with its own live folder and history folder, and nothing else of HEAVY_*
    from the caller's environment. Every process reads as started at the epoch, so a holder record written
    hours back for a process the test has just started is still that job (same_job)."""
    for k in [k for k in os.environ if k.startswith("HEAVY_")]:
        monkeypatch.delenv(k)
    base = {"HEAVY_DIR": str(tmp_path / "heavy"), "HEAVY_STATE_DIR": str(tmp_path / "kept"),
            "HEAVY_MIN_FREE_GB": "6", "HEAVY_POLL": "0.05", "HEAVY_FAKE_STARTED": "0"}
    for k, v in {**base, **extra}.items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("claude_ops.heavy", None)
    return importlib.import_module("claude_ops.heavy")


@pytest.fixture(autouse=True)
def _forget_module():
    yield
    sys.modules.pop("claude_ops.heavy", None)     # the tests after import it again with their own folders


def rec(what, end, rc=0, ended=None, load=None, room=None, peak=1.0, chat="t-chat"):
    """A done record as remember() writes it, with the machine it ran on when `load` is given."""
    r = {"chat": chat, "what": what, "rc": rc, "ended": ended, "end": end, "peak_gb": peak,
         "minutes": 30.0 if ended else 12.0}
    if load is not None:
        r.update(most_load_per_core=load, least_room_gb=room, cores=10)
    return r


def keep(h, *records):
    """Write `records` into the history folder, one file each, oldest first."""
    h.DONE.mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(records):
        (h.DONE / f"{1000 + i}.json").write_text(json.dumps(r))


def roomy():
    return 20.0, 2.0, 50.0, 1.0, 500.0


def test_a_retry_waits_for_the_busiest_machine_its_finished_runs_had_and_starts_at_it(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    runs = [rec("deploy", 1, load=3.0, room=12.0, peak=2.5), rec("deploy", 2, load=4.0, room=8.0, peak=2.0),
            rec("deploy", 3, rc=124, ended=ENDED, load=9.0, room=2.0)]
    wait = h.retry_wait("t-chat", "deploy", records=runs)
    # the busiest finished run and a tenth of slack: 4.0 a core becomes 4.4, the least room 8 GB becomes 7.2
    assert wait == {"load_per_core": 4.4, "free_gb": 7.2, "runs": 2, "minutes": 30.0}, wait
    assert not h.retry_holds(wait, 44.0, 10, 20), "at the figure exactly it starts"
    assert h.retry_holds(wait, 44.1, 10, 20), "just over it, it waits"
    assert not h.retry_holds(wait, 43.9, 10, 20), "just under it, it starts"
    assert not h.retry_holds(wait, 10.0, 10, 7.2) and h.retry_holds(wait, 10.0, 10, 7.1), "the memory, both sides"
    # a load the system did not give holds nothing, and the memory still counts
    assert not h.retry_holds(wait, float("nan"), 10, 7.2) and h.retry_holds(wait, float("nan"), 10, 7.1)
    words = h.retry_words(wait, 90.0, 10, 3.0)
    assert ("the 1-minute load is 90 (9 a core over 10 cores) and it waits for 44 (4.4 a core) or less, and 3 GB "
            "of memory is free where it waits for 7.2 GB") in words, words
    assert "during its 2 newest runs that finished" in words and words.endswith("--again starts it now"), words


def test_a_retry_never_waits_for_more_than_a_job_can_use(monkeypatch, tmp_path):
    """A job that once finished on an idle machine with 30 GB of room would otherwise wait for that machine
    again. The load it waits for is never under one a core, and the memory never over its peak plus the floor."""
    h = _fresh(monkeypatch, tmp_path)
    wait = h.retry_wait("t-chat", "deploy", records=[rec("deploy", 1, load=0.2, room=30.0, peak=2.5),
                                                       rec("deploy", 2, rc=124, ended=ENDED)])
    assert wait["load_per_core"] == 1.0 and wait["free_gb"] == 8.5, wait
    assert not h.retry_holds(wait, 10.0, 10, 8.5) and h.retry_holds(wait, 10.1, 10, 8.5)
    assert h.retry_holds(wait, 10.0, 10, 8.4)


def test_only_the_newest_finished_runs_set_the_figures(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path, HEAVY_RETRY_RUNS="1")
    wait = h.retry_wait("t-chat", "deploy", records=[rec("deploy", 1, load=6.0, room=12.0),
                                                       rec("deploy", 2, load=2.0, room=12.0),
                                                       rec("deploy", 3, rc=124, ended=ENDED)])
    assert wait["load_per_core"] == 2.2 and wait["runs"] == 1, f"the older, busier run is past the newest one: {wait}"


def test_with_no_finished_run_on_record_a_retry_waits_for_the_default_and_says_so(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    old = rec("deploy", 1)                              # it finished, but before the machine was kept
    starved = rec("deploy", 2, rc=124, ended=ENDED)
    wait = h.retry_wait("t-chat", "deploy", records=[old, starved])
    assert wait == {"load_per_core": 1.0, "free_gb": 6.0, "runs": 0, "minutes": 30.0}, wait
    assert h.retry_wait("t-chat", "deploy", need=2.0, records=[starved])["free_gb"] == 2.0, \
        "with a declared need it waits for what its gate asks"
    assert not h.retry_holds(wait, 10.0, 10, 6.0) and h.retry_holds(wait, 10.1, 10, 6.0)
    assert h.retry_holds(wait, 10.0, 10, 5.9)
    assert "by default, since no run of it has finished on record" in h.retry_words(wait, 10.1, 10, 6.0)


def test_a_success_or_any_other_failure_clears_the_wait(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    starved = rec("deploy", 1, rc=124, ended=ENDED)
    assert h.retry_wait("t-chat", "deploy", records=[starved]) is not None
    assert h.retry_wait("t-chat", "deploy", records=[starved, rec("deploy", 2, load=3.0, room=9.0)]) is None, \
        "a run that finished clears it"
    assert h.retry_wait("t-chat", "deploy", records=[starved, rec("deploy", 2, rc=7)]) is None, \
        "an exit code is never held"
    cap = rec("deploy", 2, rc=137, ended="9.1 GB, over the 8 GB cap")
    assert h.retry_wait("t-chat", "deploy", records=[starved, cap]) is None, \
        "nor a run over the memory cap, which takes the same memory on an idle machine"
    assert h.retry_wait("o-chat", "deploy", records=[starved]) is None, "another chat's job of that name is another job"
    assert h.retry_wait("t-chat", "deploy", records=[]) is None
    # a repeated exit code keeps the warning it had, and a repeated --max-hold end says what its next start does
    assert "Running it again unchanged will fail the same way" in h.repeat_line(
        {"what": "deploy", "how": "exit 7", "count": 3, "first": 0, "last": 600})
    assert "Its next start waits until the machine is about as free" in h.repeat_line(
        {"what": "deploy", "how": h.STARVED, "count": 3, "first": 0, "last": 600})


def test_a_held_retry_starts_the_moment_the_machine_is_as_free_and_its_chat_is_told_once(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    keep(h, rec("deploy", 1, load=4.0, room=10.0, peak=2.0), rec("deploy", 2, rc=124, ended=ENDED))
    said, told, calls = [], [], []
    monkeypatch.setattr(h, "say", said.append)
    monkeypatch.setattr(h, "notify", lambda chat, text: told.append((chat, text)) or True)
    monkeypatch.setattr(h, "machine", roomy)
    loads = [(90.0, 10), (60.0, 10), (44.1, 10), (44.0, 10)]      # held, held, just over, at the figure

    def load_now():
        calls.append(1)
        return loads[min(len(calls), len(loads)) - 1]
    monkeypatch.setattr(h, "load_now", load_now)
    began = time.time()
    assert h.wait_turn("t-chat", "deploy", os.getpid(), max_hold=30, tell=True)
    assert len(calls) == 4, f"it started at the first reading at its figure, and not before ({len(calls)})"
    waiting = [s for s in said if s.startswith("waiting")]
    assert len(waiting) == 1, f"one line while the same thing holds it, not one a reading: {said}"
    assert "its last run was ended at its --max-hold after 30 min" in waiting[0], waiting
    assert "the 1-minute load is 90 (9 a core over 10 cores) and it waits for 44 (4.4 a core)" in waiting[0], waiting
    assert len(told) == 1 and told[0][0] == "t-chat" and "deploy waits to start" in told[0][1], told
    slot = h.holder()
    assert slot["pid"] == os.getpid()
    # A RETRY IS NOT JOINED, and only until its own --max-hold and the time a stop may take
    bound = 30 * 60 + h.CHECK + 2 * h.STOP_GRACE
    assert began + bound <= slot["protect_until"] <= time.time() + bound, slot
    h.release(os.getpid())


def test_again_starts_a_retry_at_once_and_it_still_keeps_the_slot(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    keep(h, rec("deploy", 1, rc=124, ended=ENDED))
    said = []
    monkeypatch.setattr(h, "say", said.append)
    monkeypatch.setattr(h, "machine", roomy)
    monkeypatch.setattr(h, "load_now", lambda: (90.0, 10))
    with pytest.raises(h.GaveUp) as g:                  # without --again the busy machine holds it
        h.wait_turn("t-chat", "deploy", os.getpid(), max_hold=30, max_wait=0.3)
    assert g.value.kinds == ["retry"] and g.value.gate, (g.value.kinds, g.value.why)
    said.clear()
    assert h.wait_turn("t-chat", "deploy", os.getpid(), max_hold=30, again=True, max_wait=5)
    assert any("--again starts it without waiting" in s for s in said), said
    assert not any(s.startswith("waiting") for s in said), said
    assert h.protected(h.holder()), "a retry started with --again is still a retry"
    h.release(os.getpid())


@pytest.mark.parametrize("last", [rec("deploy", 3, load=3.0, room=9.0), rec("deploy", 3, rc=7)],
                         ids=["finished", "exit code"])
def test_after_a_success_or_an_exit_code_the_next_start_is_not_held_or_kept(monkeypatch, tmp_path, last):
    h = _fresh(monkeypatch, tmp_path)
    keep(h, rec("deploy", 1, rc=124, ended=ENDED), last)
    monkeypatch.setattr(h, "say", lambda _msg: None)
    monkeypatch.setattr(h, "machine", roomy)
    monkeypatch.setattr(h, "load_now", lambda: (90.0, 10))
    assert h.wait_turn("t-chat", "deploy", os.getpid(), max_hold=30, max_wait=5)
    assert not h.protected(h.holder()), "a job whose last run did not end at its --max-hold is no retry"
    h.release(os.getpid())


@pytest.mark.parametrize("protect_in, joined", [(3600, False), (-1, True), (None, True)],
                         ids=["retry", "retry whose bound just passed", "ordinary job"])
def test_a_retry_past_its_turn_is_not_joined_while_an_ordinary_job_is(monkeypatch, tmp_path, protect_in, joined):
    h = _fresh(monkeypatch, tmp_path)
    said = []
    monkeypatch.setattr(h, "say", said.append)
    monkeypatch.setattr(h, "machine", roomy)
    monkeypatch.setattr(h, "load_now", lambda: (1.0, 10))
    other = subprocess.Popen(["sleep", "60"])
    try:
        h.SLOT.mkdir(parents=True)
        now = time.time()
        (h.SLOT / "who.json").write_text(json.dumps(
            {"chat": "o-chat", "what": "deploy", "pid": other.pid, "since": "01:00", "at": now - 2 * 3600,
             "protect_until": None if protect_in is None else now + protect_in}))
        if joined:
            assert h.wait_turn("t-chat", "tests", os.getpid(), max_wait=5)
            assert any("past its turn" in s and "this job starts beside it" in s for s in said), said
            h.release(os.getpid())
        else:
            with pytest.raises(h.GaveUp) as g:
                h.wait_turn("t-chat", "tests", os.getpid(), max_wait=0.5)
            assert not g.value.gate and "keeps the slot to its end" in g.value.why, g.value.why
            assert h.holder()["pid"] == other.pid, "the retry still holds the slot"
            slot = h.status_data()["slot"]
            assert slot["past_turn"] and slot["protected_until"] == pytest.approx(now + 3600), slot
    finally:
        other.kill()
        other.wait()


def test_a_hold_that_gives_up_on_a_retry_wait_exits_5_and_does_not_run_without_the_slot(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    keep(h, rec("deploy", 1, rc=124, ended=ENDED))
    said = []
    monkeypatch.setattr(h, "say", said.append)
    monkeypatch.setattr(h, "machine", roomy)
    monkeypatch.setattr(h, "load_now", lambda: (10.1, 10))       # just over the default of one a core
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        pid = str(os.getpid())
        assert h.main(["hold", "t-chat", "deploy", "--pid", pid, "--max-wait", "0.3",
                       "--runs-without", "gate"]) == h.EXIT_HELD_RETRY == 5
        assert said[-1].startswith("deploy gave up after"), said[-1]
        assert "its wait for the machine to be as free as during its runs that finished" in said[-1], said[-1]
        monkeypatch.setattr(h, "load_now", lambda: (10.0, 10))   # at the default exactly, it takes the slot
        assert h.main(["hold", "t-chat", "deploy", "--pid", pid, "--max-wait", "5"]) == 0
        h.release(os.getpid())
    finally:
        for s, f in saved.items():
            signal.signal(s, f)


def test_the_history_outlives_an_emptied_live_folder(monkeypatch, tmp_path):
    h = _fresh(monkeypatch, tmp_path)
    assert h.DONE.parent == h.PEAKS.parent == tmp_path / "kept" and h.SLOT.parent == tmp_path / "heavy"
    h.SLOT.mkdir(parents=True)
    h.remember("t-chat", "deploy", 124, 1.0, 30.0, ENDED,
               seen={"most_load_per_core": 9.0, "least_room_gb": 2.0, "cores": 10})
    keep(h, *[rec("flaky", n, rc=7) for n in (1, 2, 3)])
    h.judge_need("t-chat", "deploy", 1.0, 2.0)          # a peak over its need, kept for the name's next run
    shutil.rmtree(tmp_path / "heavy")                    # a restart that empties /tmp
    sys.modules.pop("claude_ops.heavy", None)
    h = importlib.import_module("claude_ops.heavy")
    assert h.retry_wait("t-chat", "deploy") is not None, "the retry still waits after the restart"
    assert h.kept_peak("deploy") == 2.0, "the name's next run still asks the peak it took"
    assert [(s["what"], s["count"]) for s in h.streaks(h.done_jobs())] == [("flaky", 3)], "and the repeat count stays"
    [mine] = [r for r in h.done_jobs() if r["what"] == "deploy"]
    assert (mine["most_load_per_core"], mine["least_room_gb"], mine["cores"]) == (9.0, 2.0, 10), mine


def test_history_an_older_version_kept_in_the_live_folder_moves_to_the_kept_one(monkeypatch, tmp_path):
    old_done, old_peaks = tmp_path / "heavy" / "done", tmp_path / "heavy" / "peaks"
    old_done.mkdir(parents=True)
    old_peaks.mkdir(parents=True)
    (old_done / "41.json").write_text(json.dumps(rec("deploy", 1, rc=124, ended=ENDED)))
    (old_done / "42.json").write_text(json.dumps(rec("older copy", 2)))
    h = _fresh(monkeypatch, tmp_path)
    keep(h)
    (h.DONE / "42.json").write_text(json.dumps(rec("kept copy", 3)))
    (old_peaks / h._peak_file("deploy").name).write_text(json.dumps({"peak_gb": 3.0}))
    assert sorted(r["what"] for r in h.done_jobs()) == ["deploy", "kept copy"], "a record already kept wins"
    assert h.kept_peak("deploy") == 3.0
    assert not old_done.exists() and not old_peaks.exists(), "the old folders go once they are empty"


def test_the_history_folder_follows_xdg_state_home_by_default(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    monkeypatch.delenv("HEAVY_STATE_DIR")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    sys.modules.pop("claude_ops.heavy", None)
    h = importlib.import_module("claude_ops.heavy")
    assert h.DONE == tmp_path / "state" / "claude-ops" / "heavy" / "done", h.DONE


def test_through_the_command_line_a_starved_job_waits_until_the_load_is_back_to_its_finished_runs(tmp_path):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "HEAVY_DIR": str(tmp_path / "heavy"), "HEAVY_STATE_DIR": str(tmp_path / "kept"), "PYTHONPATH": SRC,
           "HEAVY_FAKE_MACHINE": "20 2 50", "HEAVY_POLL": "0.2", "HEAVY_CHECK": "0.1", "HEAVY_STOP_GRACE": "1"}

    def heavy(load, *args, timeout=60):
        r = subprocess.run([sys.executable, "-m", "claude_ops.heavy", "t-chat", "e2e", *args], capture_output=True,
                           text=True, timeout=timeout, check=False,
                           env={**env, "HEAVY_FAKE_LOAD": f"{load} 10"})
        return r.returncode, r.stdout + r.stderr

    rc, out = heavy(30, "--", "true")
    assert rc == 0, out
    [done] = [json.loads(f.read_text()) for f in (tmp_path / "kept" / "done").glob("*.json")]
    assert (done["most_load_per_core"], done["least_room_gb"], done["cores"]) == (3.0, 20.0, 10), done
    rc, out = heavy(30, "--max-hold", "0.01", "--", "sleep", "30")
    assert rc == 124 and "Its next start waits until the machine is about as free" in out, out
    # 3.31 a core is just over the 3.3 its finished run allows (3.0 and a tenth): it waits
    held = subprocess.Popen([sys.executable, "-m", "claude_ops.heavy", "t-chat", "e2e", "--", "true"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env={**env, "HEAVY_FAKE_LOAD": "33.1 10"})
    try:
        time.sleep(2)
        assert held.poll() is None, "a retry on a busier machine than its finished run had waits"
    finally:
        held.terminate()
    out = held.communicate(timeout=30)[0]
    assert "waiting, its last run was ended at its --max-hold" in out and "the 1-minute load is 33.1" in out, out
    rc, out = heavy(33, "--", "true", timeout=30)
    assert rc == 0, f"at 3.3 a core exactly it starts at once: {out}"
    rc, out = heavy(30, "--max-hold", "0.01", "--", "sleep", "30")
    assert rc == 124, out
    rc, out = heavy(90, "--again", "--", "true", timeout=30)
    assert rc == 0 and "--again starts it without waiting" in out, f"--again starts on a busy machine: {out}"
