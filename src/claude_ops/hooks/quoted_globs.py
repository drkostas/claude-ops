"""Refuse a command whose pattern argument is an unquoted glob (a PreToolUse hook).

Some flags take a pattern meant for the PROGRAM, not for the shell: grep's `--include`, find's
`-name`, ripgrep's `--glob`. Written without quotes, the shell expands the pattern first, and the
program never sees it. Under zsh an unmatched pattern stops only the ONE command it is in, and
the shell carries on, which is quieter and worse than an abort: after `;` the next command runs,
inside a loop body the rest of that iteration is skipped while later iterations complete, and
inside `$(...)` the substitution yields EMPTY with its line continuing, so a count or a test over
it reads zero and states a FALSE ANSWER instead of failing. Only `&&` actually stops. Under bash
the pattern silently becomes whatever happened to be in the current folder, or stays literal, and
the result is a search over the wrong set with no error at all. Measured across six shell contexts; the substitution case is the one that produces a
confident wrong answer, because the line completes and the missing part leaves no gap to notice.

This hook refuses such a command before it runs (exit 2, with the reason sent back to the model).
It reads the Bash tool call's command line, finds every simple command on it, and for each one
looks only at the flags that program documents as taking a literal pattern. When such a flag's
value holds a shell glob character and the raw command line shows that value unquoted and
unescaped, it is refused with the quoted form to use instead.

The check is deliberately narrow, because a hook that refuses correct work is worse than the fault
it prevents. A bare `ls *.py` is left alone: there the expansion is the point. Only a value bound
to a pattern-taking flag of a program that owns that flag is read at all, and a value that appears
quoted or backslash-escaped anywhere on the line goes through untouched.

With `--repair` the hook puts the quotes in itself where it is certain, so the command does not have
to be sent a second time: it exits 0 and answers with an `updatedInput` whose command has each
refused value in single quotes, and a sentence that names them. It gives no permission decision.
It refuses as without the flag when a value holds a character whose meaning single quotes would
change, when it cannot tell which text on the line the flag owns, when a pattern stands in a string
or a here-document given to a shell, or when quoting would change any word of the line.

The flags are in a JSON file, so a program this package has never heard of can be covered without a
release:

    {"programs": {"somesearch": ["--match", "--skip"]}}

A program named there is added to the built-in table rather than replacing it. With no file, the
built-in table is used alone.
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import ending
from claude_ops.hooks import commandline

#: shell characters that make a word a glob
GLOB = re.compile(r"[*?\[]")

#: per program, the flags whose value is a pattern the program itself matches, never the shell.
#: Keyed by the program's base name, so a full path still matches.
PROGRAMS: dict[str, tuple[str, ...]] = {
    "grep": ("--include", "--exclude", "--exclude-dir", "--include-dir"),
    "egrep": ("--include", "--exclude", "--exclude-dir", "--include-dir"),
    "fgrep": ("--include", "--exclude", "--exclude-dir", "--include-dir"),
    "rg": ("--glob", "--iglob", "-g", "--include", "--exclude"),
    "ripgrep": ("--glob", "--iglob", "-g"),
    "find": ("-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename"),
    "fd": ("--glob", "--exclude", "-E"),
}


def flags(argv: list[str]) -> dict[str, tuple[str, ...]]:
    """The program-to-flags table, with any file named by --config folded in."""
    table = {k: tuple(v) for k, v in PROGRAMS.items()}
    path = ""
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
        elif a.startswith("--config="):
            path = a.split("=", 1)[1]
    if not path:
        return table
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            got = ending.mapping(json.load(fh))
    except Exception as e:  # noqa: BLE001 - a hook with no config still does its job
        ending.unread(e, path)
        return table
    for name, got_flags in (got.get("programs") or {}).items():
        if isinstance(got_flags, list):
            table[str(name)] = tuple(table.get(str(name), ())) + tuple(str(f) for f in got_flags)
    return table


#: options of `xargs` whose value is the next word
XARGS_VALUE = {"-n", "-L", "-I", "-P", "-s", "-d", "-E", "-a", "-J", "-R", "-S"}


def run(words: list[str]) -> list[str]:
    """The words of the program a simple command runs in the end, without the assignments and the programs in front
    that only start it (`timeout 60 grep ...`, `rtk bypass grep ...`, `xargs grep ...`, `claude-ops detach -- grep ...`)."""
    words = commandline.unwrap(words)
    first = os.path.basename(words[0]) if words else ""
    if first == "xargs":
        i = 1
        while i < len(words) and words[i].startswith("-"):
            i += 2 if words[i] in XARGS_VALUE else 1
        return run(words[i:])
    if first == "claude-ops" and words[1:2] == ["detach"] and "--" in words:
        return run(words[words.index("--") + 1:])
    return words


def program(words: list[str]) -> str:
    """The base name of that program, or ""."""
    return os.path.basename((run(words) or [""])[0])


def patterns(words: list[str], known: tuple[str, ...]) -> list[tuple[str, str]]:
    """(flag, value) for every pattern-taking flag of this program that carries a glob character."""
    out: list[tuple[str, str]] = []
    for i, word in enumerate(words):
        flag, value = "", ""
        if "=" in word and word.split("=", 1)[0] in known:
            flag, value = word.split("=", 1)
        elif word in known and i + 1 < len(words):
            flag, value = word, words[i + 1]
        if flag and value and GLOB.search(value):
            out.append((flag, value))
    return out


def quoted(command: str, value: str) -> bool:
    """Whether the raw command line shows this value quoted or its glob characters escaped.

    `parse` resolves quoting, so a value it hands back says nothing about how it was written. The
    raw line is the only place that answer lives, and anything but a bare occurrence is left alone:
    a hook that cannot tell quoted from bare must not refuse.
    """
    if f"'{value}'" in command or f'"{value}"' in command:
        return True
    if re.search(r"\\[*?\[]", command):
        return True
    # the word ends where the value does: `*.ts` does not stand bare in `'--include=*.tsx'`
    bare = re.search(rf"(?<![\'\"\w]){re.escape(value)}(?=$|[\s;|&()<>`])", command)
    return bare is None


def found(command: str, table: dict[str, tuple[str, ...]], depth: int = 0) -> tuple[list[str], list[str], list[str]]:
    """Each bare pattern of the line as it is written, the way to write it, and its flag. A line that a shell is given
    (`bash -c "..."`) is read too, since that shell expands what stands bare in it."""
    bare, fixes, wants = [], [], []
    for simple in commandline.parse(command):
        words = run(simple.get("words") or [])
        if not words:
            continue
        inner = commandline.inner_line({"names": {}, "heredoc": None, **simple, "words": words}) if depth < 3 else None
        if inner:
            for into, more in zip((bare, fixes, wants), found(inner, table, depth + 1)):
                into += more
        known = table.get(os.path.basename(words[0]), ())
        for flag, value in patterns(words, known):
            if quoted(command, value):
                continue
            joined = f"{flag}={value}" if f"{flag}={value}" in command else f"{flag} {value}"
            fixed = f"{flag}='{value}'" if "=" in joined else f"{flag} '{value}'"
            bare, fixes, wants = bare + [f"`{joined}`"], fixes + [fixed], wants + [flag]
    return bare, fixes, wants


def check(payload: dict, argv: list[str] | None = None) -> str | None:
    """Why this tool call is refused, or None."""
    if payload.get("tool_name") != "Bash":
        return None
    command = str((payload.get("tool_input") or {}).get("command", ""))
    if not command:
        return None
    bare, fixes, wants = found(command, flags(list(argv or [])))
    if not bare:
        return None
    one = len(set(bare)) == 1
    return (f"{commandline.named(bare)} {'leaves the pattern' if one else 'leave their patterns'} for the shell to expand, and "
            f"{commandline.named(wants)} {'wants' if len(set(wants)) == 1 else 'want'} {'it' if one else 'them'} "
            f"whole. Under zsh an unmatched pattern stops only this one command while the "
            f"shell carries on, so inside $(...) it yields empty and the line states a false "
            f"answer, and under bash it silently searches the wrong set. Write {commandline.named(fixes)}")


#: a value with one of these means something else inside single quotes
UNSAFE = re.compile(r"""[$`{~'"\\]""")


def _read(command: str) -> list[tuple]:
    """What quoting must not change: the words of each simple command and its here-document."""
    return [(c["words"], c["heredoc"]) for c in commandline.parse(command)]


def repaired(command: str, table: dict[str, tuple[str, ...]]) -> str | None:
    """The command with every refused pattern in single quotes, or None when that is not certain."""
    bare, fixes, _ = found(command, table)
    new = command
    for shown, fix in dict(zip(bare, fixes)).items():
        written = shown.strip("`")
        if UNSAFE.search(written):
            return None
        # a whole word as written; `(` or a quote right after it would belong to the same word
        new, places = re.subn(rf"(?<!\S){re.escape(written)}(?=$|[ \t\n;&|)])", lambda _m: fix, new)
        # more places than findings: one of them is another program's text
        if places != bare.count(shown):
            return None
    if new == command or found(new, table)[0] or _read(new) != _read(command):
        return None
    return new


@ending.ends
def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    payload = json.load(sys.stdin)
    why = check(payload, args)
    if why and "--repair" in args:
        tool_input, table = payload["tool_input"], flags(args)
        command = str(tool_input["command"])
        new = repaired(command, table)
        if new is not None:
            note = f"The hook quoted {commandline.named(found(command, table)[1])}, which the shell would have expanded."
            spec = {"hookEventName": "PreToolUse", "updatedInput": {**tool_input, "command": new}, "additionalContext": note}
            print(json.dumps({"hookSpecificOutput": spec}))
            return 0
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
