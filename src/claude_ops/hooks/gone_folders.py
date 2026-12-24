"""Say that a folder a call names was removed, and the command that brings it back (a tool hook that refuses nothing).

A program that removes finished git worktrees by itself saves a disk, and it surprises the session that comes back
to one of them. The session reads "no such file or directory", takes its work for lost, and starts to look for it.
The program knew better at the moment it removed the folder. So it keeps a list, one JSON object on each line:

    {"path": "/work/api-fix", "words": "The folder /work/api-fix is gone. ... This brings it back: git worktree add ..."}

and this hook reads the list when a call names a folder on it, or something in one, that is not on the disk. It adds
`words` to the session's context before the call runs. The newest line of a folder counts, since a folder can come
back and go again, and a folder that is there is never mentioned. The call itself always goes on.

What it reads of a call. For Bash it is each word of the command that holds a slash, taken from the folder the
session stands in, with `~` and `$HOME` replaced. A word with a wildcard or a variable in it counts as the folder in
front of that, and a web address does not count. For a file tool it is the file's path. The session's own folder is read
too. A command with `worktree add` in it is left alone, because it is on its way to bring one back.

The lists are `--list FILE`, as often as needed, else `CLAUDE_OPS_GONE_FOLDERS` with a `:` between two files. Without
a list, or before the first line is written, the hook says nothing.

What it costs. Each word costs one look at the disk. The list is opened when one of them is not there, and that is
often, because a file to be made, a branch name with a slash and a pattern of sed look like a missing path too. Only the
newest megabyte of it is read, some thousand folders, which takes a few milliseconds however long the list grows. So the
program that writes the list may keep every line, and a folder further back than that is not mentioned any more.
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import ending

#: what ends a word that may be a path. A quote ends one too, so a path in quotes is read without them
WORD = re.compile(r"[^\s'\"`;|&<>()=,]+")
#: the most folders one call is told about, so a long list of paths stays short in the context
MOST = 3
#: how much of a list is read, from its end, where the newest lines are
NEWEST = 1024 * 1024
#: where the part of a word begins that only the shell can read, a wildcard or a variable
OPEN = re.compile(r"[*?$\[{]")


def lists(argv: list[str]) -> list[str]:
    """The files named by --list, else by the environment."""
    out = []
    for i, a in enumerate(argv):
        if a == "--list" and i + 1 < len(argv):
            out.append(argv[i + 1])
        elif a.startswith("--list="):
            out.append(a.split("=", 1)[1])
    return [os.path.expanduser(p) for p in out or os.environ.get("CLAUDE_OPS_GONE_FOLDERS", "").split(":") if p]


def paths(payload: dict) -> list[str]:
    """Every path the call names, absolute, in the order it names them, the session's own folder last."""
    ti = payload.get("tool_input") or {}
    cwd = str(payload.get("cwd") or "/")
    home = os.path.expanduser("~")
    words = [str(ti[k]) for k in ("file_path", "notebook_path", "path") if ti.get(k)]
    if payload.get("tool_name") == "Bash":
        command = str(ti.get("command", ""))
        if re.search(r"\bworktree\s+add\b", command):
            return []
        words += [w for w in WORD.findall(command) if "/" in w]
    out = []
    for w in words:
        if "://" in w:
            continue
        w = re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/|$)", lambda _: home, w)
        if (cut := OPEN.search(w)):
            w = w[:cut.start()].rpartition("/")[0] or ("/" if w.startswith("/") else ".")
        out.append(os.path.normpath(os.path.join(cwd, w)))
    return list(dict.fromkeys([*out, os.path.normpath(cwd)]))


def newest_lines(name: str) -> list[str]:
    """The lines of the last NEWEST bytes of the file, without the one the cut goes through."""
    with open(name, "rb") as f:
        start = max(0, f.seek(0, os.SEEK_END) - NEWEST)
        f.seek(max(0, start - 1))
        data = f.read()
    if start:
        data = data.partition(b"\n")[2]        # the byte before the cut is read too, so a cut between two lines loses none
    return data.decode("utf-8", "replace").splitlines()


def told(gone: list[str], files: list[str]) -> list[str]:
    """The words of the newest line for each listed folder that is not on the disk and that one of `gone` is, or is in."""
    out: dict[str, str] = {}
    for name in files:
        try:
            lines = newest_lines(name)
        except FileNotFoundError:
            continue                          # nothing was removed yet
        for line in reversed(lines):
            try:
                row = json.loads(line)
                folder, words = os.path.normpath(row["path"]), str(row["words"])
            except (ValueError, KeyError, TypeError):
                continue                      # a line cut off by a full disk says nothing about the others
            if folder not in out and any(p == folder or p.startswith(folder + "/") for p in gone) and not os.path.isdir(folder):
                out[folder] = words
    return list(out.values())[:MOST]


def check(payload: dict, argv: list[str]) -> str:
    """What to add to the session's context, or ""."""
    files = lists(argv)
    gone = [p for p in paths(payload) if not os.path.lexists(p)] if files else []
    return "\n".join(told(gone, files)) if gone else ""


@ending.ends
def main(argv: list[str] | None = None) -> int:
    payload = json.load(sys.stdin)
    words = check(payload, list(sys.argv[1:] if argv is None else argv))
    if words:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": payload.get("hook_event_name") or "PreToolUse",
                                                 "additionalContext": words}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
