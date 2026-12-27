"""waits — what a shell command that only waits is waiting for.

A chat often starts a command in the background for one reason, to be woken when something has happened: a
line in a log, the end of a process, the checks of a pull request. Such a command dies with the chat, and
started again it is one more loop on the machine. A program that can watch the same thing itself (a
scheduler, a queue) needs to know what the command waited for, so `waits_for` reads it from the text.

    waits_for("until grep -q '^detach end:' /tmp/a.log; do sleep 15; done; tail /tmp/a.log")
    -> {"kind": "line", "path": "/tmp/a.log", "text": "detach end:", "start": True, "then": "tail /tmp/a.log"}
    waits_for("claude-ops checks 12 --repo owner/name --wait")
    -> {"kind": "checks", "repo": "owner/name", "number": 12, "then": ""}
    waits_for("while kill -0 4242 2>/dev/null; do sleep 10; done")
    -> {"kind": "process", "pid": 4242, "then": ""}

`then` is what the command would have done after its wait. None is the answer for everything else. A text
is read as a wait only when its whole form is known, so a loop that also does work in its body, a pattern
that is a regular expression, a path with a variable in it or a command before the wait is None, and
nothing that would have been lost is called a wait.
"""
from __future__ import annotations

import os
import re
import shlex

_QUIET = r"(?:\s+2>\s*/dev/null|\s+>\s*/dev/null\s+2>&1|\s+&>\s*/dev/null)?"
_LOOP = re.compile(r"(?P<how>until|while)\s+(?P<test>[^;\n]+?)" + _QUIET
                   + r"\s*(?:;|\n)\s*do\s+sleep\s+[\d.]+[smh]?\s*(?:;|\n)\s*done(?P<rest>.*)", re.S)
_CD = re.compile(r"cd\s+(?P<dir>[^\s;&|$`]+)\s*(?:&&|;|\n)\s*")
_THEN = re.compile(r"\s*(?:&&|;|\n)?\s*(?P<then>.*)", re.S)
#: what a pattern may not hold, for its text to be the text itself. A `^` in front is read as "at the start". A dot is
#: any character to grep, so a wait for a real one could last for ever, and only `grep -F` means the dot itself
_SPECIAL = re.compile(r"[\\\[\].*?+(){}|^$]")
#: what the shell would still have changed in a word
_SHELL = re.compile(r"[$`*?\[{]")


def _words(text: str) -> list[str] | None:
    try:
        return shlex.split(text)
    except ValueError:
        return None


def _line(words: list[str], folder: str | None) -> dict | None:
    """grep's own words, for one literal text in one named file."""
    if not words or words[0] != "grep" or len(words) < 4:
        return None
    flags, rest = [w for w in words[1:] if w.startswith("-")], [w for w in words[1:] if not w.startswith("-")]
    if len(rest) != 2 or not all(re.fullmatch(r"-[qsFE]+|--quiet|--silent|--fixed-strings", f) for f in flags):
        return None
    text, path = rest
    fixed = any("F" in f for f in flags if not f.startswith("--")) or "--fixed-strings" in flags
    start = not fixed and text.startswith("^")
    text = text[1:] if start else text
    if not text or (not fixed and _SPECIAL.search(text)):
        return None
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        if not folder:
            return None
        path = os.path.join(folder, path)
    return {"kind": "line", "path": os.path.normpath(path), "text": text, "start": start}


def _loop(command: str, folder: str | None) -> dict | None:
    m = _LOOP.fullmatch(command)
    if not m or _SHELL.search(re.sub(r"'[^']*'", "", m["test"])):
        return None
    words = _words(m["test"])
    if not words:
        return None
    negated = words[0] == "!"
    words = words[1:] if negated else words
    until = (m["how"] == "until") != negated      # the loop ends when the test succeeds
    if until:
        got = _line(words, folder)
    else:
        got = ({"kind": "process", "pid": int(words[2])}
               if len(words) == 3 and words[:2] == ["kill", "-0"] and words[2].isdigit() else None)
    return got and {**got, "then": _THEN.fullmatch(m["rest"])["then"].strip()}


def _checks(command: str) -> dict | None:
    first = re.split(r"[;&|\n<>]", command, maxsplit=1)[0]
    words = _words(first)
    if not words or words[:2] != ["claude-ops", "checks"] or "--wait" not in words or _SHELL.search(first):
        return None
    after = _THEN.fullmatch(command[len(first):])["then"]
    if after[:1] in ("&", "|", "<", ">"):
        return None
    repo = next((words[i + 1] for i, w in enumerate(words[:-1]) if w == "--repo"),
                next((w[len("--repo="):] for w in words if w.startswith("--repo=")), None))
    number = next((w for w in words[2:3] if w.isdigit()), None)
    if not number or not repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return None
    return {"kind": "checks", "repo": repo, "number": int(number), "then": after.strip()}


def waits_for(command: str, cwd: str | None = None) -> dict | None:
    """What `command` waits for before anything else, or None when it is no plain wait. `cwd` is the folder
    it ran in, for a file named without its folder; a `cd` in front of the wait is followed."""
    text, folder = command.strip(), cwd
    m = _CD.match(text)
    if m:
        there = os.path.expanduser(m["dir"].strip("'\""))
        folder = there if os.path.isabs(there) else os.path.join(cwd, there) if cwd else None
        text = text[m.end():]
    return _loop(text, folder) or _checks(text)
