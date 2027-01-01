"""log_cap: a log opened for appending is cut over a size while its writer runs, its end kept in <log>.1."""
from __future__ import annotations

import json
import os
import stat

import pytest

from claude_ops import cli, log_cap


def lines(n: int, start: int = 0) -> bytes:
    return b"".join(b"2026-01-02T03:04:%02d worker: job %06d done\n" % (i % 60, i) for i in range(start, start + n))


def test_a_log_under_the_size_or_none_is_left_alone(tmp_path):
    log = tmp_path / "app.log"
    assert log_cap.cap(log, max_bytes=100) == log_cap.Capped(str(log), 0, False)
    log.write_bytes(lines(2))
    r = log_cap.cap(str(log), max_bytes=10_000, keep_bytes=10)
    assert not r.cut and r.bytes == len(lines(2)) and log.read_bytes() == lines(2)
    assert not (tmp_path / "app.log.1").exists()


def test_a_log_over_the_size_keeps_its_end_from_a_line_start_and_is_emptied(tmp_path):
    log = tmp_path / "app.log"
    data = lines(1000)
    log.write_bytes(data)
    (tmp_path / "app.log.1").write_bytes(b"an older cut\n")
    r = log_cap.cap(log, max_bytes=10_000, keep_bytes=2_000)
    kept = (tmp_path / "app.log.1").read_bytes()
    assert r.cut and r.bytes == len(data) and r.kept == str(tmp_path / "app.log.1") and r.kept_bytes == len(kept)
    assert data.endswith(kept) and 0 < len(kept) <= 2_000 and kept.startswith(b"2026-01-02T")
    assert log.read_bytes() == b"" and not (tmp_path / "app.log.1.tmp").exists()


def test_a_writer_holding_the_log_open_for_appending_writes_from_the_top_after_the_cut(tmp_path):
    """A writer that opened its log with O_WRONLY | O_CREAT | O_APPEND and keeps it open writes its next line at
    the new end after the cut, so the log holds only that line, with no hole where the old bytes were."""
    log = tmp_path / "app.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
    try:
        os.write(fd, lines(500))
        assert log_cap.cap(log, max_bytes=1_000, keep_bytes=500).cut
        os.write(fd, lines(1, start=500))
    finally:
        os.close(fd)
    assert log.read_bytes() == lines(1, start=500) and log.stat().st_size == len(lines(1))


@pytest.mark.parametrize("keep", [0, 7])
def test_a_tail_shorter_than_one_line_keeps_nothing(tmp_path, keep):
    log = tmp_path / "app.log"
    log.write_bytes(lines(50))
    log_cap.cap(log, max_bytes=10, keep_bytes=keep)
    assert (tmp_path / "app.log.1").read_bytes() == b"" and log.read_bytes() == b""


def test_tail_of_a_file_smaller_than_the_keep_is_the_whole_file(tmp_path):
    f = tmp_path / "small.log"
    f.write_bytes(lines(3))
    assert log_cap.tail(f, 10_000) == lines(3)


def test_the_command_cuts_each_file_over_the_size_and_says_so(tmp_path, capsys):
    big, small, missing = tmp_path / "big.log", tmp_path / "small.log", tmp_path / "missing.log"
    big.write_bytes(lines(5000))
    small.write_bytes(lines(2))
    assert cli.main(["log-cap", str(big), str(small), str(missing), "--max", "0.1", "--keep", "0.01", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["path"] for r in out] == [str(big), str(small), str(missing)]
    assert [r["cut"] for r in out] == [True, False, False] and out[0]["kept"] == str(big) + ".1"
    assert big.stat().st_size == 0 and small.read_bytes() == lines(2) and not missing.exists()
    assert cli.main(["log-cap", str(small), "--max", "0.1"]) == 0
    assert capsys.readouterr().out == f"{small}: {len(lines(2))} bytes, at most {int(0.1 * 2**20)}, left as it is\n"


def test_the_command_needs_a_file(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["log-cap"])
    assert e.value.code == 2


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


@pytest.mark.parametrize("rights", [0o600, 0o640, 0o664], ids=oct)
def test_the_kept_part_has_the_rights_of_the_log(tmp_path, rights):
    log = tmp_path / "app.log"
    log.write_text("line\n" * 100)
    log.chmod(rights)
    before = os.umask(0o027)        # neither widens nor narrows what the log allows
    try:
        assert log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
    finally:
        os.umask(before)
    assert (mode(tmp_path / "app.log.1"), mode(log)) == (rights, rights)


def test_older_files_with_wider_rights_do_not_pass_them_on(tmp_path):
    log = tmp_path / "app.log"
    log.write_text("line\n" * 100)
    log.chmod(0o600)
    for name in ("app.log.1", "app.log.1.tmp"):
        (tmp_path / name).write_text("old\n")
        (tmp_path / name).chmod(0o666)
    assert log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
    assert mode(tmp_path / "app.log.1") == 0o600
    assert (tmp_path / "app.log.1").read_text() == "line\n" * 3


def a_log(tmp_path, rights=0o600):
    log = tmp_path / "app.log"
    log.write_text("line\n" * 100)
    log.chmod(rights)
    return log


def test_a_second_cut_at_the_same_time_does_not_empty_the_kept_part(tmp_path, monkeypatch):
    log = a_log(tmp_path)
    real, second = log_cap.tail, []

    def and_meanwhile_another(path, keep_bytes):
        data = real(path, keep_bytes)
        if not second:
            second.append(None)
            second[0] = log_cap.cap(log, max_bytes=10, keep_bytes=20)
        return data

    monkeypatch.setattr(log_cap, "tail", and_meanwhile_another)
    assert log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
    assert not second[0].cut
    assert (tmp_path / "app.log.1").read_text() == "line\n" * 3


def test_a_cut_that_ran_while_this_one_waited_to_begin_is_not_done_again(tmp_path, monkeypatch):
    log = a_log(tmp_path)
    real, done = log_cap.fcntl.flock, []

    def another_one_finishes_first(fd, how):
        if not done:
            done.append(None)
            assert log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
        return real(fd, how)

    monkeypatch.setattr(log_cap.fcntl, "flock", another_one_finishes_first)
    assert not log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
    assert (tmp_path / "app.log.1").read_text() == "line\n" * 3


def test_a_file_system_that_refuses_new_rights_does_not_stop_the_cut(tmp_path, monkeypatch):
    log = a_log(tmp_path, 0o640)

    def refuse(*a):
        raise PermissionError

    monkeypatch.setattr(log_cap.os, "chmod", refuse)
    assert log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
    assert mode(tmp_path / "app.log.1") & ~0o640 == 0 and log.stat().st_size == 0


def test_when_the_group_cannot_be_given_others_get_no_more_than_that_group_had(tmp_path, monkeypatch):
    log = a_log(tmp_path, 0o604)           # the log's group is shut out, everybody else may read
    about = log.stat()
    elsewhere = os.stat_result((*about[:5], about.st_gid + 1, *about[6:10]))

    def refuse(*a):
        raise PermissionError

    monkeypatch.setattr(log_cap.os, "chown", refuse)
    log_cap._write_as(tmp_path / "copy", b"x", elsewhere)
    assert mode(tmp_path / "copy") == 0o600


def test_a_file_that_takes_the_logs_name_during_the_cut_is_not_touched(tmp_path, monkeypatch):
    log = a_log(tmp_path, 0o644)
    real, done = log_cap.fcntl.flock, []

    def then_another_file_takes_the_name(fd, how):
        real(fd, how)
        if not done:
            done.append(None)
            os.rename(log, tmp_path / "moved")
            log.write_text("private\n" * 100)
            log.chmod(0o600)

    monkeypatch.setattr(log_cap.fcntl, "flock", then_another_file_takes_the_name)
    assert log_cap.cap(log, max_bytes=10, keep_bytes=20).cut
    assert (tmp_path / "app.log.1").read_text() == "line\n" * 3
    assert log.read_text() == "private\n" * 100 and (tmp_path / "moved").read_bytes() == b""
