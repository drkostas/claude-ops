import os
import subprocess

import pytest

from claude_ops.watch import (
    State,
    confirm,
    confirmation,
    lock,
    remind,
    remind_until_confirmed,
    run_source,
)


def sender(result="sent"):
    calls = []

    def send(target, text, transport="iterm"):
        calls.append(text)
        return {"result": result}
    return send, calls


def test_first_run_is_a_silent_baseline(tmp_path):
    s = State(tmp_path / "s.json")
    send, calls = sender()
    r = run_source(s, "src", lambda: ["1", "2"], lambda n: "x", "chat", send=send)
    assert r["result"] == "baseline" and calls == []
    assert run_source(s, "src", lambda: ["1", "2"], lambda n: "x", "chat", send=send)["result"] == "nothing-new"


def test_new_items_wake_the_chat_once(tmp_path):
    s = State(tmp_path / "s.json")
    send, calls = sender()
    run_source(s, "src", lambda: ["1"], str, "chat", send=send)
    r = run_source(s, "src", lambda: ["1", "2"], lambda n: f"new {n}", "chat", send=send)
    assert r["result"] == "sent" and calls == ["new ['2']"]
    assert State(tmp_path / "s.json").new_items("src", ["1", "2"]) == []  # saved


def test_items_are_kept_when_the_chat_is_closed(tmp_path):
    s = State(tmp_path / "s.json")
    run_source(s, "src", lambda: [], str, "chat", send=sender()[0])
    closed, _ = sender("no-session")
    assert run_source(s, "src", lambda: ["9"], str, "chat", send=closed)["result"] == "no-session"
    send, calls = sender()
    run_source(s, "src", lambda: ["9"], str, "chat", send=send)
    assert calls == ["['9']"]  # offered again


def test_a_failing_source_alerts_once(tmp_path):
    s = State(tmp_path / "s.json")
    send, calls = sender()

    def broken():
        raise RuntimeError("token expired")
    for _ in range(7):
        run_source(s, "src", broken, str, "chat", send=send, alert_after=3)
    assert len(calls) == 1 and "token expired" in calls[0]
    run_source(s, "src", lambda: [], str, "chat", send=send)  # a success resets it
    for _ in range(3):
        run_source(s, "src", broken, str, "chat", send=send, alert_after=3)
    assert len(calls) == 2


def test_remind_sends_once_a_period_and_names_it(tmp_path):
    send, calls = sender()
    assert remind(tmp_path / "s.json", "2026-W45", "submit", "chat", send=send) == {"period": "2026-W45", "result": "sent"}
    assert remind(tmp_path / "s.json", "2026-W45", "submit", "chat", send=send) == {"period": "2026-W45", "result": "already-done"}
    assert calls == ["[2026-W45] submit"]


def test_remind_keeps_the_period_open_when_nothing_was_delivered(tmp_path):
    closed, _ = sender("no-session")
    assert remind(tmp_path / "s.json", "2026-W45", "submit", "chat", send=closed)["result"] == "no-session"
    send, calls = sender()
    assert remind(tmp_path / "s.json", "2026-W45", "submit", "chat", send=send)["result"] == "sent"
    assert calls == ["[2026-W45] submit"]  # the next shot delivers it


def test_remind_sends_again_in_a_new_period(tmp_path):
    send, calls = sender()
    remind(tmp_path / "s.json", "2026-W45", "submit", "chat", send=send)
    remind(tmp_path / "s.json", "2026-W46", "submit", "chat", send=send)
    assert calls == ["[2026-W45] submit", "[2026-W46] submit"]  # two texts, so a queue keeps them apart


def test_remind_counts_a_damaged_state_file_as_no_state(tmp_path):
    for broken in ("{not json", "[1, 2]"):
        state = tmp_path / "s.json"
        state.write_text(broken)
        send, calls = sender()
        assert remind(state, "2026-11", "pay", "chat", send=send)["result"] == "sent" and len(calls) == 1
        state.unlink()


def test_lock_is_exclusive_and_a_dead_owner_is_replaced(tmp_path):
    path = tmp_path / "lock"
    with lock(path) as a:
        assert a
        with lock(path) as b:
            assert not b
    assert not path.exists()
    dead = subprocess.Popen(["true"])
    dead.wait()
    path.mkdir()
    (path / "pid").write_text(str(dead.pid))
    with lock(path) as c:
        assert c and (path / "pid").read_text() == str(os.getpid())


DAY = 86400.0


def test_remind_until_confirmed_asks_again_only_after_the_wait(tmp_path):
    send, calls = sender()
    f = tmp_path / "s.json"
    assert remind_until_confirmed(f, "rent", "2026-12", "pay rent", "chat", now=0, send=send)["result"] == "sent"
    # just inside the two days nothing is sent, and just past them the second ask goes
    assert remind_until_confirmed(f, "rent", "2026-12", "pay rent", "chat", now=2 * DAY - 1, send=send)["result"] == "waiting"
    r = remind_until_confirmed(f, "rent", "2026-12", "pay rent", "chat", now=2 * DAY, send=send)
    assert r == {"key": "rent", "period": "2026-12", "asks": 2, "result": "sent"}
    assert calls == ["[rent 2026-12] pay rent", "[rent 2026-12] pay rent (ask 2, not confirmed yet)"]


def test_remind_until_confirmed_stops_once_confirmed(tmp_path):
    send, calls = sender()
    f = tmp_path / "s.json"
    remind_until_confirmed(f, "rent", "2026-12", "pay rent", "chat", now=0, send=send)
    rec = confirm(f, "rent", "2026-12", "he answered Paid", now=DAY)
    assert rec["evidence"] == "he answered Paid" and confirmation(f, "rent", "2026-12") == {k: rec[k] for k in ("at", "evidence")}
    assert remind_until_confirmed(f, "rent", "2026-12", "pay rent", "chat", now=10 * DAY, send=send)["result"] == "confirmed"
    assert len(calls) == 1


def test_confirm_needs_evidence_and_keeps_the_first_record(tmp_path):
    f = tmp_path / "s.json"
    with pytest.raises(ValueError):
        confirm(f, "rent", "2026-12", "  ")
    first = confirm(f, "rent", "2026-12", "bank alert 2 Dec", now=0)
    assert confirm(f, "rent", "2026-12", "something else", now=DAY)["evidence"] == first["evidence"]


def test_remind_until_confirmed_keeps_keys_and_periods_apart(tmp_path):
    send, calls = sender()
    f = tmp_path / "s.json"
    remind_until_confirmed(f, "rent", "2026-12", "pay rent", "chat", now=0, send=send)
    confirm(f, "rent", "2026-12", "paid", now=0)
    # a near miss in each direction: same key in the next period, another key in the same period
    assert remind_until_confirmed(f, "rent", "2027-01", "pay rent", "chat", now=0, send=send)["result"] == "sent"
    assert remind_until_confirmed(f, "fee", "2026-12", "pay fee", "chat", now=0, send=send)["result"] == "sent"
    assert confirmation(f, "fee", "2026-12") is None
    assert len(calls) == 3


def test_remind_until_confirmed_retries_an_undelivered_ask_at_once(tmp_path):
    closed, _ = sender("no-session")
    f = tmp_path / "s.json"
    assert remind_until_confirmed(f, "rent", "2026-12", "pay", "chat", now=0, send=closed)["result"] == "no-session"
    send, calls = sender()
    assert remind_until_confirmed(f, "rent", "2026-12", "pay", "chat", now=60, send=send)["result"] == "sent"
    assert calls == ["[rent 2026-12] pay"]


def test_remind_until_confirmed_counts_a_damaged_state_file_as_no_state(tmp_path):
    f = tmp_path / "s.json"
    f.write_text("{not json")
    send, _ = sender()
    assert remind_until_confirmed(f, "rent", "2026-12", "pay", "chat", now=0, send=send)["result"] == "sent"
