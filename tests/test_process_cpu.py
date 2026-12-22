"""The process table carries processor time, and what it is for.

How long a process has been running cannot tell a stuck process from a slow one, and the two need
opposite treatment. Processor time tells them apart, and it comes from the same ps call that already
reads the start time, so these tests also pin that it stays ONE call.
"""
import datetime as dt

import pytest

from claude_ops import config as cc


PS_LINE = "  100     1 Thu Oct  9 12:00:00 2026   12:34.56 claude\n"


def test_reads_each_shape_ps_prints():
    assert cc.cpu_seconds("0:00.00") == 0.0
    assert cc.cpu_seconds("12:34.56") == 754.56
    assert cc.cpu_seconds("1:02:03") == 3723.0
    assert cc.cpu_seconds("2-03:04:05") == 183845.0


def test_a_name_is_not_read_as_a_time():
    """The near miss. A command name sits in the same column when ps was asked without the field, so
    a reader that took anything there as a time would record a program's name as its work."""
    for word in ("claude", "python3.14", "1:2:3:4", "", "-"):
        assert cc.cpu_seconds(word) is None, word


def test_no_processor_time_used_is_zero_not_missing():
    """0:00.00 is a real reading of no work. None means the word was not a time at all, which is a
    different answer, and a caller that read None as zero would call an unparsed line a dead process."""
    assert cc.cpu_seconds("0:00.00") == 0.0
    assert cc.cpu_seconds("0:00.00") is not None


def test_the_table_carries_the_processor_time():
    procs = cc.parse_ps(PS_LINE)
    assert procs[100]["cpu"] == 754.56
    assert procs[100]["comm"] == "claude"
    assert procs[100]["ppid"] == 1
    assert procs[100]["started"].year == 2026


def test_a_command_name_with_spaces_still_parses():
    procs = cc.parse_ps("  200     1 Thu Oct  9 12:00:00 2026   0:01.00 /Applications/My App/Contents/x\n")
    assert procs[200]["cpu"] == 1.0
    assert procs[200]["comm"] == "/Applications/My App/Contents/x"


def test_text_from_a_ps_without_the_field_still_parses():
    """One rule, not a format flag. Whether a word is a processor time is a property of the word, so
    the old shape reads with cpu None rather than reading the command name as a time."""
    procs = cc.parse_ps("  100     1 Thu Oct  9 12:00:00 2026 claude\n")
    assert procs[100]["cpu"] is None
    assert procs[100]["comm"] == "claude"


def test_the_reader_and_the_parser_cannot_drift():
    """The field list has one home, so a field added to the reader cannot be missed by the parser."""
    assert cc.PS_FIELDS == "pid=,ppid=,lstart=,time=,comm="
    assert cc.PS_FIELDS.endswith("comm=")      # comm stays last: it is the one field holding spaces


@pytest.mark.usefixtures("ps_only")
def test_it_is_still_one_ps_call():
    """The whole argument for reading processor time is that it costs nothing, which is only true
    while it comes from the call that was already being made."""
    calls = []

    def fake_run(argv, capture_output=True, text=True, timeout=10, env=None):
        calls.append(argv)

        class R:
            returncode = 0
            stdout = PS_LINE
        return R()

    import subprocess
    real = subprocess.run
    subprocess.run = fake_run
    try:
        procs = cc.processes_read()
    finally:
        subprocess.run = real
    assert len(calls) == 1
    assert calls[0] == ["/bin/ps", "-A", "-o", cc.PS_FIELDS]
    assert procs[100]["cpu"] == 754.56


def test_worked_since_separates_stuck_from_slow():
    assert cc.worked_since(10.0, 11.5) is True      # it did some work, however little
    assert cc.worked_since(10.0, 10.0) is False     # none at all between the readings
    assert cc.worked_since(0.0, 0.01) is True       # the slowest case ps can still show


def test_worked_since_says_unknown_rather_than_stuck():
    """None is not False. A warning that cannot tell has not learnt the process is stuck, and must not
    warn as if it had."""
    assert cc.worked_since(None, 5.0) is None
    assert cc.worked_since(5.0, None) is None
    assert cc.worked_since(None, None) is None


def test_the_case_this_exists_for():
    """The measured case. A process at under two per cent of one processor over two hours and a quarter
    looks exactly like a hung one to a warning that reads only elapsed time, and ending it throws the
    work away. Two readings a minute apart still show it working."""
    started = dt.datetime.now().astimezone() - dt.timedelta(hours=2, minutes=17)
    before, after = 154.0, 155.2                    # 2 min 34 s of work, and 1.2 s more a minute later
    elapsed_s = (dt.datetime.now().astimezone() - started).total_seconds()
    assert elapsed_s > 8000                          # by elapsed time alone it looks long stuck
    assert cc.worked_since(before, after) is True    # by its processor time it is plainly working
