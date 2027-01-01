"""log_end: how a run ended, in at most 30 lines of its log, with no secret in them."""
from __future__ import annotations

import time

import pytest

from claude_ops import cli, log_end

END_1 = "detach end: exit 1 at 2026-01-02T03:04:05+0000 (pid 12)"
END_0 = "detach end: exit 0 at 2026-01-02T03:04:05+0000 (pid 13)"
# built here, so that no scanner takes a made-up value for a real one
MADE_UP = "Zq7" + "tR2mK9" * 2 + "w"


def write(path, lines):
    path.write_text("\n".join(lines) + "\n")
    return path


def words(n: int) -> str:
    """A word for each number, because lines that differ in their numbers alone are one line."""
    return "".join(chr(97 + int(d)) for d in str(n))


def test_a_short_run_is_shown_whole_with_its_exit(tmp_path):
    end = log_end.read(write(tmp_path / "a.log", ["one", "", "two", END_1]))
    assert end.lines == ["one", "two", END_1]
    assert (end.how, end.total, end.hidden) == ("exit 1", 3, 0)
    assert end.written_at == (tmp_path / "a.log").stat().st_mtime


def test_a_long_run_shows_its_first_failures_and_its_last_lines(tmp_path):
    lines = [f"step {words(i)}" for i in range(400)]
    lines[50], lines[90], lines[120] = "FAIL the first thing", "ok a test whose name says FAIL", "suite x: 0 FAIL"
    end = log_end.read(write(tmp_path / "a.log", [*lines, "ran 9, red: one", END_1]))
    assert len(end.lines) <= log_end.MOST_LINES
    assert end.lines[:3] == ["[50 lines]", "FAIL the first thing", end.lines[2]]
    assert end.lines[2].endswith("lines]")
    assert end.lines[-2:] == ["ran 9, red: one", END_1]
    assert not any("whose name" in line or "0 FAIL" in line for line in end.lines)
    # every line of the run is shown or counted
    counted = sum(int(line[1:].split()[0]) if line.startswith("[") else 1 for line in end.lines)
    assert counted == end.total == 402


def test_many_failures_leave_room_for_the_summary(tmp_path):
    lines = [f"FAIL {words(i)}" if i % 2 else f"step {words(i)}" for i in range(300)]
    end = log_end.read(write(tmp_path / "a.log", [*lines, "the summary", END_1]))
    assert len(end.lines) <= log_end.MOST_LINES
    assert end.lines[1] == "FAIL " + words(1) and end.lines[-2] == "the summary"


@pytest.mark.parametrize("line", ["Traceback (most recent call last):", "ValueError: no", "fatal: not a repository", "error: no such file",
                                  "   exit 2", "not ok 3 a test", "REFUSED: the branch is behind", "tests FAILED"])
def test_what_reports_a_failure(line):
    assert log_end.FAILED.search(line)


@pytest.mark.parametrize("line", ["exit 0", "0 failure(s)", "0 FAIL", "all is well", "the error handling moved"])
def test_what_does_not(line):
    assert not log_end.FAILED.search(line)


def test_only_the_run_that_began_at_the_start_is_read(tmp_path):
    log = write(tmp_path / "a.log", ["the run before", END_0])
    start, inode = log.stat().st_size, log.stat().st_ino
    with open(log, "a") as f:
        f.write(f"this run\n{END_1}\nthe run after\n{END_0}\n")
    end = log_end.read(log, start=start, inode=inode)
    assert end.lines == ["this run", END_1] and end.how == "exit 1"
    # a file that was replaced or emptied is read from its beginning
    assert log_end.read(log, start=start, inode=inode + 1).lines == ["the run before", END_0]
    assert log_end.read(log, start=10**6, inode=inode).how == "exit 0"


def test_a_run_with_no_end_line_says_so(tmp_path):
    assert log_end.read(write(tmp_path / "a.log", ["still going"])).how is None
    assert log_end.read(write(tmp_path / "b.log", ["x", "detach end: signal SIGTERM (15) at now"])).how == "signal SIGTERM (15)"


@pytest.mark.parametrize("line", [f"DB_{'PASS'}WORD={MADE_UP}", f"postgres://app:{MADE_UP}@db.example.org/x",
                                  f"Authorization: Bearer {MADE_UP}", f"FAIL cannot sign in, api_key={MADE_UP}"])
def test_a_line_that_shows_a_secret_is_left_out(tmp_path, line):
    end = log_end.read(write(tmp_path / "a.log", ["before", line, "after", END_1]))
    assert MADE_UP not in "\n".join(end.lines)
    assert end.lines == ["before", log_end.HIDDEN, "after", END_1] and end.hidden == 1


def test_a_secret_is_found_before_the_line_is_cut(tmp_path):
    # the name stands in the shown part and the value behind it, and the other way round
    end = log_end.read(write(tmp_path / "a.log", ["x" * 300 + f" token={MADE_UP}", END_1]))
    assert end.hidden == 1


BEGIN, KEY_END = "-----BEGIN PRIVATE " + "KEY-----", "-----END PRIVATE " + "KEY-----"
KEY = [("Ab1" + words(i) * 30)[:63] + "+" for i in range(100, 120)]
#: what programs write around each line of a file: a diff, grep, a logger, a mail, a program's own text
AROUND = ["{}", "2026-01-02T03:04:05 app | {}", "+{}", "-{}", "key.pem-{}", "key.pem:{}", "12:{}", "[app]{}", "> {}", "    {}", "#{}", "KEY={}",
          '"k": "{}"', "'{}\\n',", "{}  03:04:05", "{} 2026-01-02T03:04:05Z", "{}\\"]


@pytest.mark.parametrize("around", AROUND)
@pytest.mark.parametrize("ends", [True, False])
@pytest.mark.parametrize("heading", [[BEGIN], [BEGIN, "Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-256-CBC,0011"], ["the key is " + BEGIN], []])
def test_a_private_key_is_left_out_whole_and_nothing_after_it(tmp_path, around, ends, heading):
    block = [around.replace("{}", line) for line in [*heading, *KEY, "c2hvcnQ=", *([KEY_END] if ends else [])]]
    end = log_end.read(write(tmp_path / "a.log", ["before", *block, "FAIL the next thing", "after", END_1]))
    assert end.lines == ["before", f"{log_end.HIDDEN} ({len(block)} lines like this)", "FAIL the next thing", "after", END_1]
    assert end.hidden == len(block)


def test_a_long_path_after_a_key_is_no_part_of_it(tmp_path):
    after = ["FAIL /path/to/a/folder/with/a/long/name", "/path/to/another/folder/with/a/name"]
    end = log_end.read(write(tmp_path / "a.log", [BEGIN, *KEY, "c2hvcnQ=", *after, END_1]))
    assert end.lines[1:] == [*after, END_1]


@pytest.mark.parametrize("behind", [".app", "_copy', 'x'", " (see the file)", ".log --quiet"])
def test_a_long_path_is_no_key(tmp_path, behind):
    line = "started /path/to/My-1" + "/Folder/with/Capital/Letters/and/a/number/9" * 2 + behind
    assert log_end.read(write(tmp_path / "a.log", [line, line, END_1])).hidden == 0


def test_a_very_long_line_is_read_in_no_time(tmp_path):
    began = time.process_time()
    for line in ("Aa1" + "+" * 20000 + "!", "Aa1" + '"' * 20000 + "!", "aB1" * 100000 + "!"):
        log_end.read(write(tmp_path / "a.log", [line, END_1]))
    assert time.process_time() - began < 2


@pytest.mark.parametrize("front", ["", "03:04:05 app | "])
def test_key_text_is_left_out_when_its_heading_is_not_read(tmp_path, monkeypatch, front):
    log = write(tmp_path / "a.log", [front + line for line in [BEGIN, *KEY, "c2hvcnQ=", KEY_END]] + ["after", END_1])
    monkeypatch.setattr(log_end, "READ_BYTES", 900)
    end = log_end.read(log)
    assert not any(k[:20] in line for k in [*KEY, "c2hvcnQ="] for line in end.lines) and end.lines[-2:] == ["after", END_1]


def test_a_quoted_key_heading_hides_nothing_after_it(tmp_path):
    lines = [f"ok a line with '{BEGIN}' in it is found", *(f"step {words(i)}" for i in range(20)), "FAIL the last check", END_1]
    end = log_end.read(write(tmp_path / "a.log", lines))
    assert end.lines == lines and end.hidden == 0
    # a commit, a path and a hash are no key text
    lines = [f"found {BEGIN} in", "0d0e0f101111" * 4, "/path/to/a/folder/with/a/long/name/and/no/dots/in/it/at/all/here", "FAIL x", END_1]
    assert log_end.read(write(tmp_path / "b.log", lines)).lines == lines


@pytest.mark.parametrize("at", [0, 5, 40, 58])
def test_long_last_lines_leave_the_failure_in(tmp_path, at):
    lines = [f"{words(i)} " + "y " * 200 for i in range(60)]
    lines[at] = "FAIL the one that counts"
    end = log_end.read(write(tmp_path / "a.log", [*lines, END_1]))
    assert "FAIL the one that counts" in end.lines and end.lines[-1] == END_1
    assert sum(len(line) + 1 for line in end.lines) <= log_end.MOST_CHARS and len(end.lines) <= log_end.MOST_LINES
    assert len(end.lines) > 12                      # the rest of the room goes to the last lines


def test_only_the_lines_that_are_shown_are_searched_for_a_secret(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(log_end, "kind_of", lambda line: asked.append(line))
    log_end.read(write(tmp_path / "a.log", [f"step {words(i)}" for i in range(5000)] + [END_1]))
    assert len(asked) <= log_end.MOST_LINES + log_end.MOST_FAILURES


def test_progress_lines_are_one_and_failures_are_not(tmp_path):
    waits = [f"12:{i:02d} waiting, place {60 - i} of 70, held by {words(i)}" for i in range(50)]
    fails = ["10:01 case 3 FAIL one", "10:02 case 4 FAIL two"]
    end = log_end.read(write(tmp_path / "a.log", ["start", *waits, *fails, END_0]))
    assert end.lines == ["start", waits[-1] + " (50 lines like this)", *fails, END_0]


def test_a_ruler_is_no_key(tmp_path):
    assert log_end.read(write(tmp_path / "a.log", ["=" * 80, "a" * 64])).hidden == 0


def test_colours_and_overwritten_progress_are_taken_out(tmp_path):
    log = tmp_path / "a.log"
    log.write_bytes(b"\x1b[31mred\x1b[0m\r\n 10%\r 90%\r100% done\n\x00\x07bell\n")
    assert log_end.read(log).lines == ["red", "100% done", "bell"]


def test_the_text_has_a_size(tmp_path):
    end = log_end.read(write(tmp_path / "a.log", ["y " * 2500 + words(i) for i in range(40)] + [END_1]))
    assert sum(len(line) + 1 for line in end.lines) <= log_end.MOST_CHARS
    assert end.lines[-1] == END_1 and end.lines[-2].endswith("...")


def test_a_file_that_cannot_be_read_is_said(tmp_path, capsys):
    with pytest.raises(FileNotFoundError):
        log_end.read(tmp_path / "none.log")
    assert cli.main(["log-end", str(tmp_path / "none.log")]) == 2
    assert "cannot read it" in capsys.readouterr().err


def test_the_command_prints_the_lines(tmp_path, capsys):
    assert cli.main(["log-end", str(write(tmp_path / "a.log", ["one", END_0]))]) == 0
    assert capsys.readouterr().out == f"one\n{END_0}\n"
