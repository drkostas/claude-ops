"""Refuse a tool call that would change a production checkout by hand (a PreToolUse hook).

Some folders are checkouts that only a deploy step may move: a service runs its code from them,
and the deploy moves them to a new commit only after that commit's tests passed, then restarts
what changed. A `git checkout` or an edit there by hand skips all of that, and the service imports
whatever is on disk at its next start. This hook refuses such a call (exit 2, with the reason sent
back to the model):

- a Bash command that runs a git subcommand that changes the working tree, the index, HEAD or the
  stash (checkout, switch, reset, pull, merge, rebase, restore, clean, stash, commit, add, ...) in a
  protected folder, whether it gets there by `cd`, `pushd`, `git -C` or `--work-tree`, with the
  folder named directly or through a variable the same line assigned (`L=~/x; git -C "$L" ...`);
- `git worktree remove` or `git worktree move` of a protected folder;
- text a Bash command writes into a file there (a here-document, `echo` or `printf` redirected, or
  piped into `tee`). A target held in a variable the line assigned is judged where that variable
  points. A target that starts with a variable nobody on the line assigned (`$T/notes.md` after
  `T=$(mktemp -d)`) has an unknown folder, so it is not joined to the current folder. It is refused
  only when the rest of it names a protected folder (`$T/worktrees/app-live/x`);
- Write, Edit, MultiEdit and NotebookEdit of a file inside one.

Reading stays allowed: log, show, status, diff, rev-parse, fetch, reflog, `stash list`,
`symbolic-ref` with one name (which only says where that name points, as in
`git symbolic-ref --short HEAD`), and `worktree add` of a new folder (how a session makes its own
worktree from a protected checkout). `symbolic-ref` with a second name writes the ref, and with
`-d` or `--delete` removes it, so both stay refused.
The command line is read by `commandline`, shared with the other hooks.

The protected folders are regular expressions matched against absolute paths, from `--pattern`
(repeatable), else from a JSON file:

    {
      "patterns": ["/worktrees/[^/]+-(live|next)(/|$)"],
      "message": "Build in your own worktree: git worktree add ~/worktrees/<topic> origin/main."
    }

A command that starts a shell script from a file (`bash FILE`, `source FILE`, or the file's own path, also behind
`claude-ops detach --`) runs what stands in the file, and by itself the hook reads the line alone. With `scripts` in
the file it reads that script too, as if its lines had been typed, up to 64 KB and one level deep:

    "scripts": {"mode": "count", "log": "~/.local/state/claude-ops/scripts.jsonl"}

`"count"` refuses nothing and writes one line for each script that would be refused (the time, this check's name and
the script's path, never a line out of it, since a script can hold a key). `"refuse"` refuses it. In both, a script
that cannot be read lets the call go through and leaves a line that says so. A script that lies in a protected folder
itself is not read, because the deploy step is one. A Python file is not read either, and neither is a script that
`xargs` starts.

The file is `--config`, else `CLAUDE_OPS_PROTECTED_CHECKOUTS_CONFIG`, else
`~/.config/claude-ops/protected-checkouts.json`. With no patterns nothing is refused. On anything
unexpected the call goes through: a broken hook must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`).

    python3 -P -m claude_ops.hooks.protected_checkouts [--pattern REGEX ...] [--config FILE]
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

from . import commandline, ending

#: git subcommands that change the working tree, the index, HEAD, a ref or the stash
CHANGES = {"checkout", "switch", "reset", "pull", "merge", "rebase", "restore", "clean", "stash",
           "cherry-pick", "am", "commit", "apply", "revert", "rm", "mv", "add", "read-tree",
           "checkout-index", "update-index", "update-ref", "symbolic-ref"}
#: `git stash` forms that only read
STASH_READS = {"list", "show"}
#: `git symbolic-ref` options that only shape a read's output
SYMBOLIC_REF_READ_FLAGS = {"-q", "--quiet", "--short", "--no-short", "--recurse", "--no-recurse"}
#: the most of a script that is read, and the log its lines go to when the settings name none
SCRIPT_BYTES = 64 * 1024
SCRIPT_LOG = "~/.local/state/claude-ops/protected-checkouts-scripts.jsonl"
EDITS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
DEFAULT_CONFIG = "~/.config/claude-ops/protected-checkouts.json"


def config(argv: list[str]) -> tuple[list[re.Pattern], str, dict]:
    """(the protected folder patterns, the extra message, the settings for scripts) from the command line or the file."""
    patterns, path, i = [], None, 0
    while i < len(argv):
        if argv[i] == "--pattern" and i + 1 < len(argv):
            patterns.append(argv[i + 1])
            i += 2
        elif argv[i] == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
            i += 2
        else:
            i += 1
    message, scripts = "", {}
    if not patterns:
        path = path or os.environ.get("CLAUDE_OPS_PROTECTED_CHECKOUTS_CONFIG") or DEFAULT_CONFIG
        try:
            with open(os.path.expanduser(path)) as f:
                data = ending.mapping(json.load(f))
            patterns, message = list(data.get("patterns") or []), str(data.get("message") or "")
            scripts = ending.mapping(data.get("scripts") or {})
        except (OSError, ValueError) as e:
            ending.unread(e, path, DEFAULT_CONFIG)
            return [], "", {}
    return [re.compile(p) for p in patterns], message, scripts


def protected(path: str, patterns: list[re.Pattern]) -> bool:
    full = os.path.normpath(os.path.abspath(os.path.expanduser(path)))
    return any(p.search(full + "/") for p in patterns)


def symbolic_ref_reads(args: list[str]) -> bool:
    """True when `git symbolic-ref <args>` only reads: one name, and only options that shape the
    output. A second name writes the ref, and `-d`, `--delete`, `-m` or any other option is not
    read as harmless."""
    names = []
    for a in args:
        if a in SYMBOLIC_REF_READ_FLAGS:
            continue
        if a.startswith("-"):
            return False
        names.append(a)
    return len(names) == 1


def check_bash(command: str, cwd: str, patterns: list[re.Pattern]) -> str | None:
    """Why a Bash command is refused, or None."""
    for inv in commandline.git_invocations(command, cwd):
        where = inv["dir"]
        g = inv["globals"]
        for k, v in zip(g, g[1:]):
            if k == "--work-tree":
                where = os.path.normpath(os.path.join(inv["dir"], v))
        for k in g:
            if k.startswith("--work-tree="):
                where = os.path.normpath(os.path.join(inv["dir"], commandline.expand(k.split("=", 1)[1])))
        sub, args = inv["sub"], inv["args"]
        if sub == "worktree" and args[:1] and args[0] in ("remove", "move"):
            for a in args[1:]:
                if not a.startswith("-"):
                    target = os.path.normpath(os.path.join(inv["dir"], commandline.expand(a, inv.get("names"))))
                    if protected(target, patterns):
                        return f"`git worktree {args[0]}` of {target}"
            continue
        if sub not in CHANGES or not protected(where, patterns):
            continue
        if sub == "stash" and args[:1] and args[0] in STASH_READS:
            continue
        if sub == "symbolic-ref" and symbolic_ref_reads(args):
            continue
        return f"`git {sub}` in {where}"
    targets = [(here, target, "inline code that writes") for here, target in
               commandline.script_write_targets(command, cwd)]
    targets += [(here, target, "a write into") for here, target, _text in commandline.write_targets(command, cwd)]
    for here, target, what in targets:
        if not commandline.unknown_start(target):
            path = os.path.normpath(os.path.join(here, target))
            if protected(path, patterns):
                return f"{what} {path}"
            continue
        rest = commandline.after_unknown(target)
        if rest and any(p.search(os.path.normpath(rest) + "/") for p in patterns):
            return (f"{what} {target}. The hook cannot resolve the start of that path and the rest "
                    "of it names a protected folder, so name the path in full")
    return None


def check_scripts(command: str, cwd: str, patterns: list[re.Pattern], settings: dict) -> str | None:
    """Why a script the line starts is refused, or None. Counting, it writes the line and answers None."""
    mode = settings.get("mode")
    if mode not in ("count", "refuse"):
        return None
    refused = None
    for script in commandline.shell_scripts(command, cwd, SCRIPT_BYTES):
        if protected(script["path"], patterns):
            continue
        why = None if script["unread"] else check_bash(script["text"], script["dir"], patterns)
        if script["unread"] or (why and mode == "count"):
            log_script(settings, script["path"], script["unread"])
        elif why:
            refused = refused or f"{why}, in the script {script['path']}"
    return refused


def log_script(settings: dict, path: str, unread: str | None) -> None:
    line = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "check": "protected_checkouts",
            "script": path, **({"unread": unread} if unread else {"would_refuse": True})}
    log = os.path.expanduser(str(settings.get("log") or SCRIPT_LOG))
    os.makedirs(os.path.dirname(log) or ".", exist_ok=True)
    with open(log, "a") as f:
        f.write(json.dumps(line) + "\n")


def check(payload: dict, patterns: list[re.Pattern]) -> str | None:
    if not patterns:
        return None
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or os.getcwd()
    if tool == "Bash":
        return check_bash(str(ti.get("command", "")), cwd, patterns)
    if tool in EDITS:
        path = str(ti.get("file_path") or ti.get("notebook_path") or "")
        if path and protected(os.path.join(cwd, os.path.expanduser(path)), patterns):
            return f"a {tool} of {path}"
    return None


@ending.ends
def main(argv: list[str] | None = None) -> int:
    patterns, message, scripts = config(list(sys.argv[1:] if argv is None else argv))
    payload = json.load(sys.stdin)
    why = check(payload, patterns)
    if not why and patterns and scripts and payload.get("tool_name") == "Bash":
        command = str((payload.get("tool_input") or {}).get("command", ""))
        why = check_scripts(command, payload.get("cwd") or os.getcwd(), patterns, scripts)
    if why:
        print(f"Blocked: {why}. This folder is a production checkout that only its deploy step moves, "
              "after the new commit's tests passed, and the deploy then restarts what changed. Read it "
              "with `git -C <it> log/show/status` or `git show origin/main:<path>`, and build in a "
              "worktree of your own." + (f" {message}" if message else ""), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
