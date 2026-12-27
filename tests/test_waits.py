"""waits: what a command that only waits is waiting for, and that nothing else is called a wait."""
from __future__ import annotations

import os

import pytest

from claude_ops.waits import waits_for

END = "until grep -q '^detach end:' /tmp/a.log; do sleep 15; done"


def _line(path, text, start=False, then=""):
    return {"kind": "line", "path": path, "text": text, "start": start, "then": then}


@pytest.mark.parametrize("command, want", [
    (END, _line("/tmp/a.log", "detach end:", True)),
    (END + '; grep "exit \\|FAIL" /tmp/a.log | tail -5',
     _line("/tmp/a.log", "detach end:", True, 'grep "exit \\|FAIL" /tmp/a.log | tail -5')),
    (END + " && echo ok", _line("/tmp/a.log", "detach end:", True, "echo ok")),
    ("until grep -q done /tmp/a.log 2>/dev/null; do sleep 2m; done\ncat /tmp/a.log",
     _line("/tmp/a.log", "done", then="cat /tmp/a.log")),
    ("while ! grep -qF 'a.b*' /tmp/a.log\ndo sleep 5\ndone", _line("/tmp/a.log", "a.b*")),
    ("cd /srv/x && until grep -q ready out/a.log; do sleep 1; done", _line("/srv/x/out/a.log", "ready")),
    ("until grep -q ready ~/a.log; do sleep 1; done", _line(os.path.expanduser("~/a.log"), "ready")),
    ("while kill -0 4242 2>/dev/null; do sleep 10; done; wc -l x", {"kind": "process", "pid": 4242, "then": "wc -l x"}),
    ("until ! kill -0 4242; do sleep 10; done", {"kind": "process", "pid": 4242, "then": ""}),
    ("claude-ops checks 12 --repo owner/na.me --wait --timeout 60",
     {"kind": "checks", "repo": "owner/na.me", "number": 12, "then": ""}),
    ("claude-ops checks 12 --repo=owner/name --wait; echo done",
     {"kind": "checks", "repo": "owner/name", "number": 12, "then": "echo done"}),
])
def test_a_plain_wait_is_read(command, want):
    assert waits_for(command) == want


@pytest.mark.parametrize("command", [
    "", "sleep 5", "./run_tests.sh", "./release.sh; " + END,
    "until grep -q done /tmp/a.log; do ./step.sh; sleep 5; done",      # the body does work
    "until grep -q done /tmp/a.log; do sleep 5; ./step.sh; done",
    "until grep -q 'a.*b' /tmp/a.log; do sleep 5; done",               # a regular expression, not a text
    "until grep -q 'end$' /tmp/a.log; do sleep 5; done",
    "until grep -q 'exit .' /tmp/a.log; do sleep 5; done",             # a dot is any character, so this one ends
    "until grep -c done /tmp/a.log; do sleep 5; done",
    "until grep -vq done /tmp/a.log; do sleep 5; done",                # waits for another line than the text
    "until grep -q done $LOG; do sleep 5; done",                       # only the shell knew the path
    'until grep -q "$WORD" /tmp/a.log; do sleep 5; done',
    "until grep -q done /tmp/*.log; do sleep 5; done",
    "until grep -q done a.log; do sleep 5; done",                      # in a folder nobody named
    "until grep -q done /tmp/a.log /tmp/b.log; do sleep 5; done",
    "until grep -q done /tmp/a.log || test -e /tmp/stop; do sleep 5; done",
    "while grep -q busy /tmp/a.log; do sleep 5; done",                 # waits for the text to go away
    "until kill -0 4242; do sleep 5; done",                            # waits for a process to start
    "while kill -0 $PID; do sleep 5; done",
    "while kill -9 4242; do sleep 5; done",
    "claude-ops checks 12 --repo owner/name",                          # one look, no wait
    "claude-ops checks 12 --wait",                                     # which repository is not said
    "claude-ops checks $N --repo owner/name --wait",
    "claude-ops checks 12 --repo owner/name --wait || ./repair.sh",    # what follows depends on a failure
    "claude-ops checks 12 --repo owner/name --wait | tee /tmp/x",
    "until grep -q 'done /tmp/a.log; do sleep 5; done",                # a quote that never closes
])
def test_everything_else_is_no_wait(command):
    assert waits_for(command) is None


def test_the_folder_it_ran_in_completes_a_path():
    assert waits_for("until grep -q done a.log; do sleep 5; done", cwd="/srv")["path"] == "/srv/a.log"
    assert waits_for("cd sub; until grep -q done a.log; do sleep 5; done", cwd="/srv")["path"] == "/srv/sub/a.log"
