"""Keep a shell script from reading `$?` after a command substitution in the same command (a PreToolUse hook).

`$?` is the exit status of the most recent command, and a command substitution is a command. In
`cmd; echo "$(date +%H:%M) cmd exited $?"` the substitution runs first, so `$?` is the status of
`date`, nearly always 0, and a script that logs or tests it reports success for a command that failed.
The same holds across the words of one simple command: bash expands them from left to right, so in
`cmd; echo $(date) exited $?`, `a=$(date) rc=$?` or a here-document whose command has a substitution,
`$?` is the substitution's status too. The fix is to save the status on its own statement before
anything else runs:

    cmd; rc=$?; echo "$(date +%H:%M) cmd exited $rc"

After a pipe, bash keeps the status of each command of the pipe in `PIPESTATUS`.

This hook reads what a tool call would write into a shell script and refuses it (exit 2, with the
reason sent back to the model) when the text reads `$?` later in the same simple command as a `$(...)`
or a backtick substitution. A command ends at `;`, `&`, `|`, a parenthesis or the end of a line (a
backslash before the newline continues it), and the body of an unquoted here-document belongs to the
command that opened it, since the shell expands it after that command's words:

- a Write of a file whose name ends in `.sh` or whose first line runs sh or bash (`#!/bin/sh`,
  `#!/bin/bash`, `#!/usr/bin/env bash`);
- an Edit or MultiEdit of such a file: the edit is applied to the file as it is, and only a line the
  file did not already have is refused;
- text a Bash command writes into such a file (a here-document, `echo` or `printf` redirected, piped
  into `tee`, or the replacement of a `sed -i` or `perl -i -p` substitution), read by `commandline`,
  shared with the other hooks;
- a foreground Bash command line itself (including a here-document it runs as shell commands), where
  the refusal names only the shape and never quotes text from the command.

Single quotes, a quoted here-document, a comment
and an escaped `\\$?` are text. `rc=$?` on its own statement, a plain `"$?"`, a `$?` before the
substitution, a `$?` inside a substitution of its own and a `$?` inside `$(( ... ))` with no substitution
before it go through. Text with no `$?` or `${?` in it (a Write's, or the file's after an Edit) is not
scanned at all. On anything unexpected the call goes through: a broken hook must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`).

A command run in the background (a Bash call with `run_in_background`) is reported by its exit status,
which is the status of the last command it ran. So a watch on a check (`gh pr checks <n> --watch`,
`gh run watch <id> --exit-status` or `claude-ops checks <n> --wait`) followed by `echo "rc=$?" >> log`,
or piped into `tail`, is reported as a success when the check failed. Such a call is refused when the
gate's status does not reach the
command's exit: another command runs after it, its output is piped (without pipefail), or `||` runs a
command other than a failing exit when it fails. These go through: the watch as the only or last
command, joined to the next with `&&`, tested in an if, elif, while or until condition or after `!`,
with `set -e` before it, piped after `set -o pipefail`, followed by `|| exit 1`, and a command whose
first exit after the watch is `exit "$rc"` of a variable saved with `rc=$?` straight after the watch, or
an `exit $?` straight after it. Several watches may each save their own status and the command end with
`exit $rc` of a variable that is their sum or bitwise or (`rc=$((r1 + r2))`; a product, a difference, a
comparison or `&&` can be 0 when a watch failed, so it carries nothing), or with tests joined by `&&` that each
pass only on 0 (`[ $r1 -eq 0 ] && [ $r2 -eq 0 ]`). A watch in the body of a for, while or until loop is refused unless
`|| exit 1` after it or `set -e` before it ends the loop at the first failure, since a loop gives only
its last round's status. A command in the foreground is not read, since its output and status are read
when it ends.

    claude-ops hook stale-status      # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.stale_status
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import commandline, ending

#: a first line that runs sh or bash, directly or through env (with env's own options)
SHEBANG = re.compile(r"^#!\s*(?:\S*/)?(?:env\s+(?:-\S+\s+)*)?(?:sh|bash)(?:\s|$)")
#: the characters that end a word outside quotes
BREAKS = set(" \t\n;&|<>()")
#: the ones that also end the simple command (with the newline, handled on its own)
ENDS = set(";&|()")
#: what a status read is written as
READS = ("$?", "${?")


class Word:
    """The simple command being read: whether a command substitution in it has already run."""

    def __init__(self):
        self.ran = False


class Scanner:
    """Reads shell text and records where `$?` follows a command substitution in the same command.

    Each method takes the index to read from and returns the index after what it read. `hits` holds
    the line number of each such `$?`, counted from `base` (the line before the text's first)."""

    def __init__(self, text: str, base: int = 0):
        self.t = text
        self.n = len(text)
        self.base = base
        self.hits: list[int] = []

    def line(self, i: int) -> int:
        return self.base + self.t.count("\n", 0, i) + 1

    def hit(self, i: int) -> None:
        self.hits.append(self.line(i))

    # ---- statements and words
    def script(self, i: int, closer: str | None = None) -> int:
        """Read statements from i until `closer` (")" for `$(...)`) or the end. Returns the index after
        the closer."""
        word = Word()                                  # the simple command being read
        depth = 0                                      # subshell parentheses opened inside
        heredocs: list[tuple[str, bool, bool, Word]] = []   # (delimiter, quoted, strip tabs, its command)
        fresh = True                                   # nothing of the current word read yet
        while i < self.n:
            c = self.t[i]
            if c == "\n":
                i += 1
                for delim, quoted, strip, cmd in heredocs:
                    i = self.heredoc(i, delim, quoted, strip, cmd)
                heredocs = []
                word, fresh = Word(), True
                continue
            if c == "<" and self.t.startswith("<<", i) and not self.t.startswith("<<<", i):
                i, doc = self.heredoc_start(i + 2)
                if doc:
                    heredocs.append(doc + (word,))     # its body is expanded after its command's words
                fresh = True
                continue
            if c in BREAKS:
                if c == "(":
                    depth += 1
                elif c == ")":
                    if depth:
                        depth -= 1
                    elif closer == ")":
                        return i + 1
                if c in ENDS:
                    word = Word()
                fresh = True
                i += 1
                continue
            if c == "#" and fresh:
                end = self.t.find("\n", i)
                i = self.n if end < 0 else end
                continue
            fresh = False
            i = self.word_part(i, word, top=True)
        return i

    def word_part(self, i: int, word: Word, top: bool) -> int:
        """Read one piece of a word outside double quotes: an escape, a quoted string, an expansion or
        one plain character."""
        c = self.t[i]
        if c == "\\":
            return i + 2
        if c == "'" and top:
            end = self.t.find("'", i + 1)
            return self.n if end < 0 else end + 1
        if c == '"':
            return self.quoted(i + 1, word, '"')
        if c == "`":
            return self.backtick(i, word)
        if c == "$":
            return self.dollar(i, word, top)
        return i + 1

    def quoted(self, i: int, word: Word, closer: str | None) -> int:
        """Read the inside of a double-quoted string (closer '"') or of an unquoted here-document's body
        (closer None, to the end), sharing the word's state. Returns the index after the closer."""
        while i < self.n:
            c = self.t[i]
            if closer and c == closer:
                return i + 1
            if c == "\\":
                i += 2
            elif c == "`":
                i = self.backtick(i, word)
            elif c == "$":
                i = self.dollar(i, word, top=False)
            else:
                i += 1
        return i

    # ---- expansions
    def dollar(self, i: int, word: Word, top: bool) -> int:
        t = self.t
        nxt = t[i + 1] if i + 1 < self.n else ""
        if nxt == "?":
            if word.ran:
                self.hit(i)
            return i + 2
        if t.startswith("$((", i):
            return self.arithmetic(i + 3, word)
        if nxt == "(":
            i = self.script(i + 2, closer=")")
            word.ran = True
            return i
        if nxt == "{":
            if t.startswith("${?", i) and word.ran:
                self.hit(i)
            return self.brace(i + 2, word)
        if nxt == "'" and top:                         # $'...', with its own backslash escapes
            j = i + 2
            while j < self.n and t[j] != "'":
                j += 2 if t[j] == "\\" else 1
            return j + 1
        return i + 1

    def arithmetic(self, i: int, word: Word) -> int:
        """Read the inside of `$(( ... ))`, sharing the word's state. Returns the index after `))`."""
        depth = 0
        while i < self.n:
            c = self.t[i]
            if c == "(":
                depth += 1
                i += 1
            elif c == ")":
                if depth == 0 and self.t.startswith("))", i):
                    return i + 2
                depth = max(0, depth - 1)
                i += 1
            elif c in "\\`$\"'":
                i = self.word_part(i, word, top=True)
            else:
                i += 1
        return i

    def brace(self, i: int, word: Word) -> int:
        """Read the inside of `${...}`, sharing the word's state. Returns the index after `}`."""
        while i < self.n:
            c = self.t[i]
            if c == "}":
                return i + 1
            i = self.word_part(i, word, top=True) if c in "\\`$\"'" else i + 1
        return i

    def backtick(self, i: int, word: Word) -> int:
        """Read a backtick substitution starting at i, scan its inside as a script of its own, and mark
        the word. Returns the index after the closing backtick."""
        j = i + 1
        while j < self.n and self.t[j] != "`":
            j += 2 if self.t[j] == "\\" else 1
        inner = re.sub(r"\\([`$\\])", r"\1", self.t[i + 1:j])
        sub = Scanner(inner, self.line(i) - 1)          # removing escapes keeps every newline
        sub.script(0)
        self.hits.extend(sub.hits)
        word.ran = True
        return j + 1

    # ---- here-documents
    def heredoc_start(self, i: int) -> tuple[int, tuple[str, bool, bool] | None]:
        """Read the delimiter after `<<` (or `<<-`). Returns the index after it and (delimiter, quoted,
        strip tabs), or None when there is none."""
        strip = self.t.startswith("-", i)
        i += 1 if strip else 0
        while i < self.n and self.t[i] in " \t":
            i += 1
        start = i
        while i < self.n and self.t[i] not in BREAKS:
            i += 1
        raw = self.t[start:i]
        if not raw:
            return i, None
        quoted = any(q in raw for q in "'\"\\")
        return i, (re.sub(r"['\"\\]", "", raw), quoted, strip)

    def heredoc(self, i: int, delim: str, quoted: bool, strip: bool, cmd: Word | None = None) -> int:
        """Read a here-document's body from i to its delimiter line. An unquoted body is one string, read
        as part of the command that opened it (`cmd`). Returns the index after the delimiter line, or i itself when no line ends
        it (`<<` was a shift in `(( x << 2 ))`, or the text is a piece of a script), so the text after it
        is read as statements."""
        start = i
        while i < self.n:
            end = self.t.find("\n", i)
            end = self.n if end < 0 else end
            line = self.t[i:end]
            if (line.lstrip("\t") if strip else line) == delim:
                if not quoted:
                    self.body(start, i, cmd or Word())
                return min(end + 1, self.n)
            i = end + 1
        return start

    def body(self, start: int, end: int, cmd: Word) -> None:
        sub = Scanner(self.t[start:end], self.line(start) - 1)
        sub.quoted(0, cmd, None)
        self.hits.extend(sub.hits)


def stale_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) for each line of shell text that reads `$?` after a command substitution in
    the same command, each line once."""
    if not any(r in text for r in READS):            # no status read, nothing to find
        return []
    sc = Scanner(text)
    sc.script(0)
    lines = text.splitlines()
    return [(n, lines[n - 1] if n - 1 < len(lines) else "") for n in sorted(set(sc.hits))]


def first_line(path: str) -> str:
    if not os.path.isfile(path):               # opening a named pipe waits for whoever writes to it
        return ""
    try:
        with open(path, errors="replace") as f:
            return f.readline()
    except OSError:
        return ""


def is_shell(path: str, text: str = "") -> bool:
    """Whether a file is a shell script: its name ends in .sh, or its first line (the new text's when it
    starts with one, else the file's own) runs sh or bash."""
    if path.endswith(".sh"):
        return True
    head = text.split("\n", 1)[0] if text.startswith("#!") else first_line(path)
    return bool(SHEBANG.match(head))


def read(path: str) -> str | None:
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def edited(path: str, edits: list[dict]) -> tuple[str, str] | None:
    """(the file as it is, the file after these edits), or None when the file cannot be read or an
    edit's old text is not in it."""
    old = read(path)
    if old is None:
        return None
    new = old
    for e in edits:
        a, b = str(e.get("old_string", "")), str(e.get("new_string", ""))
        if not a or a not in new:
            return None
        new = new.replace(a, b) if e.get("replace_all") else new.replace(a, b, 1)
    return old, new


def new_hits(old: str, new: str) -> list[tuple[int, str]]:
    """The lines of `new` that read a stale `$?` and are not such a line in `old` already."""
    if not any(r in new for r in READS):             # the edited file reads no status: skip both scans
        return []
    before: dict[str, int] = {}
    for _, line in stale_lines(old):
        before[line] = before.get(line, 0) + 1
    out = []
    for n, line in stale_lines(new):
        if before.get(line):
            before[line] -= 1
        else:
            out.append((n, line))
    return out


def findings(payload: dict) -> list[tuple[str, int, str]]:
    """(file, line number, line) for each stale `$?` this tool call would write into a shell script."""
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    out: list[tuple[str, int, str]] = []
    if tool == "Bash":
        for path, text in commandline.writes(str(ti.get("command", "")), cwd):
            if is_shell(path, text):
                out += [(path, n, line) for n, line in stale_lines(text)]
        return out
    path = str(ti.get("file_path") or "")
    if not path or tool not in ("Write", "Edit", "MultiEdit"):
        return out
    path = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))
    if tool == "Write":
        text = str(ti.get("content", ""))
        return [(path, n, line) for n, line in stale_lines(text)] if is_shell(path, text) else []
    edits = [ti] if tool == "Edit" else [e for e in ti.get("edits") or [] if isinstance(e, dict)]
    if not is_shell(path):
        return out
    both = edited(path, edits)
    if both:
        return [(path, n, line) for n, line in new_hits(*both)]
    for e in edits:                                    # the file cannot be read: judge the new text alone
        out += [(path, n, line) for n, line in stale_lines(str(e.get("new_string", "")))]
    return out


# --- a background command that hides a gate's exit ------------------------------------------------

#: commands that wait for something and exit non-zero when it failed: the words they start with and the
#: flag that makes them wait and report (`gh pr checks` alone answers at once, `gh run watch` without
#: --exit-status exits 0 whatever the run did, and `claude-ops checks` without --wait reads once)
GATES = ((("gh", "pr", "checks"), "--watch"), (("gh", "run", "watch"), "--exit-status"),
         (("claude-ops", "checks"), "--wait"))
#: keywords that open a condition, whose status the shell tests instead of reporting it
CONDITIONS = {"if", "elif", "while", "until"}
#: keywords that end a condition
BODIES = {"then", "do"}
#: words that are shell syntax, not a command that runs
SYNTAX = CONDITIONS | BODIES | {"!", "done", "fi", "else", "esac", "{", "}"}
#: a word that is one variable: what `exit "$rc"` or `exit ${rc}` hands over once quotes are removed
ONE_VARIABLE = re.compile(r"^\$(?:\?|[A-Za-z_][A-Za-z0-9_]*|\{[?A-Za-z_][^}]*\})$")
#: the name of the variable such a word reads (`?` for `$?`)
VARIABLE_NAME = re.compile(r"^\$\{?(\?|[A-Za-z_][A-Za-z0-9_]*)")
#: an assignment of the status to a variable, `rc=$?` (quotes are gone once the line is split)
SAVES_STATUS = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\$(?:\?|\{\?\})$")
#: words that may stand before such an assignment
DECLARE = {"local", "export", "declare", "typeset", "readonly"}
#: an assignment that computes a status from saved ones, read in the command's own text because the
#: split words no longer tell `$((r1 + r2))` from `$(r1 + r2)`: an arithmetic `rc=$((r1 + r2))`, or a copy
#: `rc=$r1` / `rc="${r1}"`
DERIVES_ARITHMETIC = re.compile(r"(?<![\w$])([A-Za-z_][A-Za-z0-9_]*)=\$\(\((.*?)\)\)")
DERIVES_COPY = re.compile(r"(?<![\w$])([A-Za-z_][A-Za-z0-9_]*)=\"?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?\"?(?=[\s;&|)]|$)")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: ⛔ the only arithmetic that carries a failure: names joined by + or |, each with or without a $. A sum or a
#: bitwise or of statuses (each 0 to 255) is 0 only when every one is 0, while a product, a difference, a
#: comparison or && can be 0 when a watch failed (`$((r1 * r2))` is 0 when the other watch passed)
SUM_OF_NAMES = re.compile(r"^\s*\$?[A-Za-z_][A-Za-z0-9_]*(?:\s*[+|]\s*\$?[A-Za-z_][A-Za-z0-9_]*)*\s*$")
#: a test that passes only when a variable holds 0: `[ $rc -eq 0 ]`, `[[ "$rc" == 0 ]]`, `test $rc = 0`
ZERO_OPS = {"-eq", "=", "=="}


def leading(words: list[str]) -> tuple[list[str], list[str]]:
    """(the keywords in front of a command, the rest)."""
    i = 0
    while i < len(words) and words[i] in SYNTAX:
        i += 1
    return words[:i], words[i:]


def gate_name(words: list[str]) -> str:
    """The gate a command runs (`gh pr checks`), or "" when it runs none. The program is read by its
    name, so `/usr/local/bin/gh pr checks 7 --watch` is the same gate."""
    w = commandline.unwrap(words)
    w = [os.path.basename(w[0]), *w[1:]] if w else w
    for start, flag in GATES:
        if tuple(w[:len(start)]) == start and any(x == flag or x.startswith(flag + "=") for x in w):
            return " ".join(start)
    return ""


def shell_options(words: list[str]) -> tuple[bool, bool]:
    """(whether this command sets errexit, whether it sets pipefail): `set -e`, `set -euo pipefail`."""
    if words[:1] != ["set"]:
        return False, False
    short = any(w.startswith("-") and not w.startswith("--") and "e" in w[1:] for w in words[1:])
    return short or "errexit" in words, "pipefail" in words


def exits_with(words: list[str]) -> str | None:
    """The argument of an `exit` or `return` command ("" when it has none), or None for any other."""
    _, w = leading(words)
    if w[:1] not in (["exit"], ["return"]):
        return None
    return w[1] if len(w) > 1 else ""


def saved_status(words: list[str]) -> str | None:
    """The variable a command saves `$?` into (`rc=$?`, `local rc=$?`), or None."""
    _, w = leading(words)
    while w and (w[0] in DECLARE or (w[0].startswith("-") and len(w) > 1)):
        w = w[1:]
    m = SAVES_STATUS.match(w[0]) if len(w) == 1 else None
    return m.group(1) if m else None


def derived_statuses(command: str) -> list[tuple[str, set[str]]]:
    """(variable, the names its value reads) for each assignment in the command that computes a value
    from other variables, `rc=$((r1 + r2))` or `rc=$r1`."""
    out = [(m.group(1), set(NAME.findall(m.group(2)))) for m in DERIVES_ARITHMETIC.finditer(command)
           if SUM_OF_NAMES.match(m.group(2))]
    return out + [(m.group(1), {m.group(2)}) for m in DERIVES_COPY.finditer(command)]


def carried_by(saved: str | None, derived: list[tuple[str, set[str]]]) -> set[str]:
    """The variables that hold the gate's status: the one saved straight after it, and any computed from
    one that does (`rc=$((r1 + r2))` holds both r1 and r2)."""
    carried = {saved} if saved else set()
    grew = bool(carried)
    while grew:
        grew = False
        for name, reads in derived:
            if name not in carried and reads & carried:
                carried.add(name)
                grew = True
    return carried


def zero_test(words: list[str]) -> str | None:
    """The variable a test checks for 0 (`[ $rc -eq 0 ]`, `[[ 0 == "$rc" ]]`, `test $rc = 0`), or None
    for any other command."""
    _, w = leading(words)
    if w[:1] == ["["] and w[-1:] == ["]"] or w[:1] == ["[["] and w[-1:] == ["]]"]:
        w = w[1:-1]
    elif w[:1] == ["test"]:
        w = w[1:]
    else:
        return None
    if len(w) != 3 or w[1] not in ZERO_OPS:
        return None
    for a, b in ((w[0], w[2]), (w[2], w[0])):
        var = VARIABLE_NAME.match(a) if ONE_VARIABLE.match(a) else None
        if var and b == "0":
            return var.group(1)
    return None


def ends_testing(rest: list[dict], carried: set[str]) -> bool:
    """Whether the command ends with tests that each pass only on 0, joined by `&&`, one of them of a
    variable that holds the gate's status: `[ $r1 -eq 0 ] && [ $r2 -eq 0 ]` fails when either gate did."""
    i = len(rest) - 1
    while i > 0 and rest[i - 1]["after"] == "&&":
        i -= 1
    if i > 0 and rest[i - 1]["after"] not in (";", "\n"):
        return False
    tested = [zero_test(st["words"]) for st in rest[i:]]
    return None not in tested and bool(set(tested) & carried)


def shown(words: list[str], limit: int = 40) -> str:
    text = " ".join(leading(words)[1])
    return text if len(text) <= limit else text[:limit - 3] + "..."


def after_list(steps: list[dict], j: int) -> list[dict]:
    """The commands that run after the and-or list ending at step j, leaving out shell syntax alone and
    the other branches of an if the list sits in (an else runs instead of it, not after it)."""
    out, skip = [], 0
    for st in steps[j + 1:]:
        keys, words = leading(st["words"])
        if skip:
            skip += keys.count("if")
            skip -= keys.count("fi")
            continue
        if "else" in keys or "elif" in keys:
            skip = 1
            continue
        if words:
            out.append(st)
    return out


def hides(steps: list[dict], g: int, errexit: bool, pipefail: bool, in_loop: bool = False,
          derived: list[tuple[str, set[str]]] | None = None) -> str | None:
    """How the command hides the status of the gate at step g, or None when its exit still reports it.
    `in_loop`: the gate is in the body of a for, while or until loop, whose status is its last round's.
    `derived`: the command's assignments that compute a value from other variables (derived_statuses)."""
    name = gate_name(steps[g]["words"])
    j = g
    while steps[j]["after"] == "|":
        if not pipefail:
            return (f"pipes {name} into `{shown(steps[j + 1]['words'])}`, and a pipe's status is its last "
                    "command's")
        j += 1
    while steps[j]["after"] in ("&&", "||"):
        op, j = steps[j]["after"], j + 1
        if op == "||":
            arg = exits_with(steps[j]["words"])
            if arg is not None and arg not in ("", "0"):
                return None                            # `|| exit 1` ends the command as a failure
            return f"runs `|| {shown(steps[j]['words'])}` when {name} fails, which then gives the status"
        while steps[j]["after"] == "|":                 # `gate && a | b` runs only after a pass
            j += 1
    stops = errexit and steps[g]["after"] not in ("&&", "||")   # set -e ends the command when the gate fails
    if in_loop and not stops:
        return f"runs {name} in a loop, which gives only its last round's status"
    rest = after_list(steps, j)
    if not rest or stops:
        return None                                    # the gate's list is the last thing the command runs
    saved = saved_status(rest[0]["words"])             # `rc=$?` straight after the gate
    carried = carried_by(saved, derived or [])
    for k, st in enumerate(rest):
        arg = exits_with(st["words"])
        if arg is None:
            continue
        var = VARIABLE_NAME.match(arg) if ONE_VARIABLE.match(arg) else None
        if var and (var.group(1) == "?" and k == 0 or var.group(1) in carried):
            return None                                # `exit $?` straight after the gate, or exit "$rc" of rc=$?
        break
    else:
        if carried and ends_testing(rest, carried):
            return None                                # `[ $r1 -eq 0 ] && [ $r2 -eq 0 ]` as the last list
    return f"then runs `{shown(rest[-1]['words'])}`, whose status the command ends with"


def hidden_gate(command: str) -> str | None:
    """Why a command run in the background would report a gate's failure as its last command's status,
    or None. A gate in a condition (if, elif, while, until) or after `!` is tested by the command itself,
    and passes."""
    steps = commandline.parse(command)
    derived = derived_statuses(command)
    condition = errexit = pipefail = False
    loops = 0                                          # loop bodies the step is in (do ... done)
    for g, st in enumerate(steps):
        keys, words = leading(st["words"])
        if any(k in CONDITIONS for k in keys):
            condition = True
        if any(k in BODIES for k in keys):
            condition = False
        loops = max(0, loops + keys.count("do") - keys.count("done"))
        e, p = shell_options(words)
        errexit, pipefail = errexit or e, pipefail or p
        if condition or "!" in keys or not gate_name(words):
            continue
        how = hides(steps, g, errexit, pipefail, in_loop=loops > 0, derived=derived)
        if how:
            return how
    return None


#: how a status is USED rather than thrown away. 39 of the 2,098 piped reads in a measured corpus of 20,885
#: transcripts discard it (`$? > /dev/null`, a bare `$?` word), and the other 2,059 use it: 1,825 print it,
#: which is the form that turns a wrong number into a sentence a later reader believes.
_STATUS_USED = re.compile(
    r"""(?x)
    (?: \b(?:echo|print|printf|logger|say)\b [^\n;|&]* \$\? )   # printed
  | (?: \b[A-Za-z_][A-Za-z_0-9]* = "? \$\? )                    # assigned, rc=$? or rc="$?"
  | (?: \[\[? [^\n]* \$\? )                                     # tested, [ $? -ne 0 ]
  | (?: \b(?:if|while|until|test|exit|return)\b [^\n]* \$\? )   # tested or passed on
    """)
#: a pipe that is not `||`, and not inside quotes: the shape that makes `$?` the LAST program's status
_PIPE = re.compile(r"(?<!\|)\|(?!\|)")


def _masked(text: str) -> str:
    """`text` with quoted content neutralised IN PLACE, same length, so statement structure survives.

    ⛔ THE TWO QUOTES ARE NOT THE SAME, AND TREATING THEM ALIKE WAS A REAL BUG CAUGHT BY ITS OWN TESTS.
    A first version split the command at every quote and read the pieces, which lost three of the commonest
    true shapes: `cmd | grep -c "pass"` then `rc=$?` put the pipe and the read in different pieces, and
    `echo "rc $?"` hid the read altogether. The canonical form of this whole fault is double-quoted.
    - Single quotes stop expansion AND syntax, so their content is blanked.
    - Double quotes stop SYNTAX ONLY: `$?` inside them is expanded by the shell, so it is kept and only
      `|`, `;` and `&` are blanked, which is exactly the distinction the shell itself makes.
    """
    out, i, quote, n = [], 0, "", len(text)
    while i < n:
        c = text[i]
        if quote == "'":
            out.append(" " if c != "'" else "'")
            if c == "'":
                quote = ""
        elif quote == '"':
            if c == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            out.append(" " if c in "|;&" else c)      # $? survives: the shell expands it here
            if c == '"':
                quote = ""
        else:
            if c == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            out.append(c)
            if c in "'\"":
                quote = c
        i += 1
    return "".join(out)


#: `<(` and `>(` open a command whose output or input stands as a file. Its pipes end inside it
_AS_A_FILE = re.compile(r"[<>]\(")


def _apart(masked: str) -> tuple[str, list[str]]:
    """(`masked` with the inside of each `<(...)` and `>(...)` blanked, those insides). The status after
    `diff <(sort a | uniq) <(sort b | uniq)` is diff's, since each of the two pipelines ends in a process of its
    own. `$(...)` stays, because `x=$(a | b)` has the status of the last program in it."""
    out, insides, i = list(masked), [], 0
    while m := _AS_A_FILE.search(masked, i):
        depth, j = 1, m.end()
        while j < len(masked) and depth:
            depth += (masked[j] == "(") - (masked[j] == ")")
            j += 1
        if depth:                                  # never closed: read it as it stands
            break
        insides.append(masked[m.end():j - 1])
        out[m.end():j - 1] = " " * (j - 1 - m.end())
        i = j
    return "".join(out), insides


#: programs that take a here-document as a text or as code of their own, never as shell commands
_TAKES_TEXT = {"cat", "tee", "git", "gh", "psql", "sqlite3", "mysql", "node", "ruby", "perl", "curl", "patch", "pbcopy", "bc", "grep",
               "egrep", "fgrep", "rg", "sed", "awk", "jq", "head", "tail", "wc", "sort", "uniq", "cut", "tr", "diff", "read"}


def _runs_as_shell(steps: list[dict], i: int, body: str) -> bool:
    """Whether the shell runs `body`, which step `i` is given: in that step, behind a pipe, or from a file it is written
    to. What the line does not show counts as run: a program not known here, and a file whose name does not say what it
    is for."""
    words = commandline.unwrap(steps[i]["words"])
    names = [os.path.basename(w) for w in words]
    if any(n in commandline.SHELLS for n in names) or names[:1] and names[0] in ("source", "."):
        return True                                  # a shell, ssh, or a program told to start one
    if names and not (names[0] in _TAKES_TEXT or commandline.PYTHON.match(names[0])):
        return True
    files = set(steps[i]["writes"] + steps[i]["appends"]) | ({w for w in words[1:] if w[:1] != "-"} if names[:1] == ["tee"] else set())
    for f in files - commandline.NOT_FILES:                     # what it is given goes on into a file, or behind a pipe
        name = os.path.basename(f)
        if is_shell(f, body) or "." not in name.lstrip(".") or "$" in name or any(
                name == os.path.basename(w) and (at == 0 or os.path.basename(later[0]) in commandline.SHELLS | {"source", "."})
                for step in steps[i + 1:] if (later := commandline.unwrap(step["words"])) for at, w in enumerate(later)):
            return True
    return i + 1 < len(steps) and steps[i + 1]["piped"] and _runs_as_shell(steps, i + 1, body)


def _given_by(body: str) -> list[str]:
    """The texts of the `$(...)` and backquotes in a here-document whose delimiter is not quoted. The shell runs them
    while it makes the text, and a quote is a letter like any other there."""
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        if body.startswith("$(", i) and not body.startswith("$((", i):
            end = commandline.end_of_substitution(body, i + 2)
            out.append(body[i + 2:end])
            i = len(body) if end is None else end + 1
            continue
        if body[i] == "`":
            end = body.find("`", i + 1)
            end = len(body) if end < 0 else end
            out.append(body[i + 1:end])
            i = end
        i += 1
    return out


def _bodies_that_run(command: str) -> list[str]:
    """What the shell runs of the here-documents of `command`: the whole body when it runs as commands, and what stands
    in `$(...)` in a body that is only a text, unless its delimiter is quoted."""
    if "<<" not in command:
        return []
    steps = commandline.parse(command)
    out = [cmd["heredoc"] for i, cmd in enumerate(steps) if cmd["heredoc"] and _runs_as_shell(steps, i, cmd["heredoc"])]
    for m in commandline.HEREDOC_PARTS.finditer(command):
        if not m.group(2) and "\\" not in command[m.end(1):m.start(3)] and m.group(5) not in out:
            out += _given_by(m.group(5) or "")
    return out


def piped_status(command: str) -> str | None:
    """The SHAPE of a status read after a pipe in `command`, or None. ⛔ NEVER any text from `command`.

    ⛔⛔ THE RETURN VALUE IS A SHAPE AND NEVER A LINE, AND THAT IS A SAFETY PROPERTY RATHER THAN A STYLE.
    This is the only check here that reads a plain typed command, which makes it the single place most likely
    to meet a secret: a password piped into `sudo -S`, a token in a URL, a key in an environment assignment.
    A refusal is printed where a command is not, so echoing the line would publish exactly what the command
    was careful to keep out of its own output. The other checks in this module quote the offending line
    because they read FILES a person chose to write; this one must not, and the difference is the input.

    The fault: `$?` is the exit status of the LAST program of a pipeline, so after `cmd | grep x` it is
    grep's, never cmd's. A grep that matches nothing exits 1 while cmd succeeded, and a grep that matches
    exits 0 while cmd failed, which is the direction that reports success for a check that did not pass.

    Only a status that is USED is refused. One thrown away decides nothing, and refusing it would be noise:
    in a corpus of 20,885 transcripts the ratio is 2,059 used against 39 discarded, 53 to 1.
    """
    for body in _bodies_that_run(command):
        if shape := piped_status(body):
            return shape
    masked = _masked(commandline.without_heredoc_bodies(command))
    # ⛔ COMMENTS ARE NOT COMMANDS. A `#` outside quotes runs to the end of its line, so `# rc=$?` reads a
    # status nowhere. Masking quotes first is what makes this safe to do by position.
    masked = re.sub(r"#[^\n]*", "", masked)
    whole = masked
    masked, insides = _apart(masked)
    for inside in insides:
        if shape := piped_status(inside):
            return shape
    # ⛔ A SEMICOLON IS A STATEMENT BREAK AND NOT A PIPELINE BREAK, which is the distinction that matters.
    # In `make test | tail -5; echo "rc $?"` the `$?` after the `;` is still the PIPELINE's status, so it is
    # tail's and not make's: the fault, on one line, with no newline anywhere. So the statements are ordered
    # and each one that holds a pipeline is read against its own tail AND against the one after it.
    # `$?` in the first command of a `<(...)` is still the status of the statement before, so that part is shown there.
    spans, at = [], 0
    for m in [*re.finditer(r";|\n|&&|\|\|", masked), None]:
        spans.append((at, m.start() if m else len(masked)))
        at = m.end() if m else at
    stmts = [masked[a:b] for a, b in spans]
    firsts = [" ".join([masked[a:b], *(re.split(r"[;\n|&]", whole[o.end():])[0] for o in _AS_A_FILE.finditer(masked, a, b))])
              for a, b in spans]
    for i, stmt in enumerate(stmts):
        if not (m := _PIPE.search(stmt)):
            continue
        if _STATUS_USED.search(stmt[m.end():]):
            return "a pipeline, and then $? used in the same statement"
        if i + 1 < len(stmts) and _STATUS_USED.search(firsts[i + 1]):
            return "a pipeline, and then $? used in the statement after it"
    return None


#: ⛔ THE REFUSAL NAMES THE SHAPE AND THE FIX, AND QUOTES NOTHING. The advice is deliberately not
#: ${PIPESTATUS[0]}, which is right in a bash script and reads EMPTY WITH NO ERROR in zsh, where the form is
#: $pipestatus[1]. A reader cannot always tell which shell they are in, and a silently empty status is the
#: same class of fault as the one being refused. Capturing before any pipe exists is correct in both and
#: needs no knowledge of either.
#: ⛔ AND IT IS A FUNCTION RATHER THAN A FORMAT TEMPLATE ON PURPOSE: this text contains ${PIPESTATUS[0]},
#: and str.format reads those braces as a replacement field, so a template here raises KeyError('PIPESTATUS')
#: at the moment of a refusal. A hook that raises refuses nothing, so the trap would have switched the whole
#: check off silently, which is the same shape as the fault it exists to catch.
def piped_status_why(shape: str) -> str:
    return (
    "this command has " + shape + ". $? is the exit status of the LAST program of a pipeline, so after "
    "`cmd | grep x` it is grep's status and not cmd's: a grep that matches nothing exits 1 when cmd "
    "succeeded, and one that matches exits 0 when cmd failed, which reports success for a check that did "
    "not pass. Capture the status before any pipe exists: run the command, then `rc=$?` on the next line, "
    "and only then pipe or filter, using $rc. That form is correct in bash and in zsh alike, where "
    "${PIPESTATUS[0]} reads empty with no error. (This refusal names only the shape it found, never any "
    "text from the command.)"
    )


def substituted_status(command: str) -> bool:
    """Whether a typed command reads `$?` after a command substitution in the same simple command,
    directly or inside a here-document that runs as shell commands."""
    if not any(r in command for r in READS):
        return False
    return bool(stale_lines(command) or any(stale_lines(body) for body in _bodies_that_run(command)))


def substituted_status_why() -> str:
    """Refusal for a foreground Bash command line that reads `$?` after a command substitution.
    Like `piped_status_why`, it names only the shape and never quotes any text from the command."""
    return (
        "this command reads $? after a command substitution in the same command. "
        "The substitution runs first, so $? is its status (0 for $(date)), not the status of the command "
        "before it. Save the status on its own statement first, cmd; rc=$? and then use $rc. "
        "If you meant the status of the substitution itself, save it the same way, out=$(cmd); rc=$? "
        "(This refusal names only the shape it found, never any text from the command.)"
    )


def background_refusal(payload: dict) -> str | None:
    """Why a Bash call run in the background is refused for a gate whose exit it hides, or None."""
    if payload.get("tool_name") != "Bash":
        return None
    ti = payload.get("tool_input") or {}
    if ti.get("run_in_background") not in (True, "true", "True", 1):
        return None
    command = str(ti.get("command", ""))
    how = hidden_gate(command)
    if not how:
        return None
    name = next((gate_name(s["words"]) for s in commandline.parse(command) if gate_name(s["words"])), "the gate")
    if how.startswith("pipes"):
        fix = "put set -o pipefail; before it, or run the watch as the only command"
    elif " in a loop" in how:
        fix = f"end the loop at the first failure, {name} ... || exit 1, or put set -e; before the loop"
    else:
        fix = (f"run the watch as the only command, or save its status straight after it and end with it, "
               f"{name} ...; rc=$?; echo \"rc=$rc\" >> log; exit $rc")
    return (f"this background command {how}. A background command reports the exit status of its last "
            f"command, so a failed {name} would be reported as a success. To keep its status, {fix}")


def check(payload: dict) -> str | None:
    """Why this tool call is refused, or None."""
    hits = findings(payload)
    if not hits:
        # ⛔ PLAIN TYPED FOREGROUND COMMANDS. Unlike the file checks above, these read whatever anybody
        # types, so they may meet secrets on the command line; both refusals name only the shape and never
        # quote any text from the command.
        ti = payload.get("tool_input") or {}
        if (payload.get("tool_name") or "") == "Bash" and not ti.get("run_in_background"):
            command = str(ti.get("command") or "")
            if (shape := piped_status(command)):
                return piped_status_why(shape)
            if substituted_status(command):
                return substituted_status_why()
        return background_refusal(payload)
    path, n, line = hits[0]
    shown = line.strip()
    shown = shown if len(shown) <= 100 else shown[:97] + "..."
    more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
    return (f"line {n} of {path} reads $? after a command substitution in the same command{more}: {shown}. "
            "The substitution runs first, so $? is its status (0 for $(date)), not the status of the command "
            "before it. Save the status on its own statement first, cmd; rc=$? and then use $rc (after a "
            "pipe, rc=${PIPESTATUS[0]}). If you meant the status of the substitution itself, save it the "
            "same way, out=$(cmd); rc=$?")


@ending.ends
def main(argv: list[str] | None = None) -> int:
    payload = json.load(sys.stdin)
    why = check(payload)
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
