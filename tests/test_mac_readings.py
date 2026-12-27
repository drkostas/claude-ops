"""What a Mac does not say about itself: how large every program is, and what its own search knows."""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys

import pytest

from claude_ops import footprint, proclist, spotlight

mac = pytest.mark.skipif(sys.platform != "darwin", reason="these programs are part of macOS")

TOP = """Processes: 1277 total, 9 running, 1268 sleeping, 6031 threads
PhysMem: 31G used (4517M wired, 13G compressor), 116M unused.

PID    MEM
3724   4111M+
3011   4.01G
219    753M-
21487  7232K
90     0B
12     1.5T
"""


def _program(path, text):
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)
    return str(path)


def test_tops_table_is_read_in_its_order_and_its_header_is_no_process():
    sizes = footprint.parse_top(TOP)
    assert list(sizes) == [3724, 3011, 219, 21487, 90, 12]
    assert sizes[3011] == 4.01 and sizes[12] == 1536 and sizes[90] == 0
    assert round(sizes[3724], 3) == 4.015 and round(sizes[219], 3) == 0.735 and round(sizes[21487], 4) == 0.0069


def test_top_that_fails_or_says_nothing_is_unknown_and_never_empty(monkeypatch):
    for answer in (subprocess.CompletedProcess([], 1, TOP, ""), subprocess.CompletedProcess([], 0, "PID MEM\n", "")):
        monkeypatch.setattr(subprocess, "run", lambda *a, _answer=answer, **k: _answer)
        assert footprint.every_gb() is None

    def late(*_a, **k):
        raise subprocess.TimeoutExpired("top", k["timeout"])
    monkeypatch.setattr(subprocess, "run", late)
    assert footprint.every_gb(timeout=1) is None


WITH_PACKED = """Processes: 3 total

PID    MEM    CMPRS
3724   4111M+ 1024M-
219    753M-  512M
90     0B     0B
"""


def test_what_macos_compressed_is_read_beside_the_footprint():
    sizes = footprint.parse_sizes(WITH_PACKED)
    assert list(sizes) == [3724, 219, 90]
    assert sizes[219].packed == 0.5 and sizes[3724].packed == 1 and round(sizes[3724].footprint, 3) == 4.015
    assert footprint.parse_top(WITH_PACKED) == {pid: size.footprint for pid, size in sizes.items()}
    assert footprint.parse_sizes(TOP)[3011] == (4.01, None), "a text without the column says so, and not 0"


def test_compressed_memory_that_no_process_owns_is_what_is_left_over():
    sizes = footprint.parse_sizes(WITH_PACKED)
    assert footprint.packed_by_nobody_gb(sizes, 65536 * 10) == 8.5
    assert footprint.packed_by_nobody_gb(sizes, 65536) == -0.5, "a shared page counts for each of its owners"
    assert footprint.packed_by_nobody_gb(sizes, 65536 * 10, page_bytes=4096) == 1.0
    assert footprint.packed_by_nobody_gb(footprint.parse_sizes(TOP), 65536) is None


@mac
def test_every_users_processes_are_in_the_table():
    both = footprint.every_size(timeout=120)
    assert all(size.packed is not None for size in both.values())
    sizes = {pid: size.footprint for pid, size in both.items()}
    assert sizes[1] > 0 and footprint.footprint_gb(1) is None, "launchd belongs to root"
    assert 0.2 < sizes[os.getpid()] / footprint.footprint_gb(os.getpid()) < 5
    assert proclist.path(1) == "/sbin/launchd"


def test_the_largest_program_of_macos_is_found_behind_larger_ones():
    files = {1: "/System/x/Support/fseventsd", 2: "/Applications/Terminal.app/Contents/MacOS/Terminal", 3: "/usr/bin/sort",
             4: "/System/x/MacOS/com.apple.Virtualization.VirtualMachine", 5: "/usr/libexec/syspolicyd", 6: None}
    sizes = {1: 6.2, 2: 6.7, 3: 7.0, 4: 8.0, 5: 0.1, 6: 9.0}
    assert footprint.largest_of_macos(sizes, files.get) == (1, files[1], 6.2)
    assert footprint.largest_of_macos({2: 6.7, 5: 0.1}, files.get) == (5, files[5], 0.1)
    assert footprint.largest_of_macos({2: 6.7, 6: 9.0}, files.get) is None
    assert footprint.largest_of_macos({}) is None


def test_a_folder_the_search_knows_nothing_of_is_zero_and_a_silent_search_is_unknown(tmp_path):
    says = _program(tmp_path / "says", 'case "$3" in */full) echo 65;; */empty) echo 0;; */words) echo "mdfind: no";; *) exit 1;; esac')
    got = spotlight.known([f"{tmp_path}/{n}" for n in ("full", "empty", "words", "fails")], program=says)
    assert list(got.values()) == [65, 0, None, None] and list(got)[0] == f"{tmp_path}/full"
    assert spotlight.known([]) == {}
    assert spotlight.count("/", program=str(tmp_path / "not-there")) is None


def test_the_folders_are_asked_at_the_same_time(tmp_path):
    """Each search answers only once all six have started, so a reader that asks one after another gets no answer."""
    here = tmp_path / "started"
    here.mkdir()
    waits = _program(tmp_path / "waits", f'touch "{here}/$3"; while [ "$(ls "{here}" | wc -l)" -lt 6 ]; do sleep 0.1; done; echo 7')
    assert set(spotlight.known([f"folder{n}" for n in range(6)], program=waits, timeout=120).values()) == {7}


def test_a_search_that_hangs_is_left_and_is_unknown(tmp_path):
    assert spotlight.count("/", program=_program(tmp_path / "hangs", "exec sleep 600"), timeout=0.5) is None


def _searcher(tmp_path, knows):
    """A search that knows the first `knows` of the files it is asked for, and no more than it is asked for."""
    return _program(tmp_path / "search", f'n=$(printf "%s" "$4" | grep -o kMDItemFSName | wc -l); '
                                         f'[ "$n" -gt {knows} ] && n={knows}; echo $n')


def _after(tmp_path, hours, knows):
    """behind_hours, `hours` after the first call."""
    at = dt.datetime(2030, 5, 1, 8, tzinfo=dt.timezone.utc) + dt.timedelta(hours=hours)
    return spotlight.behind_hours(str(tmp_path / "proof"), now=at, program=_searcher(tmp_path, knows))


def test_a_search_that_learns_of_new_files_is_not_behind(tmp_path):
    assert _after(tmp_path, 0, 99) is None, "nothing was left to ask for yet"
    assert [_after(tmp_path, h, 99) for h in (1, 2, 3)] == [0.0, 0.0, 0.0]


def test_a_search_that_stands_still_is_behind_by_the_oldest_file_it_does_not_know(tmp_path):
    for h in range(5):
        _after(tmp_path, h, 99)
    assert _after(tmp_path, 5, 4) == 1.0, "it knows the files of hours 0 to 3, and the one of hour 4 is an hour old"
    assert _after(tmp_path, 9, 4) == 5.0
    assert _after(tmp_path, 9.5, 0) == 9.5, "a search that lost everything is behind by all of them"
    assert _after(tmp_path, 10, 99) == 0.0, "and it is level again once it knows them"


def test_the_proof_files_do_not_pile_up_and_nothing_else_is_removed(tmp_path):
    (tmp_path / "proof").mkdir()
    (tmp_path / "proof" / "mine.txt").write_text("x")
    for h in range(0, 200, 10):
        behind = _after(tmp_path, h, 0)
    names = sorted(p.name for p in (tmp_path / "proof").iterdir())
    assert "mine.txt" in names and len(names) == 1 + 8 and behind == 80.0, (names, behind)


def test_a_search_that_gives_no_answer_is_unknown_and_never_level(tmp_path):
    _after(tmp_path, 0, 99)
    fails = _program(tmp_path / "fails", "exit 1")
    assert spotlight.behind_hours(str(tmp_path / "proof"), program=fails) is None
    (tmp_path / "a-file").write_text("x")
    assert spotlight.behind_hours(str(tmp_path / "a-file" / "proof"), program=fails) is None


def test_the_question_names_the_folder_and_a_home_folder_is_written_out(tmp_path):
    words = tmp_path / "words"
    asked = _program(tmp_path / "asked", f'printf "%s\\n" "$@" > {words}; echo 3')
    assert spotlight.count("~/Documents", program=asked) == 3
    assert words.read_text().splitlines() == ["-count", "-onlyin", os.path.expanduser("~/Documents"), spotlight.ANY_FILE]
