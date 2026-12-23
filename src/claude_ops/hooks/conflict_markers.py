"""Keep merge conflict markers out of commits (a PreToolUse hook).

A rebase, merge or cherry-pick that stops on a conflict writes marker lines into the file: a line
starting `<<<<<<< `, one of exactly seven `=` signs, one starting `>>>>>>> `, and with the diff3
style one starting `||||||| `. git refuses to continue while the file is unmerged, but a `git add` of
the file as it is marks it merged, and the next `git rebase --continue` or `git commit` records the
markers as content. That happens to a session that settles some conflicted files and stages all of
them, or that stages what a settling tool refused, and a file without its own check reaches the
branch with the markers in it.

This hook reads the tool call Claude Code is about to make and refuses it (exit 2, with the reason
sent back to the model) when a Bash command would record such a line:

- `git add`: the lines that add would stage, read from the working tree (the changes to the tracked
  files it names, and the untracked files it names);
- `git commit`: what the commit would record, read as the no-session-links hook reads it (the staged
  changes, the tracked changes too for `-a`, and what a `git add` on the same line would stage);
- `git rebase --continue`, `git merge --continue`, `git cherry-pick --continue`, `git revert
  --continue` and `git am --continue`: what is staged, since that is what the continue commits.

A line that settles the file first is not refused for the markers it takes out. The hook runs before
the command, so it reads the file as it was, and a step earlier on the same line may have rewritten it
since: `git checkout --ours FILE`, a `sed -i`, a `perl -i` or a program's inline code that names the
file and the markers, a `cp`, `mv` or redirection over it, or `claude-ops union FILE`. An edit that says
nothing about the markers leaves them where they are, so it does not count, and neither does a rewrite that
comes after the add. What an earlier `git add` on the line stages again is read from the working tree and not
from the index.

How far such a rewrite is believed depends on what is known before it runs:

- content that can be read now, or that git or `union` puts over the whole file, is known. A file rewritten
  with it is left out of a later `git add` and of a later commit. When the content holds a marker, it settles
  nothing.
- the result of an edit in place, of inline code or of another program's output is known only once it has
  run. Such a file is left out of a later `git add`, and refused when the same line also commits it or
  continues the rebase. The commit goes in the next command, which reads what was really staged.

A line may check the file itself, and that check is believed when its failure stops the commit:

    ! grep -qE '^(<<<<<<<|=======|>>>>>>>)' FILE && git add FILE && git commit -m "..."

It names the file that is added, finds each kind of marker line, and everything from it to the last add, commit
or continue of the line is joined by `&&`. With one `;` or one newline in between, or with a check that prints a
count, the shell goes on to the commit whatever was found, so such a check is not believed. `git diff --check`
joined the same way is believed for a file when git, asked now, names every marker line the file holds. It says
nothing about an untracked file, or about a marker that is staged already.

It follows `git -C <dir>`, the options before the subcommand and a `cd` earlier in the same command,
and when a line cannot be read as words but says `git commit`, it reads what is staged and what `-a`
would take in the current folder anyway. A refusal names the file and line. A marker inside a line
(`a <<<<<<< b`) is text, not a marker, and a line of eight or more `=` signs is a rule, not a marker.
On anything unexpected (a folder git cannot read, a slow git) the call goes through: a broken hook
must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`).

    claude-ops hook conflict-markers      # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.conflict_markers
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import ending
from .commandline import (
    NOT_FILES, READ_LIMIT, SCRIPT_FLAGS, SCRIPT_PROGRAM, Git, Row, add_plan, code_write_targets,
    commit_plan, diff_rows, expand,
    hidden_commit_dirs, in_place, module_run, parse, parse_git, recorded, script_literals, steps, untracked_rows,
)

#: a conflict marker line, as git writes it: the three of every conflict, and diff3's base marker
MARKER = re.compile(r"^(<<<<<<< |>>>>>>> |\|\|\|\|\|\|\| |=======$)")
#: the subcommands whose `--continue` commits what is staged
CONTINUES = {"rebase", "merge", "cherry-pick", "revert", "am"}

#: an edit that is about the markers: a run of one of their signs, or a count of seven of one
ABOUT_MARKERS = re.compile(r"<{4}|>{4}|={7}|\|{4}|(?:\\\|){4}|[<>=|\])]\\?\{7|['\"][<>=|]['\"]\s*\*\s*7")
#: a call in inline code that changes a file
WRITES_FILE = re.compile(r"write_text|write_bytes|\.write\(|writelines|os\.replace|writeFile|\bprint\s*\{")


def marker_rows(rows: list[Row]) -> list[Row]:
    """The rows whose text is a conflict marker line."""
    return [r for r in rows if MARKER.match(r[2])]


def staged_by_add(inv: dict) -> list[Row]:
    """The lines a `git add` would stage, read from the working tree: the changes to the tracked
    files it names, and the untracked files it names."""
    plan = add_plan(inv)
    if plan is None:
        return []
    g = Git(inv["dir"], inv["globals"])
    specs = [":/"] if plan["sweeping"] else plan["paths"]
    if not specs:
        return []
    return diff_rows(g, g.base(), "--", *specs) + untracked_rows(g, specs, plan["force"])


#: how far a rewrite is believed (see the top of this file)
KNOWN, UNSEEN, LEFT = "known", "unseen", "left"


def _holds_marker(text: str) -> bool:
    return any(MARKER.match(row) for row in text.splitlines())


def _content(name: str, here: str, names: dict, settled: dict[str, str]) -> str:
    """What is known of the text a file holds at this step: what an earlier step on the line made of it, else
    what it holds now. A file that cannot be read gives LEFT, since a copy of it fails and changes nothing."""
    path = os.path.realpath(os.path.join(here, expand(name, names)))
    if path in settled:
        return settled[path]
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return LEFT if _holds_marker(f.read(READ_LIMIT)) else KNOWN
    except OSError:
        return LEFT


def _output(cmd: dict, prog: str, here: str, settled: dict[str, str]) -> str:
    """What is known of the text this command prints, for a file its output is redirected into."""
    args, names, body = cmd["words"][1:], cmd["names"], cmd["heredoc"] or ""
    files = [a for a in args if a != "-" and not a.startswith("-")] + cmd["reads"]
    if prog in ("echo", "printf"):
        text = "\n".join(args)
        return LEFT if _holds_marker(text) else UNSEEN if "$" in text or "`" in text else KNOWN
    if _holds_marker(body):
        return LEFT
    if prog == "git":
        inv = parse_git(args, here, names)     # what a commit or one side of the conflict holds, as checkout puts it
        return KNOWN if inv and (inv["sub"] == "show" and any(":" in a for a in inv["args"])
                                 or inv["sub"] == "cat-file") else UNSEEN
    if prog == "cat":
        found = {_content(f, here, names, settled) for f in files}
        if cmd["piped"] or "$" in body or "`" in body:
            found.add(UNSEEN)
        return LEFT if LEFT in found else UNSEEN if UNSEEN in found else KNOWN
    # a program that prints a file with markers prints them too, unless what it is told names them
    holding = [f for f in files if os.path.isfile(os.path.join(here, expand(f, names)))
               and _content(f, here, names, settled) == LEFT]
    return LEFT if holding and not ABOUT_MARKERS.search(" ".join([*args, body])) else UNSEEN


def rewritten_by(cmd: dict, here: str, settled: dict[str, str] | None = None) -> dict[str, str]:
    """The files this simple command rewrites, as absolute paths, each with how far the result is believed:
    KNOWN to hold no marker, UNSEEN until it has run, or LEFT with the markers. `settled` is what the steps
    before it on the line made of the files."""
    words, names, settled = cmd["words"], cmd["names"], settled or {}
    prog, args = os.path.basename(words[0]), words[1:]
    plain = [a for a in args if not a.startswith("-")]
    ran = module_run(words)
    if ran and ran[0].split(".")[0] == "claude_ops":
        prog, plain = "claude-ops", [a for a in ran[1] if not a.startswith("-")]
    found: list[str] = []
    how, at = KNOWN, here
    edit = in_place(words)
    if prog == "git":
        inv = parse_git(args, here, names)
        if inv and inv["sub"] in ("checkout", "restore"):
            at, given = inv["dir"], inv["args"]
            if "--" in given:
                found = given[given.index("--") + 1:]
            elif inv["sub"] == "restore" or "--ours" in given or "--theirs" in given:
                found = [a for a in given if not a.startswith("-")]
            if inv["sub"] == "restore" and "--staged" in given and "--worktree" not in given or "--merge" in given or "-m" in given:
                found = []                     # the index alone, or the conflict written out again
    elif prog == "claude-ops" and plain[:1] == ["union"]:
        found = plain[1:]
    elif prog in ("cp", "mv") and len(plain) == 2:
        found, how = plain[1:], _content(plain[0], here, names, settled)
    elif edit is not None:
        found, how = edit[1] if ABOUT_MARKERS.search(" ".join(args)) else [], UNSEEN
    elif SCRIPT_PROGRAM.match(prog):
        code = "\n".join([cmd["heredoc"] or "", *(b for a, b in zip(args, args[1:]) if a in SCRIPT_FLAGS)])
        how = UNSEEN
        if ABOUT_MARKERS.search(code) and (WRITES_FILE.search(code) or re.search(r"\bopen\([^\n]*['\"][wa+]", code)):
            # what its write calls name, or, when they name nothing literally (a loop, an argument), every
            # file the code or its arguments name
            found = code_write_targets(prog, code) or [
                x for x in [*script_literals(code), *plain] if x and "\n" not in x and len(x) < 1000]
    out = {os.path.realpath(os.path.join(at, expand(f, names))): how for f in found}
    into = [t for t in cmd["writes"] if t not in NOT_FILES and t not in cmd["appends"]]
    if into:
        printed = _output(cmd, prog, here, settled)
        out.update({os.path.realpath(os.path.join(here, expand(t, names))): printed for t in into})
    return out


#: a line of each kind a conflict always leaves, which a check has to find
EACH_KIND = ("<<<<<<< a", "=======", ">>>>>>> a")

# The only patterns a check is believed for. Every grep reads these few signs as Python does: the start of the line, a
# group, a bar, a class, one number as a count, the three signs of a marker and a space. Anything else (a backslash, a
# question mark, a count with a comma, a named class, an empty branch) is another pattern to some grep, or an error,
# which `!` turns into going on.
_SIGNS = r"(?:[<=> ]|\[[<=> ]+\])"
_COUNTED = _SIGNS + r"(?:\{[1-9][0-9]?\})?"
_GROUP = rf"\(\^?(?:{_COUNTED})+(?:\|\^?(?:{_COUNTED})+)*\)"
_BRANCH = rf"\^?(?:{_COUNTED}|{_GROUP})+"
SAME_IN_EVERY_GREP = {True: re.compile(rf"{_BRANCH}(?:\|{_BRANCH})*"), False: re.compile(rf"\^?{_SIGNS}+")}


def _finds(words: list[str], held: list[str]) -> list[str]:
    """The files a `grep` looks for the markers in, when it answers by its exit alone whether they hold one: its
    pattern finds each kind of marker line and those in `held`. None of them for any other grep."""
    extended, patterns, plain, i = words[0].endswith("egrep"), [], [], 1
    while i < len(words):
        w = words[i]
        if w == "--":
            plain += words[i + 1:]
            break
        if w in ("-e", "-E", "-q", "-s", "-n") or re.fullmatch(r"-[Eqsn]+e?", w):
            extended = extended or "E" in w
            if w.endswith("e"):
                patterns, i = patterns + words[i + 1:i + 2], i + 1
        elif w.startswith("-"):
            return []                          # another option may turn the answer around, or look elsewhere
        else:
            plain.append(w)
        i += 1
    if not patterns:
        patterns, plain = plain[:1], plain[1:]
    if not patterns or not all(map(SAME_IN_EVERY_GREP[extended].fullmatch, patterns)):
        return []
    found = [re.compile(p) for p in patterns]
    return plain if all(any(p.search(line) for p in found) for line in (*EACH_KIND, *held)) else []


def _marker_lines(path: str) -> dict[int, str]:
    """The marker lines a file holds now, by number."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return {n: row for n, row in enumerate(f.read(READ_LIMIT).split("\n"), 1) if MARKER.match(row)}
    except OSError:
        return {}


def checked_by(cmd: dict, here: str) -> set[str]:
    """The files that hold no marker once this command has let the line go on, as absolute paths."""
    words, names = cmd["words"], cmd["names"]
    prog = os.path.basename(words[0])
    if prog in ("grep", "egrep") and cmd["negated"]:
        out = set()
        paths = [os.path.realpath(os.path.join(here, expand(f, names))) for f in _finds(words, [])]
        if not all(map(os.path.isfile, paths)):
            return out                         # grep then ends with an error, which `!` turns into going on
        return {p for p in paths if _finds(words, list(_marker_lines(p).values()))}
    inv = parse_git(words[1:], here, names) if prog == "git" and not cmd["negated"] else None
    if not inv or inv["sub"] != "diff" or "--check" not in inv["args"]:
        return set()
    options = inv["args"][:inv["args"].index("--")] if "--" in inv["args"] else inv["args"]
    if any(a.startswith("-") and a not in ("--check", "--cached", "--staged") for a in options):
        return set()                           # it is run below, so only with options that read and print
    g = Git(inv["dir"], inv["globals"])
    said: dict[str, set[int]] = {}
    for row in (g.run("diff", "--no-ext-diff", "--no-textconv", *inv["args"], ok=(0, 2)) or b"").decode(errors="replace").splitlines():
        m = re.fullmatch(r"(.+):(\d+): leftover conflict marker", row)
        if m:
            said.setdefault(m.group(1), set()).add(int(m.group(2)))
    top = g.toplevel() or g.cwd
    return {os.path.realpath(p) for name, at in said.items() for p in [os.path.join(top, name)] if set(_marker_lines(p)) == at}


def _stops_the_line(lines: list[dict], at: int) -> bool:
    """Whether the failure of the command at `at` keeps every later add, commit and continue of the line from running."""
    last = max((i for i, c in enumerate(lines) for said in [" ".join(c["words"])]
                if "commit" in said or "--continue" in said or "git" in said and "add" in said), default=-1)
    return at < last and all(c["after"] == "&&" for c in lines[at:last]) and not any(c["frames"] for c in lines[at:last + 1])


def would_record(command: str, cwd: str) -> list[Row]:
    """The conflict marker lines the git commands on this line would record, each once, sorted by
    file and line. The steps are followed in order, so a file an earlier one settled is not read as it was."""
    held, unseen = _recorded_rows(command, cwd)
    return sorted(held | unseen)


def _recorded_rows(command: str, cwd: str) -> tuple[set[Row], set[Row]]:
    """(the marker lines this line would record, those it may record: they are in a file now that a step on the
    line rewrites with a result nobody can know before it has run, and that the same line commits)."""
    rows: set[Row] = set()
    unseen: set[Row] = set()
    settled: dict[str, str] = {}              # what the steps so far made of each file they rewrote
    pending: dict[str, list[Row]] = {}        # staged by an add so far after a rewrite nobody can see yet
    added: list[tuple[Git, list[str]]] = []   # what each add so far staged again, so the index is not what it was
    committed = False
    lines = parse(command)

    def is_(*how: str) -> set[str]:
        return {p for p, h in settled.items() if h in how}

    def paths(g: Git, found: list[Row]) -> list[tuple[str, Row]]:
        top = g.toplevel() if found else None
        return [(os.path.realpath(os.path.join(top or g.cwd, r[0])), r) for r in found]

    def left(g: Git, found: list[Row], without: set[str]) -> list[Row]:
        """The marker lines among `found`, outside the files `without` names."""
        found = marker_rows(found)
        return [r for p, r in paths(g, found) if p not in without] if without else found

    def in_index(g: Git, without: set[str]) -> list[Row]:
        """The staged marker lines, without the files `without` names or an add so far staged again."""
        found = left(g, diff_rows(g, "--cached"), without)
        if not found or not added:
            return found
        again = {os.path.realpath(os.path.join(a.toplevel() or a.cwd, n)) for a, specs in added
                 for n in a.names(a.base(), "--", *specs) + a.names("--cached", "--", *specs)}
        return left(g, found, again)

    for cmd, here in steps(command, cwd):
        inv = parse_git(cmd["words"][1:], here, cmd["names"]) if os.path.basename(cmd["words"][0]) == "git" else None
        g = Git(inv["dir"], inv["globals"]) if inv else None
        if inv and inv["sub"] == "add":
            for path, row in paths(g, marker_rows(staged_by_add(inv))):
                how = settled.get(path, LEFT)
                if how == LEFT:
                    rows.add(row)
                elif how == UNSEEN:
                    pending.setdefault(path, []).append(row)
                else:
                    pending.pop(path, None)
            plan = add_plan(inv)
            specs = [":/"] if plan and plan["sweeping"] else plan["paths"] if plan else []
            if specs:
                added.append((g, specs))
        elif inv and inv["sub"] in CONTINUES and "--continue" in inv["args"]:
            rows.update(in_index(g, set()))
            unseen.update(r for found in pending.values() for r in found)
        elif inv and inv["sub"] == "commit":
            committed = True
            plan = commit_plan(inv)
            if plan is None:
                continue
            if not plan["paths"] or plan["include"]:
                # with -a every tracked file is staged again too, so one settled above is not what the index holds
                rows.update(in_index(g, is_(KNOWN, UNSEEN) if plan["all"] else set()))
                unseen.update(r for p, found in pending.items() for r in found
                              if not (plan["all"] and settled.get(p) == KNOWN))
            if plan["all"] or plan["paths"]:
                specs = [] if plan["all"] else ["--", *plan["paths"]]
                found = diff_rows(g, g.base(), *specs)
                rows.update(left(g, found, is_(KNOWN, UNSEEN)))
                unseen.update(r for p, r in paths(g, marker_rows(found)) if settled.get(p) == UNSEEN)
        settled.update(rewritten_by(cmd, here, settled))
        if _stops_the_line(lines, cmd["at"]):
            settled.update(dict.fromkeys(checked_by(cmd, here), KNOWN))
    if not committed:
        # the words do not show the commit (a quote in a comment, a wrapper program, a shell given a
        # string), so what is staged and what -a would take in the folder it runs in are read anyway
        for here in hidden_commit_dirs(command, cwd):
            rows.update(marker_rows(recorded("git commit -a", here)[0]))
    return rows, unseen - rows


#: what to do about a refusal, by whether the marker is known to be there
SETTLE = ("A rebase, merge or cherry-pick that stopped on a conflict left the markers in the file. Settle the file "
          "(keep one side, or both), stage it, and run the command again.")
SPLIT = ("The file holds it now, and what the edit on this line makes of the file is known only once it has run. Edit "
         "and stage the file in this command, and commit or continue in the next one, which reads what was staged. Or "
         "let a check on the line stop the commit, joined by && all the way: "
         "! grep -qE '^(<<<<<<<|=======|>>>>>>>)' FILE && git add FILE && git commit -m \"...\"")


def review(payload: dict) -> tuple[str | None, str]:
    """(why this tool call is refused, or None, and what to do about it)."""
    if payload.get("tool_name") != "Bash":
        return None, ""
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    held, unseen = _recorded_rows(str(ti.get("command", "")), cwd)
    hits = sorted(held or unseen)
    if not hits:
        return None, ""
    path, line, text = hits[0]
    more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
    return (f"this {'would' if held else 'may'} record the conflict marker {text.split()[0]} in {path}:{line}{more}",
            SETTLE if held else SPLIT)


def check(payload: dict) -> str | None:
    """Why this tool call is refused, or None."""
    return review(payload)[0]


@ending.ends
def main(argv: list[str] | None = None) -> int:
    payload = json.load(sys.stdin)
    why, todo = review(payload)
    if why:
        print(f"Blocked: {why}. {todo}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
