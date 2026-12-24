"""What a Mac does not say about itself: how large every program is, and what its own search knows."""
from __future__ import annotations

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


@mac
def test_every_users_processes_are_in_the_table():
    sizes = footprint.every_gb(timeout=120)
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


def test_the_question_names_the_folder_and_a_home_folder_is_written_out(tmp_path):
    words = tmp_path / "words"
    asked = _program(tmp_path / "asked", f'printf "%s\\n" "$@" > {words}; echo 3')
    assert spotlight.count("~/Documents", program=asked) == 3
    assert words.read_text().splitlines() == ["-count", "-onlyin", os.path.expanduser("~/Documents"), spotlight.ANY_FILE]
