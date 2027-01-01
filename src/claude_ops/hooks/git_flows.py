"""Flows for git commands, run by `claude_ops.hooks.flows`. They read the command line only and start no process.

    "git-stage-all": {"function": "claude_ops.hooks.git_flows:stage_all", "tools": "Bash"},
    "git-no-verify": {"function": "claude_ops.hooks.git_flows:no_verify", "tools": "Bash"}
"""
from __future__ import annotations

from claude_ops.hooks import commandline, flows

#: path words that stage the whole tree, or all of the present folder
EVERYTHING = {".", "./", ":/", "*"}
#: short options of `git commit` that take the rest of their word, or the next word, as a value
COMMIT_VALUES = "mFCct"
#: short options whose value, if any, is the rest of the same word
COMMIT_ATTACHED = "Su"
#: long options of `git commit` and `git push` whose value may be the next word
LONG_VALUES = {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author", "--date",
               "--fixup", "--squash", "--trailer", "--push-option", "--repo", "--receive-pack", "--exec"}


def _git(call: flows.Call, *subcommands: str) -> list[dict]:
    if "git" not in call.command:
        return []
    return [i for i in commandline.git_invocations(call.command, call.cwd) if i["sub"] in subcommands]


def _options(args: list[str], short_values: str = "", attached: str = "") -> set[str]:
    """The options given, without their values and without anything after `--`."""
    found: set[str] = set()
    words = iter(args)
    for word in words:
        if word == "--":
            break
        if word.startswith("--"):
            name = word.split("=", 1)[0]
            found.add(name)
            if name in LONG_VALUES and "=" not in word:
                next(words, None)
        elif word.startswith("-"):
            for at, letter in enumerate(word[1:], 1):
                found.add("-" + letter)
                if letter in short_values:
                    if at == len(word) - 1:
                        next(words, None)
                    break
                if letter in attached:
                    break
    return found


def stage_all(call: flows.Call):
    """`git add -A`, `--all` or `.`, which also stages files nobody meant to commit."""
    found = _git(call, "add")
    if not found:
        return None
    for inv in found:
        options = _options(inv["args"])
        if options & {"-n", "--dry-run", "-p", "--patch", "-i", "--interactive"}:
            continue
        # -u stages only files git already tracks, also with `.`
        if options & {"-A", "--all", "--no-ignore-removal"} or (
                EVERYTHING & set(inv["args"]) and not options & {"-u", "--update"}):
            return flows.Hold("This stages every file, also ones you did not mean to commit. "
                              "Name the files: git add <file> ... (or git add -p for parts of a file).")
    return flows.Pass()


def no_verify(call: flows.Call):
    """`--no-verify` on a commit or push, or `git commit -n`, which skip the repository's own checks."""
    found = _git(call, "commit", "push")
    if not found:
        return None
    for inv in found:
        if inv["sub"] == "commit":
            options = _options(inv["args"], COMMIT_VALUES, COMMIT_ATTACHED)
            skips = options & {"--no-verify", "-n"}
        else:
            skips = _options(inv["args"], "o") & {"--no-verify"}   # `git push -n` only tries
        if skips:
            return flows.Hold("This skips the repository's own checks. Run it without the option and fix what "
                              "the check finds, unless the user asked for the skip.")
    return flows.Pass()
