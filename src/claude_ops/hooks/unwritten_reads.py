"""Refuse a command that switches a write off and then reads it back (a PreToolUse hook).

Some flags exist to stop a program recording something. Used together with a read of that very
record, in one command, they produce the quietest kind of wrong answer there is: nothing fails, and
the read returns whatever the LAST run left behind, which is usually an unrelated piece of work.
Every question asked afterwards is answered confidently about the wrong subject.

The case this was built for is `git fetch --no-write-fetch-head` followed by a read of FETCH_HEAD.
The flag's whole purpose is to leave FETCH_HEAD alone, so the read answers about the previous fetch,
in the same repository, by a different caller. Two measured consequences: two different pull requests
were reported identical, which is impossible and is the only reason it was noticed, and on another
occasion a pull request was reported as touching no files and merging cleanly when it did neither.

WHY THIS IS A CHECK AND NOT A NOTE. A written warning about this exact pair already existed and had
been read by the person who then made the mistake again. Nobody consults a note before typing a
command that has always worked, and the command looks ordinary. A check fires at the moment the
command is typed, which is the only moment the knowledge is of any use.

WHAT IT READS, and why that choice removes the false positives on its own. It works from the WORDS of
the simple commands on the line, never from the raw text. A note, a comment or a here-document that
mentions both halves contributes no words, so writing about this fault is never mistaken for
committing it. That distinction matters more than it looks: a first attempt to measure how often the
fault occurs counted 1,175 cases and nearly all of them were notes about the problem rather than the
problem.

WHAT IT DOES NOT CATCH, stated plainly rather than discovered later. The two halves must be on one
command line. Split across two separate tool calls, the flag is gone from view by the time the read
happens and this hook cannot see the pairing. Every measured case was the single-line kind, so the
narrow version is worth having, but it is not a complete guard and must not be described as one.

The pairs are data, so another one is a line of JSON rather than new code:

    {"pairs": [{"program": "sometool", "flag": "--no-record", "reads": ["LAST_RUN"],
                "instead": "sometool --record", "why": "the file keeps the previous run's value"}]}

A pair named in the file is added to the built-in list. With no file, the built-in list is used alone.
"""
from __future__ import annotations

import json
import os
import sys

from claude_ops.hooks import commandline

#: Each pair is a flag that suppresses a write, and the names whose appearance on the same command
#: line means that write is being read back. `subcommand`, when given, must also be a word of the
#: same simple command, so an unrelated program's identical flag is left alone.
PAIRS: tuple[dict, ...] = (
    {
        "program": "git",
        "subcommand": "fetch",
        "flag": "--no-write-fetch-head",
        "reads": ("FETCH_HEAD",),
        "instead": "git fetch origin <refspec>",
        "why": ("the flag's whole job is to leave FETCH_HEAD alone, so the read answers about the "
                "PREVIOUS fetch in this repository, by whoever ran it, with no error"),
    },
)


def pairs(argv: list[str]) -> tuple[dict, ...]:
    """The built-in pairs, with any file named by --config folded in."""
    out = list(PAIRS)
    path = ""
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
        elif a.startswith("--config="):
            path = a.split("=", 1)[1]
    if not path:
        return tuple(out)
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            got = json.load(fh)
    except Exception:  # noqa: BLE001 - a hook with no readable config still does its job
        return tuple(out)
    for p in got.get("pairs") or []:
        if isinstance(p, dict) and p.get("program") and p.get("flag") and p.get("reads"):
            out.append({
                "program": str(p["program"]),
                "subcommand": str(p["subcommand"]) if p.get("subcommand") else "",
                "flag": str(p["flag"]),
                "reads": tuple(str(r) for r in p["reads"]),
                "instead": str(p.get("instead") or ""),
                "why": str(p.get("why") or ""),
            })
    return tuple(out)


def program(words: list[str]) -> str:
    """The base name of the program a simple command runs, past leading assignments and wrappers."""
    skip = {"env", "command", "builtin", "exec", "nohup", "time", "sudo", "doas"}
    for word in words:
        if "=" in word and not word.startswith("-") and word.split("=", 1)[0].isidentifier():
            continue
        if os.path.basename(word) in skip:
            continue
        return os.path.basename(word)
    return ""


def reads_it(words: set[str], name: str) -> bool:
    """Whether any word on the line reads this record.

    The bare name is not the only spelling: the record is also read by path (`.git/FETCH_HEAD`) and as
    a revision with a path after it (`FETCH_HEAD:some/file`). Matching only the bare word would let the
    two commonest written forms through, which is the opposite of the point.
    """
    for word in words:
        if word == name or word.endswith("/" + name):
            return True
        head = word.split(":", 1)[0]
        if head == name or head.endswith("/" + name):
            return True
    return False


def check(payload: dict, argv: list[str] | None = None) -> str | None:
    """Why this tool call is refused, or None."""
    if payload.get("tool_name") != "Bash":
        return None
    command = str((payload.get("tool_input") or {}).get("command", ""))
    if not command:
        return None
    simples = commandline.parse(command)
    if not simples:
        return None
    # Every word of the line, because the suppression and the read-back are often two commands
    # joined by && or ;, which is the shape every measured case had.
    line_words = {w for s in simples for w in (s.get("words") or [])}
    for pair in pairs(list(argv or [])):
        suppressed = False
        for simple in simples:
            words = simple.get("words") or []
            if program(words) != pair["program"]:
                continue
            if pair["subcommand"] and pair["subcommand"] not in words:
                continue
            if pair["flag"] in words:
                suppressed = True
                break
        if not suppressed:
            continue
        read_back = [name for name in pair["reads"] if reads_it(line_words, name)]
        if not read_back:
            continue
        instead = f" Write `{pair['instead']}` instead." if pair["instead"] else ""
        why = f", because {pair['why']}" if pair["why"] else ""
        return (f"`{pair['flag']}` stops {pair['program']} writing {read_back[0]}, and this same "
                f"command reads {read_back[0]} back{why}. Nothing fails, so every answer that "
                f"follows describes whatever the previous run left there.{instead}")
    return None


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        payload = json.load(sys.stdin)
        why = check(payload, args)
    except Exception:  # noqa: BLE001 - a broken hook must never stop work
        return 0
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
