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
file and the markers, a `cp`, `mv` or redirection over it, or `claude-ops union FILE`. Such a file is
left out of what a LATER `git add` or commit on the line is read for. An edit that says nothing about the markers
leaves them where they are, so it does not count, and neither does a rewrite that comes after the add.
What an earlier `git add` on the line stages again is read from the working tree and not from the index.
Whether the rewrite worked is only known once it has run, and what is staged then is read again by the
next command that commits it.

It follows `git -C <dir>`, the options before the subcommand and a `cd` earlier in the same command,
and when a line cannot be read as words but says `git commit`, it reads what is staged and what `-a`
would take in the current folder anyway. A refusal names the file and line. A marker inside a line
(`a <<<<<<< b`) is text, not a marker, and a line of eight or more `=` signs is a rule, not a marker.
On anything unexpected (a folder git cannot read, a slow git) the call goes through: a broken hook
must never stop work.

    claude-ops hook conflict-markers      # reads the tool call on stdin
    python3 -P -m claude_ops.hooks.conflict_markers
"""
from __future__ import annotations

import json
import os
import re
import sys

from .commandline import (
    NOT_FILES, SCRIPT_FLAGS, SCRIPT_PROGRAM, Git, Row, add_plan, code_write_targets,
    commit_plan, diff_rows, expand,
    hidden_commit_dirs, in_place, module_run, parse_git, recorded, script_literals, steps, untracked_rows,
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


def settled_by(cmd: dict, here: str) -> set[str]:
    """The files this simple command rewrites in a way that takes conflict markers out of them, as
    absolute paths: one it puts other content over, and one it edits with a text that names the markers."""
    words, names = cmd["words"], cmd["names"]
    prog, args = os.path.basename(words[0]), words[1:]
    plain = [a for a in args if not a.startswith("-")]
    ran = module_run(words)
    if ran and ran[0].split(".")[0] == "claude_ops":
        prog, plain = "claude-ops", [a for a in ran[1] if not a.startswith("-")]
    found = []
    edit = in_place(words)
    if prog == "git":
        inv = parse_git(args, here, names)
        if inv and inv["sub"] in ("checkout", "restore"):
            here, given = inv["dir"], inv["args"]
            if "--" in given:
                found = given[given.index("--") + 1:]
            elif inv["sub"] == "restore" or "--ours" in given or "--theirs" in given:
                found = [a for a in given if not a.startswith("-")]
            if inv["sub"] == "restore" and "--staged" in given and "--worktree" not in given or "--merge" in given or "-m" in given:
                found = []                     # the index alone, or the conflict written out again
    elif prog == "claude-ops" and plain[:1] == ["union"]:
        found = plain[1:]
    elif prog in ("cp", "mv") and len(plain) == 2:
        found = plain[1:]
    elif edit is not None:
        found = edit[1] if ABOUT_MARKERS.search(" ".join(args)) else []
    elif SCRIPT_PROGRAM.match(prog):
        code = "\n".join([cmd["heredoc"] or "", *(b for a, b in zip(args, args[1:]) if a in SCRIPT_FLAGS)])
        if ABOUT_MARKERS.search(code) and (WRITES_FILE.search(code) or re.search(r"\bopen\([^\n]*['\"][wa+]", code)):
            # what its write calls name, or, when they name nothing literally (a loop, an argument), every
            # file the code or its arguments name
            found = code_write_targets(prog, code) or [
                x for x in [*script_literals(code), *plain] if x and "\n" not in x and len(x) < 1000]
    texts = [cmd["heredoc"] or ""] + (args if prog in ("echo", "printf") else [])
    if not any(MARKER.match(row) for t in texts for row in t.splitlines()):
        found = [*found, *(t for t in cmd["writes"] if t not in NOT_FILES and t not in cmd["appends"])]
    return {os.path.realpath(os.path.join(here, expand(f, names))) for f in found}


def would_record(command: str, cwd: str) -> list[Row]:
    """The conflict marker lines the git commands on this line would record, each once, sorted by
    file and line. The steps are followed in order, so a file an earlier one settled is not read as it was."""
    rows: set[Row] = set()
    settled: set[str] = set()                 # rewritten by a step so far
    added: list[tuple[Git, list[str]]] = []   # what each add so far staged again, so the index is not what it was
    committed = False

    def left(g: Git, found: list[Row], without: set[str]) -> list[Row]:
        """The marker lines among `found`, outside the files `without` names."""
        found = marker_rows(found)
        top = g.toplevel() if found and without else None
        return [r for r in found if os.path.realpath(os.path.join(top, r[0])) not in without] if top else found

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
            rows.update(left(g, staged_by_add(inv), settled))
            plan = add_plan(inv)
            specs = [":/"] if plan and plan["sweeping"] else plan["paths"] if plan else []
            if specs:
                added.append((g, specs))
        elif inv and inv["sub"] in CONTINUES and "--continue" in inv["args"]:
            rows.update(in_index(g, set()))
        elif inv and inv["sub"] == "commit":
            committed = True
            plan = commit_plan(inv)
            if plan is None:
                continue
            if not plan["paths"] or plan["include"]:
                # with -a every tracked file is staged again too, so one settled above is not what the index holds
                rows.update(in_index(g, settled if plan["all"] else set()))
            if plan["all"] or plan["paths"]:
                specs = [] if plan["all"] else ["--", *plan["paths"]]
                rows.update(left(g, diff_rows(g, g.base(), *specs), settled))
        settled |= settled_by(cmd, here)
    if not committed:
        # the words do not show the commit (a quote in a comment, a wrapper program, a shell given a
        # string), so what is staged and what -a would take in the folder it runs in are read anyway
        for here in hidden_commit_dirs(command, cwd):
            rows.update(marker_rows(recorded("git commit -a", here)[0]))
    return sorted(rows)


def check(payload: dict) -> str | None:
    """Why this tool call is refused, or None."""
    if payload.get("tool_name") != "Bash":
        return None
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    hits = would_record(str(ti.get("command", "")), cwd)
    if not hits:
        return None
    path, line, text = hits[0]
    more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
    return f"this would record the conflict marker {text.split()[0]} in {path}:{line}{more}"


def main(argv: list[str] | None = None) -> int:
    try:
        payload = json.load(sys.stdin)
        why = check(payload)
    except Exception:  # noqa: BLE001 - a broken hook must never stop work
        return 0
    if why:
        print(f"Blocked: {why}. A rebase, merge or cherry-pick that stopped on a conflict left the "
              "markers in the file. Settle the file (keep one side, or both), stage it, and run the "
              "command again.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
