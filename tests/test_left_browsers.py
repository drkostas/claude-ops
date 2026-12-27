"""A browser that a tool left running is found, and a person's own browser never is."""
from __future__ import annotations

import pytest

from claude_ops import left_browsers, proclist

NOW = 1_000_000.0
OLD = NOW - 5 * 3600
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
HELPER = "/Applications/Google Chrome.app/Contents/Frameworks/Helpers/Google Chrome Helper (Renderer)"
PROFILE = "--user-data-dir=/var/folders/ab/cd/T/audit.x1"


def rows(*those):
    """{pid: (row, words)} of (pid, parent, start, words)."""
    return {pid: (proclist.Process(ppid, pid, 501, started, False, "x"), words) for pid, ppid, started, words in those}


def found(*those, **more):
    return left_browsers.left(rows=rows(*those), now=NOW, size=lambda pid: 0.1, **more)


def test_a_browser_without_its_tool_is_found_with_all_its_processes():
    one, = found((10, 1, OLD, [CHROME, "--headless", PROFILE]), (11, 10, OLD, [HELPER, "--type=gpu"]),
                 (12, 11, OLD + 5, [HELPER, "--type=renderer"]))
    assert one.pids == (10, 11, 12) and one.started == OLD and one.profile == "/var/folders/ab/cd/T/audit.x1"
    assert one.gb == pytest.approx(0.3)


def test_helpers_that_outlive_their_browser_are_one_browser():
    one, = found((11, 1, OLD, [HELPER, "--type=renderer", PROFILE]), (12, 1, OLD, [HELPER, "--type=renderer", PROFILE]))
    assert set(one.pids) == {11, 12}


@pytest.mark.parametrize("words", [
    [CHROME],                                                                        # a person's own, with a window
    [CHROME, "--user-data-dir=/Users/me/Library/Application Support/Work"],          # and with a second profile
    [CHROME, "--user-data-dir=/Users/me/tmp/x"],                                     # tmp is not at the start of the path
    ["/usr/bin/python3", "check_chrome.py", "--headless"],                           # a tool that is not a browser
    [CHROME, "https://example.org/--headless"],                                      # a page of that name
    None,                                                                            # words that could not be read
])
def test_what_is_no_test_browser_never_counts(words):
    assert found((10, 1, OLD, words)) == []


def test_a_tool_that_still_runs_keeps_its_browser():
    assert found((9, 1, OLD, ["/usr/bin/python3", "audit.py"]), (10, 9, OLD, [CHROME, "--headless"])) == []


def test_it_counts_only_after_three_hours():
    assert found((10, 1, NOW - 3 * 3600 + 60, [CHROME, "--headless"])) == []
    assert len(found((10, 1, NOW - 3 * 3600 - 60, [CHROME, "--headless"]))) == 1
    assert len(found((10, 1, NOW - 60, [CHROME, "--headless"]), older_than_s=30)) == 1


def test_a_profile_that_a_new_browser_uses_is_not_left_behind():
    assert found((10, 1, OLD, [HELPER, PROFILE]), (20, 1, NOW - 60, [CHROME, "--headless", PROFILE])) == []


@pytest.mark.parametrize("words,profile", [
    ([CHROME, PROFILE], "/var/folders/ab/cd/T/audit.x1"), (["firefox", "-profile", "/tmp/ff"], "/tmp/ff"), ([CHROME], None)])
def test_the_profile_is_read_in_the_forms_browsers_take(words, profile):
    assert left_browsers.profile_of(words) == profile


def test_the_largest_comes_first():
    got = left_browsers.left(rows=rows((10, 1, OLD, [CHROME, "--headless"]), (20, 1, OLD, [CHROME, "--headless=new"])),
                             now=NOW, size={10: 0.1, 20: 0.7}.get)
    assert [one.pids for one in got] == [(20,), (10,)]


def test_no_list_of_processes_is_no_answer(monkeypatch, capsys):
    monkeypatch.setattr(proclist, "snapshot", lambda: None)
    assert left_browsers.left() is None
    assert left_browsers.main([]) == 2 and "could not be read" in capsys.readouterr().err


def test_the_command_says_what_it_found(monkeypatch, capsys):
    monkeypatch.setattr(proclist, "snapshot", lambda: rows((10, 1, 1000.0, [CHROME, "--headless", PROFILE])))
    assert left_browsers.main(["--hours", "1"]) == 0
    out = capsys.readouterr().out
    assert "audit.x1" in out and "1 browser(s) left behind" in out
