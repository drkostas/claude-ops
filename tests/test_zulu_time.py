"""The zulu-time hook: a time ending in Z in a command's output gets one line with the local time, and a
time with no zone, an offset, no date, no time of day or a local reading equal to UTC gets nothing."""
import io
import json

import pytest

from claude_ops import cli
from claude_ops.hooks import zulu_time as zt


@pytest.fixture(autouse=True)
def berlin(monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_TIMEZONE", "Europe/Berlin")
    monkeypatch.delenv("CLAUDE_OPS_ZULU_MAX", raising=False)


def bash(out, err=""):
    return {"tool_name": "Bash", "tool_input": {"command": "x"}, "tool_response": {"stdout": out, "stderr": err}}


def context(event):
    r = zt.check(event)
    return None if r is None else r["hookSpecificOutput"]["additionalContext"]


def test_a_winter_time_gets_its_local_reading():
    c = context(bash('"mergedAt": "2026-11-30T13:26:43Z"'))
    assert "2026-11-30T13:26:43Z is 14:26:43 in Europe/Berlin (UTC+01:00)" in c


def test_a_summer_time_in_the_same_output_gets_its_own_offset():
    c = context(bash("2026-01-15T10:00:00Z and 2026-07-15T10:00:00Z"))
    assert "2026-01-15T10:00:00Z is 11:00:00 in Europe/Berlin (UTC+01:00)" in c
    assert "2026-07-15T10:00:00Z is 12:00:00 in Europe/Berlin (UTC+02:00)" in c


def test_the_clock_change_day_is_read_per_instant():
    # Europe/Berlin moves to summer time at 01:00 UTC on 2026-03-29
    before = context(bash("2026-03-29T00:59:00Z"))
    after = context(bash("2026-03-29T01:00:00Z"))
    assert "is 01:59:00" in before and "UTC+01:00" in before
    assert "is 03:00:00" in after and "UTC+02:00" in after


def test_the_date_is_added_when_the_local_day_differs():
    assert "is 2026-12-01 00:30:00 in Europe/Berlin" in context(bash("2026-11-30T23:30:00Z"))


def test_a_time_without_seconds_and_one_with_a_fraction():
    assert "2026-11-30T13:26Z is 14:26 in" in context(bash("2026-11-30T13:26Z"))
    assert "2026-11-30T13:26:43.123Z is 14:26:43 in" in context(bash("2026-11-30T13:26:43.123Z"))


def test_a_space_instead_of_t_is_read():
    assert "2026-11-30 13:26:43Z is 14:26:43 in" in context(bash("2026-11-30 13:26:43Z"))


def test_stderr_is_read_too():
    assert context(bash("", err="at 2026-11-30T13:26:43Z")) is not None


@pytest.mark.parametrize("text", [
    "2026-11-30T13:26:43",              # no zone
    "13:26",                            # a clock time alone
    "13:26:43Z",                        # no date
    "2026-11-30T13:26:43+02:00",        # carries its own offset
    "2026-11-30T13:26:43-05:00",
    "2026-11-30",                       # a date with no time
    "2026-11-30Z",
    "2026-11-30T13:26:43Zulu",          # a word that only starts with Z
    "X2026-11-30T13:26:43Z",            # glued to a word
    "20261130T132643Z",                 # the compact form is not read
    "2026-13-45T25:61:61Z",             # a time that does not exist
    "the fuzz in 2026 ended",
])
def test_near_misses_say_nothing(text):
    assert context(bash(text)) is None


def test_the_same_time_twice_is_noted_once():
    c = context(bash("2026-11-30T13:26:43Z 2026-11-30T13:26:43Z"))
    assert c.count("is 14:26:43") == 1


def test_a_cap_and_the_count_left_out(monkeypatch):
    times = "\n".join(f"2026-11-30T{h:02d}:00:00Z" for h in range(1, 10))
    c = context(bash(times))
    assert c.count(" is ") == 5
    assert "4 more times ending in Z not shown." in c
    monkeypatch.setenv("CLAUDE_OPS_ZULU_MAX", "2")
    c = context(bash(times))
    assert c.count(" is ") == 2 and "7 more times" in c
    monkeypatch.setenv("CLAUDE_OPS_ZULU_MAX", "8")
    assert "1 more time ending" in context(bash(times))


def test_a_utc_machine_gets_no_note(monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_TIMEZONE", "UTC")
    assert context(bash("2026-11-30T13:26:43Z")) is None


def test_a_zone_at_offset_zero_in_winter_is_silent_and_in_summer_is_not(monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_TIMEZONE", "Europe/London")
    assert context(bash("2026-01-15T10:00:00Z")) is None
    assert "is 11:00:00 in Europe/London (UTC+01:00)" in context(bash("2026-07-15T10:00:00Z"))


def test_a_half_hour_zone(monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_TIMEZONE", "Asia/Kolkata")
    assert "is 18:56:43 in Asia/Kolkata (UTC+05:30)" in context(bash("2026-11-30T13:26:43Z"))


def test_the_tz_variable_is_used_when_no_setting_names_a_zone(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_TIMEZONE")
    monkeypatch.setenv("TZ", "America/New_York")
    assert "is 08:26:43 in America/New_York (UTC-05:00)" in context(bash("2026-11-30T13:26:43Z"))


def test_an_unknown_zone_name_falls_back_to_the_machine(monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_TIMEZONE", "Nowhere/Nothing")
    monkeypatch.setenv("TZ", "Nowhere/Nothing")
    # the machine's own zone may be UTC, so the note is either absent or labelled "local time"
    c = context(bash("2026-07-15T10:00:00Z"))
    assert c is None or "in local time (" in c


def test_other_tools_and_empty_results_say_nothing():
    assert zt.check({"tool_name": "Read", "tool_response": {"stdout": "2026-11-30T13:26:43Z"}}) is None
    assert zt.check({"tool_name": "Bash", "tool_response": {}}) is None
    assert zt.check({"tool_name": "Bash"}) is None


def test_a_result_that_is_text_or_blocks_is_read():
    t = "2026-11-30T13:26:43Z"
    assert context({"tool_name": "Bash", "tool_response": t}) is not None
    assert context({"tool_name": "Bash", "tool_response": [{"type": "text", "text": t}]}) is not None


def test_main_prints_the_hook_output_and_never_fails(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("2026-11-30T13:26:43Z"))))
    assert zt.main([]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert zt.main([]) == 0
    assert capsys.readouterr().out == ""


def test_the_cli_runs_it_and_install_wires_it(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("2026-11-30T13:26:43Z"))))
    assert cli.main(["hook", "zulu-time"]) == 0
    assert "14:26:43" in capsys.readouterr().out
    wired = [h["command"] for g in cli.HOOKS["PostToolUse"] for h in g["hooks"]]
    assert "claude-ops hook zulu-time" in wired
