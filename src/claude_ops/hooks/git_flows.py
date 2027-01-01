"""Flows for git commands, run by `claude_ops.hooks.flows`. The first two read the command line only. The others ask git
about the repository where the line alone does not tell, and a question git does not answer holds nothing.

    "git-stage-all": {"function": "claude_ops.hooks.git_flows:stage_all", "tools": "Bash"},
    "git-no-verify": {"function": "claude_ops.hooks.git_flows:no_verify", "tools": "Bash"},
    "git-commit-main": {"function": "claude_ops.hooks.git_flows:commit_on_main", "tools": "Bash",
                        "settings": {"branches": ["main", "master"], "direct": ["example-org/notes"]}},
    "git-lose-edits": {"function": "claude_ops.hooks.git_flows:lose_edits", "tools": "Bash"},
    "git-shared-identity": {"function": "claude_ops.hooks.git_flows:shared_identity", "tools": "Bash"},
    "git-push-local": {"function": "claude_ops.hooks.git_flows:push_local", "tools": "Bash",
                       "settings": {"branches": ["plant/*", "proof/*"]}}

`direct` names the repositories whose work goes straight to the main branch.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess

from claude_ops import github_remote
from claude_ops.hooks import commandline, flows

#: path words that stage the whole tree, or all of the present folder
EVERYTHING = {".", "./", ":/", "*", "./*", "..", "../"}
#: short options of `git commit` that take the rest of their word, or the next word, as a value
COMMIT_VALUES = "mFCct"
#: short options whose value, if any, is the rest of the same word
COMMIT_ATTACHED = "Su"
#: long options of `git commit` and `git push` whose value may be the next word
LONG_VALUES = {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author", "--date",
               "--fixup", "--squash", "--cleanup", "--pathspec-from-file", "--trailer", "--push-option", "--repo", "--receive-pack", "--exec"}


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


def _made_by(init: dict) -> str:
    """The folder whose repository a `git init` makes."""
    words = iter(init["args"])
    for word in words:
        if word in ("-b", "--initial-branch", "--template", "--separate-git-dir", "--object-format"):
            next(words, None)
        elif not word.startswith("-"):
            # it may not exist yet, so the path is taken as written
            return os.path.normpath(os.path.join(init["dir"], commandline.expand(word, init["names"])))
    return init["dir"]


def stage_all(call: flows.Call):
    """`git add -A`, `--all` or `.`, which also stages files nobody meant to commit."""
    found = _git(call, "init", "add", "stage")   # `stage` is git's other name for `add`
    fresh = {_made_by(i) for i in found if i["sub"] == "init"}
    found = [i for i in found if i["sub"] != "init"]
    if not found:
        return None
    for inv in found:
        # in a repository made on this very line, everything there was put there to be committed
        if inv["dir"] in fresh:
            continue
        args = inv["args"]
        options = _options(args)
        if options & {"-n", "--dry-run", "-p", "--patch", "-i", "--interactive", "-e", "--edit", "--refresh",
                      "-u", "--update", "--pathspec-from-file"}:
            continue
        at = args.index("--") if "--" in args else len(args)
        paths = [a for a in args[:at] if not a.startswith("-")] + args[at + 1:]
        # with a path, `-A` covers that path only
        if EVERYTHING & set(paths) or (not paths and options & {"-A", "--all", "--no-ignore-removal"}):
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


# --- flows that ask git -----------------------------------------------------------------------------------------

#: how long one question to git may take. The frame ends the whole flow as well
GIT_SECONDS = 0.4
IDENTITY = re.compile(r"(?:user|author|committer)\.(?:name|email)", re.I)


def ask(folder: str, *args: str) -> str:
    """git's answer in this folder, or "" when it gives none."""
    try:
        p = subprocess.run(["git", "--no-optional-locks", *args], cwd=folder, capture_output=True, timeout=GIT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return p.stdout.decode(errors="replace").strip() if p.returncode == 0 else ""


def _placed(call: flows.Call) -> list[dict]:
    """The git commands of the line in order, without those whose folder nobody can read from the line, or that is
    not there yet. `commandline` takes the present folder for these, and git would answer about the wrong repository."""
    if "git" not in call.command:
        return []
    moves = [(at, w) for at, c in enumerate(commandline.parse(call.command))
             if (w := commandline.unwrap(c["words"])) and w[0] in ("cd", "pushd", "popd")]
    found = []
    for cmd, here in call.steps():
        words, names = cmd["words"], cmd["names"]
        if os.path.basename(words[0]) != "git":
            continue
        if any(at < cmd["at"] and ("-" in w[1:] or re.search(r"[$`]", commandline.expand(" ".join(w[1:]), names)))
               for at, w in moves):
            continue
        inv = commandline.parse_git(words[1:], here, names)
        if not inv:
            continue
        before = words[1:len(words) - len(inv["args"]) - 1]
        if "--git-dir" in before or any(a == "-C" and not os.path.isdir(os.path.join(here, commandline.expand(b, names)))
                                        for a, b in zip(before, before[1:])):
            continue
        inv["args"] = [commandline.expand(a, names) for a in inv["args"]]
        found.append(dict(inv, names=names))
    return found


def _branch_after(inv: dict) -> str | None:
    """The branch that a `git checkout` or `git switch` goes to, as far as the line tells."""
    args = inv["args"]
    if inv["sub"] not in ("checkout", "switch") or "--" in args:
        return None
    for a, b in zip(args, args[1:]):
        if a in ("-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"):
            return b
    return next((a for a in args if not a.startswith("-")), None)


def _current(folder: str, on: dict[str, str]) -> str:
    return on.get(folder) or ask(folder, "symbolic-ref", "--quiet", "--short", "HEAD")


def _elsewhere(folder: str) -> str:
    """The address of `origin` when it is on another machine. A remote on this disk is somebody's trial."""
    url = ask(folder, "remote", "get-url", "origin")
    return "" if url.startswith(("/", ".", "~", "file:")) or ":" not in url else url


def commit_on_main(call: flows.Call):
    """A commit on the main branch of a repository that the server already has."""
    moment, on, fresh = False, {}, set()
    for inv in _placed(call):
        at = inv["dir"]
        if inv["sub"] == "init":
            fresh.add(_made_by(inv))
        on[at] = _branch_after(inv) or on.get(at, "")
        if inv["sub"] != "commit" or "--dry-run" in _options(inv["args"], COMMIT_VALUES, COMMIT_ATTACHED):
            continue
        moment = True
        branch = "" if at in fresh else _current(at, on)
        if branch not in call.settings.get("branches", ["main", "master"]) \
                or not ask(at, "for-each-ref", "--count=1", f"refs/remotes/origin/{branch}"):
            continue
        url = _elsewhere(at)
        slug = (github_remote.slug(url) or "").lower()
        if url and not any(fnmatch.fnmatch(slug, str(d).lower()) for d in call.settings.get("direct", [])):
            return flows.Hold("This commits on the main branch, which takes changes through a pull request. "
                              "git switch -c <branch> takes your edits along, then commit there.")
    return flows.Pass() if moment else None


def lose_edits(call: flows.Call):
    """`git reset --hard` or `git checkout -- <file>` over edits that no commit holds."""
    moment, kept = False, set()
    for inv in _placed(call):
        at, args, lost = inv["dir"], inv["args"], ""
        if inv["sub"] in ("commit", "stash"):
            kept.add(at)                             # an earlier step of the line puts the edits away
        elif inv["sub"] == "reset" and "--hard" in args:
            moment = True
            lost = at not in kept and ask(at, "status", "--porcelain", "--untracked-files=no")
        elif inv["sub"] == "checkout" and "--" in args[:-1]:
            cut = args.index("--")
            if _options(args) & {"--ours", "--theirs", "--merge", "--conflict", "-m", "-p", "--patch"}:
                continue                             # one side of a conflict, or a choice by hand
            moment = True
            tree = [a for a in args[:cut] if not a.startswith("-")]      # from a commit it replaces staged edits too
            lost = at not in kept and ask(at, "diff", "--name-only", *(["HEAD"] if tree else []), "--", *args[cut + 1:])
        if lost:
            return flows.Hold("There are edits here that no commit holds, and this deletes them for good. Commit them on a "
                              "branch first. To come level with the server, use git pull --ff-only.")
    return flows.Pass() if moment else None


def _linked(folder: str) -> bool:
    """Whether the folder is in a linked worktree, whose `.git` is a file that names a `worktrees` folder."""
    while True:
        git = os.path.join(folder, ".git")
        if os.path.isfile(git):
            with open(git, encoding="utf-8", errors="replace") as f:
                return "/worktrees/" in f.read(4096)
        up = os.path.dirname(folder)
        if os.path.isdir(git) or up == folder:
            return False
        folder = up


def shared_identity(call: flows.Call):
    """`git config user.email ...` in a linked worktree, which changes the author for every worktree."""
    if "config" not in call.command:
        return None
    moment, added = False, []
    for inv in _git(call, "config", "worktree"):     # also a folder that the line makes, so no folder is left out
        args = [commandline.expand(a, inv["names"]) for a in inv["args"]]
        if inv["sub"] == "worktree":
            words = iter(args[1:] if args[:1] == ["add"] else [])
            for word in words:
                if word in ("-b", "-B", "--reason"):
                    next(words, None)
                elif not word.startswith("-"):
                    added.append(os.path.normpath(os.path.join(inv["dir"], word)))
                    break
            continue
        plain = [a for a in args if not a.startswith("-")]
        plain = plain[1:] if plain[:1] == ["set"] else plain
        other = {a.split("=")[0] for a in args} - {"--local", "--add", "--replace-all", "--all"}
        if len(plain) < 2 or not IDENTITY.fullmatch(plain[0]) or any(o.startswith("-") for o in other - set(plain)):
            continue                                 # a reading, a removal, or a file of its own (--global, --worktree)
        moment = True
        if inv["dir"] in added or _linked(inv["dir"]):
            return flows.Hold("All worktrees of a repository share this setting, so every later commit in them gets this "
                              "author. For one command write git -c user.name=... -c user.email=... <command>.")
    return flows.Pass() if moment else None


def push_local(call: flows.Call):
    """A push of a branch that is only for a proof on this machine."""
    if "push" not in call.command:
        return None
    moment, on = False, {}
    for inv in _placed(call):
        at, args = inv["dir"], inv["args"]
        on[at] = _branch_after(inv) or on.get(at, "")
        if inv["sub"] != "push" or _options(args, "o") & {"-d", "--delete", "-n", "--dry-run"}:
            continue
        moment = True
        words = iter(args)
        plain = [w for w in words if not (w in commandline.PUSH_WITH_VALUE and next(words, "") is not None)
                 and not w.startswith("-")]
        if not plain[1:] and _options(args, "o") & {"--all", "--branches", "--mirror", "--tags"}:
            continue
        sent = []
        for spec in plain[1:] or ["HEAD"]:
            source, colon, target = spec.lstrip("+").partition(":")
            if source or not colon:                  # `:name` deletes
                sent += [_current(at, on) if source in ("HEAD", "@") else source, target]
        local = call.settings.get("branches", ["plant/*", "proof/*"])
        if any(fnmatch.fnmatch(s.removeprefix("refs/heads/"), p) for s in sent if s for p in local):
            return flows.Hold("This branch is for a proof on this machine and is never pushed. Put what should be sent "
                              "on a branch with another name.")
    return flows.Pass() if moment else None
