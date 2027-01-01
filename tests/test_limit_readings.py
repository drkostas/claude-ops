"""The limits in tenths of a point, asked of a stand-in for Claude Code that answers as version 2.1.358 did."""
import json
import subprocess
import threading
import time

import pytest

from claude_ops import cli, limit_readings, meter

WEEK = {"utilization": 71, "utilization_precise": 70.7, "resets_at": "2027-01-03T07:00:00+00:00"}
LIMITS = {"five_hour": None, "seven_day": WEEK, "seven_day_opus": None, "extra_usage": {"utilization": None},
          "seven_day_breakdown": {"as_of": "2026-12-28T14:12:36.868135+00:00", "rows": []},
          "model_scoped": [{"display_name": "Fable", "utilization": 6, "utilization_precise": 5.4, "resets_at": WEEK["resets_at"]}]}


def answer(limits):
    return json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": "limits",
                                                               "response": {"rate_limits_available": limits is not None, "rate_limits": limits}}})


def gives(stdout, code=0, seen=None):
    def run(cmd, **how):
        if seen is not None:
            seen.append((cmd, how))
        return subprocess.CompletedProcess(cmd, code, stdout, "")
    return run


@pytest.fixture
def signed_in(tmp_path):
    config = tmp_path / "claude.json"
    config.write_text(json.dumps({"oauthAccount": {"accountUuid": "acc-1", "emailAddress": "a@example.org"}}))
    return config


def kept(db):
    conn = meter.connect(db)
    try:
        return conn.execute("SELECT at, account, name, percent, resets_at, as_of FROM limits ORDER BY name").fetchall()
    finally:
        conn.close()


def test_a_reading_is_kept_in_tenths_with_its_account_and_times(tmp_path, signed_in):
    db, seen = tmp_path / "m.sqlite3", []
    got = limit_readings.take(db=db, config=signed_in, now=lambda: 1000.0, run=gives('{"type":"system"}\nnot json\n' + answer(LIMITS), seen=seen),
                              claude="/x/claude")
    assert got == {"at": 1000.0, "account": "acc-1", "as_of": 1798467156.868135, "limits": {"seven_day": 70.7, "model:Fable": 5.4}}
    assert kept(db) == [(1000.0, "acc-1", "model:Fable", 5.4, 1798959600.0, 1798467156.868135),
                        (1000.0, "acc-1", "seven_day", 70.7, 1798959600.0, 1798467156.868135)]
    (cmd, how), = seen
    asked = json.loads(how["input"])
    assert asked["request"] == {"subtype": "get_usage", "skip_behaviors": True}, "without it one question reads every transcript"
    assert cmd[0] == "/x/claude" and "--no-session-persistence" in cmd and json.loads(cmd[cmd.index("--settings") + 1]) == {"disableAllHooks": True}
    assert how["timeout"] == limit_readings.TIMEOUT_S


@pytest.mark.parametrize("stdout, words", [
    ("", "gave no answer"),
    (answer(None), "without its limits"),
    (answer({"seven_day": {"utilization": 71}}), "no limit in tenths"),
    (answer({"seven_day": {"utilization_precise": None}}), "no limit in tenths"),
    (json.dumps({"type": "control_response", "response": {"subtype": "error", "error": "Unknown request"}}), "refused the question (Unknown request)"),
])
def test_an_answer_without_the_figure_keeps_nothing_and_says_why(tmp_path, signed_in, stdout, words):
    db = tmp_path / "m.sqlite3"
    with pytest.raises(limit_readings.NoReading) as e:
        limit_readings.take(db=db, config=signed_in, run=gives(stdout, code=1))
    assert words in str(e.value) and kept(db) == []


def test_a_program_that_is_missing_or_hangs_is_a_failed_reading(tmp_path, signed_in):
    def hangs(cmd, **how):
        raise subprocess.TimeoutExpired(cmd, 60)
    with pytest.raises(limit_readings.NoReading, match="TimeoutExpired"):
        limit_readings.take(db=tmp_path / "m", config=signed_in, run=hangs)
    with pytest.raises(limit_readings.NoReading, match="FileNotFoundError"):
        limit_readings.take(db=tmp_path / "m", config=signed_in, claude=str(tmp_path / "no-claude"))


def test_a_used_share_of_zero_is_a_reading():
    assert limit_readings.tenths({"seven_day": {"utilization_precise": 0}}) == [("seven_day", 0.0, None)]


def test_a_reading_across_a_change_of_account_is_nobodys(tmp_path, signed_in):
    db = tmp_path / "m.sqlite3"

    def switches(cmd, **how):
        signed_in.write_text(json.dumps({"oauthAccount": {"accountUuid": "acc-2"}}))
        return subprocess.CompletedProcess(cmd, 0, answer(LIMITS), "")
    with pytest.raises(limit_readings.NoReading, match="changed meanwhile"):
        limit_readings.take(db=db, config=signed_in, run=switches)
    with pytest.raises(limit_readings.NoReading, match="names none"):
        limit_readings.take(db=db, config=tmp_path / "none.json", run=gives(answer(LIMITS)))
    assert kept(db) == []


def test_the_loop_waits_long_after_a_failure_and_says_an_outage_once():
    answers = ["ok", "down", "down", "ok", "ok"]
    waits, said = [], []

    def take():
        if answers.pop(0) == "down":
            raise limit_readings.NoReading("Claude Code answered without its limits")
    limit_readings.keep_taking(90, say=said.append, wait=waits.append, stop=lambda: not answers, take=take)
    assert [round(w) for w in waits] == [60, 90, 600, 600, 90, 90]
    assert said == ["no reading of the limits: Claude Code answered without its limits. Asked again in 10 minutes", "the limits are read again"]


def test_the_loop_never_asks_more_than_once_a_minute_and_outlives_any_error():
    left, waits = [1, 2], []

    def take():
        left.pop()
        raise ValueError("the store is gone")
    limit_readings.keep_taking(1, say=lambda _: None, wait=waits.append, stop=lambda: not left, take=take)
    assert [round(w) for w in waits] == [60, 600, 600]
    left[:] = [1]
    limit_readings.keep_taking(1, say=lambda _: None, wait=waits.append, stop=lambda: not left, take=left.pop)
    assert [round(w) for w in waits[3:]] == [60, 60]


def test_the_first_reading_waits_a_minute_after_the_start():
    """A service manager may start the collector again and again, and each start would ask at once."""
    done = []

    def take():
        done.append("asked")
    limit_readings.keep_taking(90, say=lambda _: None, wait=lambda s: done.append(round(s)), stop=lambda: "asked" in done, take=take)
    assert done == [60, "asked", 90]


def test_the_collector_reads_the_limits_only_when_asked_and_once_its_port_is_open(tmp_path, monkeypatch):
    began = threading.Event()
    monkeypatch.setattr(limit_readings, "keep_taking", lambda every, **how: (calls.append((every, how["db"])), began.set()))
    calls = []

    class Server:
        def __init__(self, *a):
            pass

        def serve_forever(self):
            began.wait(2 if calls_expected else 0.05)

    calls_expected = False
    meter.serve(db=tmp_path / "m", server=Server)
    assert calls == []
    calls_expected = True
    meter.serve(db=tmp_path / "m", server=Server, limits_every=90)
    assert calls == [(90, tmp_path / "m")]

    def taken(*a):
        raise OSError("address in use")
    with pytest.raises(OSError):
        meter.serve(db=tmp_path / "m", server=taken, limits_every=90)
    assert len(calls) == 1


def test_old_readings_go_with_the_other_rows_that_are_kept_for_a_while(tmp_path, signed_in):
    db, now = tmp_path / "m.sqlite3", time.time()
    for days in (1, meter.KEEP_DAYS + 1):
        limit_readings.take(db=db, config=signed_in, now=lambda days=days: now - days * 86400, run=gives(answer(LIMITS)))
    assert meter.prune(db=db)["limits"] == 2 and len(kept(db)) == 2


def test_the_command_says_a_failure_in_words(monkeypatch, capsys):
    monkeypatch.setattr(limit_readings, "take", lambda: {"limits": {"seven_day": 70.7}})
    assert cli.main(["meter", "limits"]) == 0 and json.loads(capsys.readouterr().out)["limits"]["seven_day"] == 70.7

    def fails():
        raise limit_readings.NoReading("no answer")
    monkeypatch.setattr(limit_readings, "take", fails)
    with pytest.raises(SystemExit, match="meter limits: no answer"):
        cli.main(["meter", "limits"])
