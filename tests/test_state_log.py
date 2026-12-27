"""state_log: a line about a lasting condition is written when the condition changes, read back from the log."""
from datetime import datetime, timedelta, timezone

from claude_ops.state_log import due, held, over, stamp

BUSY = "the server is busy"
NOW = datetime(2030, 1, 31, 9, 0, 0, tzinfo=timezone.utc)


def waits(name, why=BUSY):
    return held(f"sync {name}: waits, {why}", f"sync {name}: ", state=why)


def write(path, lines, at=NOW):
    with open(path, "a") as f:
        f.writelines(f"{at:%Y-%m-%dT%H:%M:%S%z} {x}\n" for x in lines)


def passes(path, lines, **kw):
    out = due(lines, [path, f"{path}.1"], **kw)
    write(path, out)
    return out


def test_written_once_while_the_state_holds(tmp_path):
    log = tmp_path / "job.log"
    assert passes(log, [waits("a")]) == ["sync a: waits, the server is busy"]
    assert passes(log, [waits("a")]) == []
    assert passes(log, [waits("b")]) == ["sync b: waits, the server is busy"]


def test_a_change_of_state_is_written_and_so_is_the_return(tmp_path):
    log = tmp_path / "job.log"
    passes(log, [waits("a")])
    assert passes(log, ["sync a: done"]) == ["sync a: done"]
    assert passes(log, [waits("a")]) == ["sync a: waits, the server is busy"]
    assert passes(log, [waits("a", "no network")]) == ["sync a: waits, no network"]


def test_a_part_of_the_line_outside_the_state_may_change(tmp_path):
    log = tmp_path / "job.log"
    first = held("queue: 3 open, held for the budget", "queue: ", state="held for the budget")
    later = held("queue: 9 open, held for the budget", "queue: ", state="held for the budget")
    assert passes(log, [first]) == [first]
    assert passes(log, [later]) == []


def test_a_line_older_than_since_does_not_count(tmp_path):
    log = tmp_path / "job.log"
    write(log, ["sync a: waits, the server is busy"], at=NOW - timedelta(hours=1))
    again = held("sync a: waits, the server is busy", "sync a: ", state=BUSY, since=NOW - timedelta(minutes=5))
    assert due([again], [log]) == [again]
    still = held("sync a: waits, the server is busy", "sync a: ", state=BUSY, since=NOW - timedelta(hours=2))
    assert due([still], [log]) == []


def test_the_moved_part_of_a_cut_log_is_read(tmp_path):
    log = tmp_path / "job.log"
    write(f"{log}.1", ["sync a: waits, the server is busy"])
    log.write_text("")
    assert due([waits("a")], [log, f"{log}.1"]) == []
    assert due([waits("a")], [log]) == [waits("a")]


def test_over_is_written_only_while_the_log_says_it_holds(tmp_path):
    log = tmp_path / "job.log"
    back = over("sync a: the server answers again", "sync a: ", was=BUSY)
    assert passes(log, [back]) == []
    passes(log, [waits("a")])
    assert passes(log, [back]) == [back]
    assert passes(log, [back]) == []
    assert passes(log, [waits("a")]) == [waits("a")]


def test_two_of_the_same_in_one_pass_are_one_line(tmp_path):
    assert due([waits("a"), waits("a")], [tmp_path / "none.log"]) == [waits("a")]


def test_only_a_line_about_the_subject_has_its_time_read(tmp_path):
    log = tmp_path / "job.log"
    write(log, ["sync a: waits, the server is busy"], at=NOW - timedelta(days=2))
    write(log, [f"other line {n}" for n in range(500)])
    read = []

    def time_of(line):
        read.append(line)
        return stamp(line)
    still = held("sync a: waits, the server is busy", "sync a: ", state=BUSY, since=NOW - timedelta(days=3))
    assert due([still], [log], time_of=time_of) == []
    again = held("sync a: waits, the server is busy", "sync a: ", state=BUSY, since=NOW - timedelta(days=1))
    assert due([again], [log], time_of=time_of) == [again]
    assert len(read) == 2


def test_a_line_about_the_subject_with_no_time_is_passed_over(tmp_path):
    log = tmp_path / "job.log"
    write(log, ["sync a: waits, the server is busy"])
    with open(log, "a") as f:
        f.write("sync a: a line some other program wrote\n")
    still = held("sync a: waits, the server is busy", "sync a: ", state=BUSY, since=NOW - timedelta(hours=1))
    assert due([still], [log]) == []
