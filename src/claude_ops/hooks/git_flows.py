"""Flows for git commands, run by `claude_ops.hooks.flows`. The first two read the command line only. The others ask git
about the repository where the line alone does not tell, and a question git does not answer makes the flow broken.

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
import glob
import os
import re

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


def _makes(init: dict) -> bool:
    """Whether a `git init` makes a repository. In one that exists already it changes nothing."""
    git = os.path.join(_made_by(init), ".git")
    return not os.path.exists(git) or any(git == g or git.startswith(g + os.sep) for g in init["gone"])


def stage_all(call: flows.Call):
    """`git add -A`, `--all` or `.`, which also stages files nobody meant to commit."""
    found = _git(call, "init", "add", "stage")   # `stage` is git's other name for `add`
    fresh = {_made_by(i) for i in found if i["sub"] == "init"}
    if fresh:
        fresh -= {_made_by(i) for i in _placed(call) if i["sub"] == "init" and not _makes(i)}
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
    """git's answer in this folder, or "" when it says no, as for a folder that is not there yet or that nobody may enter. No
    answer raises."""
    if not os.path.isdir(folder) or not os.access(folder, os.X_OK):
        return ""
    p = flows.ended(["git", "--no-optional-locks", *args], cwd=folder, timeout=GIT_SECONDS)
    return p.stdout.decode(errors="replace").strip() if p.returncode == 0 else ""


def _placed(call: flows.Call) -> list[dict]:
    """The git commands of the line in order, each with `dir` as the line names it, also when it is not there yet,
    `step`, its command, and `gone`, what an `rm` before it deleted. One whose folder nobody can read from the line is
    left out. `gh repo clone` is given as a clone, and `gh pr checkout` as `pr-checkout`."""
    if "git" not in call.command:
        return []
    # `cd $(...)` is read as a command of the subshell in it, so that one is taken off again
    moves = [(at, c["frames"][:-1] if any(x.endswith("$") for x in w) else c["frames"], w)
             for at, c in enumerate(commandline.parse(call.command))
             if (w := commandline.unwrap(c["words"])) and w[0] in ("cd", "pushd", "popd")]
    found, gone = [], []
    for cmd, here in call.steps():
        words, names = cmd["words"], cmd["names"]
        program = os.path.basename(words[0])
        if program == "rm":
            gone += [os.path.normpath(os.path.join(here, commandline.expand(w, names))) for w in words[1:] if not w.startswith("-")]
        if program == "gh":
            words = commandline._gh_words(words)[0]
            if words[1:3] == ["repo", "clone"]:
                words = ["git", "clone", *words[3:]]
            elif words[1:3] in (["pr", "checkout"], ["pr", "co"]):
                words = ["git", "pr-checkout", *words[3:]]
        if os.path.basename(words[0]) != "git":
            continue
        # a `cd` in a subshell that has ended moved nothing here
        if any(at < cmd["at"] and cmd["frames"][:len(inside)] == inside
               and ("-" in w[1:] or re.search(r"[$`]", commandline.expand(" ".join(w[1:]), names))) for at, inside, w in moves):
            continue
        inv = commandline.parse_git(words[1:], here, names)
        if not inv:
            continue
        before = words[1:len(words) - len(inv["args"]) - 1]
        if any(a.split("=")[0] == "--git-dir" for a in before):
            continue
        for a, b in zip(before, before[1:]):
            if a == "-C":
                here = os.path.join(here, commandline.expand(b, names))
        if "$" in here or "`" in here:
            continue
        found.append(dict(inv, dir=os.path.normpath(here), args=[commandline.expand(a, names) for a in inv["args"]],
                          names=names, step=cmd, gone=list(gone)))
    return found


#: short options of `checkout`, `switch` and `restore` that take no value, so others may stand behind them in one word
_NO_VALUE = "qftldmpSW"


def _values(args: list[str], *names: str) -> list[str]:
    """The values of these options, joined (`-bx`, `--create=x`), as the next word, or behind other letters (`-qb x`)."""
    found = []
    for at, a in enumerate(args):
        for n in names:
            if a == n:
                found += args[at + 1:at + 2]
            elif a.startswith(n + "="):
                found.append(a[len(n) + 1:])
            elif len(n) == 2 and (bundle := re.match(rf"-[{_NO_VALUE}]*{n[1]}", a)):
                found += [a[bundle.end():]] if a[bundle.end():] else args[at + 1:at + 2]
    return found


def _plain(args: list[str], valued: set[str]) -> list[str]:
    """The words that are no option and no option's value."""
    words = iter(args)
    return [w for w in words if not (w in valued and next(words, "") is not None) and not w.startswith("-")]


#: what `_Line.branch` says of a HEAD that is on no branch, or on one that the line does not tell
NO_BRANCH = "(none)"
_NEW_BRANCH = {"checkout": ("-b", "-B", "--orphan"), "switch": ("-c", "-C", "--create", "--force-create", "--orphan")}
_CLONE_VALUES = {"-b", "--branch", "-o", "--origin", "--depth", "--reference", "-c", "--config", "-j", "--jobs", "--filter",
                 "--template", "-u", "--upload-pack", "--upstream-remote-name"}


class _Line:
    """What the earlier commands of a line did to each repository: the ones it made, and the branch each is on. The
    commands that may move a branch are kept, and git is asked about them only once a flow needs a branch."""

    def __init__(self):
        self.moves: dict[str, list[dict]] = {}
        self.made: set[str] = set()
        self.on: dict[str, str] = {}
        self.before: dict[str, str | None] = {}     # None is the branch that git has now

    def fresh(self, folder: str) -> bool:
        """Whether the folder is in a repository that the line itself made."""
        return any(folder == m or folder.startswith(m + os.sep) for m in self.made)

    def root(self, folder: str) -> str:
        """The folder that holds `.git`, so that a `cd` inside a repository changes nothing."""
        at = folder
        while not os.path.exists(os.path.join(at, ".git")):
            up = os.path.dirname(at)
            if up == at:
                return folder
            at = up
        return at

    def branch(self, folder: str) -> str:
        root = self.root(folder)
        for inv in self.moves.pop(root, []):
            self._move(root, inv)
        return self.on.get(root) or self._head(root)

    @staticmethod
    def _head(root: str) -> str:
        return ask(root, "symbolic-ref", "--quiet", "--short", "HEAD")

    def _goes(self, root: str, name: str) -> None:
        self.before[root], self.on[root] = self.on.get(root), name

    def see(self, inv: dict) -> None:
        sub, args = inv["sub"], inv["args"]
        if sub == "init":
            if _makes(inv):
                self.made.add(_made_by(inv))
        elif sub == "clone":
            plain = _plain(args, _CLONE_VALUES)
            if plain:
                name = plain[1] if plain[1:] else re.sub(r"\.git$", "", re.split(r"[/:]", plain[0].rstrip("/"))[-1])
                self.made.add(os.path.normpath(os.path.join(inv["dir"], name)))
        else:
            self.moves.setdefault(self.root(inv["dir"]), []).append(inv)

    def _move(self, root: str, inv: dict) -> None:
        sub, args = inv["sub"], inv["args"]
        if sub == "pr-checkout":
            self._goes(root, NO_BRANCH)              # the branch of the pull request, whose name is not on the line
        elif sub in _NEW_BRANCH:
            new = _values(args, *_NEW_BRANCH[sub])
            plain = [a for a in args if a == "-" or not a.startswith("-")]
            if new:
                self._goes(root, new[0])
            elif "--" in args or len(plain) != 1 or (sub == "checkout" and _is_file(inv["dir"], plain[0])):
                return                               # files, or nothing that moves HEAD
            elif plain[0] in ("-", "@{-1}"):
                self._goes(root, (self.before[root] or self._head(root) or NO_BRANCH) if root in self.before else NO_BRANCH)
            else:
                self._goes(root, NO_BRANCH if {"--detach", "-d"} & set(args) else plain[0])
        elif sub == "branch" and {"-m", "-M", "--move"} & set(args):
            plain = _plain(args, set())
            if len(plain) == 1 or plain[:1] == [self.on.get(root) or self._head(root)]:
                self.on[root] = plain[-1]
        elif sub == "symbolic-ref":
            plain = _plain(args, {"-m"})
            if plain[:1] == ["HEAD"] and len(plain) == 2:
                self.on[root] = plain[1].removeprefix("refs/heads/")


def _is_file(folder: str, word: str) -> bool:
    """Whether `git checkout WORD` takes a file back, not a branch of that name."""
    return (word in EVERYTHING or glob.has_magic(word) or os.path.lexists(os.path.join(folder, word))) \
        and not ask(folder, "rev-parse", "--verify", "--quiet", f"{word}^{{commit}}")


def _here(url: str) -> bool:
    """Whether a remote is a folder on this disk, which is somebody's trial."""
    return url.startswith(("/", ".", "~", "file:"))


def commit_on_main(call: flows.Call):
    """A commit on the main branch of a repository that the server already has."""
    if "commit" not in call.command:
        return None
    moment, line = False, _Line()
    for inv in _placed(call):
        line.see(inv)
        if inv["sub"] != "commit" or "--dry-run" in _options(inv["args"], COMMIT_VALUES, COMMIT_ATTACHED):
            continue
        moment = True
        at = inv["dir"]
        branch = "" if line.fresh(at) else line.branch(at)
        if branch not in call.settings.get("branches", ["main", "master"]) \
                or not ask(at, "for-each-ref", "--count=1", f"refs/remotes/origin/{branch}"):
            continue
        url = ask(at, "remote", "get-url", "origin")
        slug = (github_remote.slug(url) or "").lower()
        if url and not _here(url) and not any(fnmatch.fnmatch(slug, str(d).lower()) for d in call.settings.get("direct", [])):
            return flows.Hold("This commits on the main branch, which takes changes through a pull request. "
                              "git switch -c <branch> takes your edits along, then commit there.")
    return flows.Pass() if moment else None


#: one side of a conflict, or a choice by hand
_CHOSEN = {"--ours", "--theirs", "--merge", "--conflict", "-m", "-p", "--patch"}


def _would_lose(inv: dict) -> str | None:
    """The files whose edits this command deletes, "" for none, or None when it is no command that deletes edits."""
    at, sub, args = inv["dir"], inv["sub"], inv["args"]
    given = {a.split("=")[0] for a in args}
    changed = ("diff", "--name-only", "HEAD", "--")
    if sub == "reset":
        return ask(at, *changed) if "--hard" in given else None
    if sub not in ("checkout", "switch", "restore") or given & _CHOSEN:
        return None
    if sub == "restore":
        staged = bool(given & {"--staged", "-S", "-SW", "-WS"})
        if staged and not given & {"--worktree", "-W", "-SW", "-WS"}:
            return None                              # only out of the index, the file keeps the edits
        paths, tree = _plain(args, {"-s", "--source"}), staged or bool(_values(args, "-s", "--source"))
    else:
        if given & ({"-f", "--force"} if sub == "checkout" else {"-f", "--force", "--discard-changes"}):
            return ask(at, *changed)
        if sub == "switch" or _values(args, *_NEW_BRANCH[sub]):
            return None
        cut = args.index("--") if "--" in args else len(args)
        first, paths = [a for a in args[:cut] if not a.startswith("-")], args[cut + 1:]
        tree = bool(first)
        if cut == len(args):
            tree = bool(first) and not _is_file(at, first[0])
            paths = first[1:] if tree else first
    if not paths:
        return None
    return ask(at, *(changed if tree else ("diff", "--name-only", "--")), *paths)


def _edited(at: str, paths: list[str]) -> set[str]:
    """The files with edits that these pathspecs name: all of them without one, or with one that the line does not tell."""
    unknown = not paths or any(re.search(r"[$`{]", p) for p in paths)
    return set(ask(at, "diff", "--name-only", "HEAD", "--", *([":/"] if unknown else paths)).splitlines())


class _Saved:
    """The edited files of one repository that the earlier commands of a line put in a commit or a stash."""

    def __init__(self):
        self.staged: set[str] = set()
        self.committed: set[str] = set()
        self.stashed: set[str] = set()

    def see(self, inv: dict) -> None:
        sub, at, args = inv["sub"], inv["dir"], inv["args"]
        if sub in ("add", "stage"):
            plan = commandline.add_plan({**inv, "sub": "add"})
            if plan:
                self.staged |= _edited(at, plan["paths"])
        elif sub == "commit":
            plan = commandline.commit_plan(inv)
            if not plan:
                return
            if plan["all"] or plan["paths"]:
                self.committed |= _edited(at, [] if plan["all"] else plan["paths"])
            if plan["include"] or not plan["paths"]:
                index = set(ask(at, "diff", "--cached", "--name-only").splitlines())
                self.committed |= self.staged | (index - set(ask(at, "diff", "--name-only").splitlines()))
        elif sub == "stash":
            if args[:1] in (["pop"], ["apply"]):
                self.stashed = set()
            elif args[:1] == ["save"]:
                self.stashed |= _edited(at, [])
            elif not args or args[0] == "push" or args[0].startswith("-"):
                # the word after -m, also after -um, is the message
                plain = [w for before, w in zip(["", *args], args) if not w.startswith("-")
                         and not re.fullmatch(r"-[a-zA-Z]*m|--message", before)]
                self.stashed |= _edited(at, plain[1:] if args[0:1] == ["push"] else plain)


def _names(source: str, file: str) -> bool:
    """Whether the source of a copy names this file. Where the line does not tell its folder, the base name decides."""
    if file == source or file.startswith(source + os.sep) or fnmatch.fnmatch(file, source):
        return True
    return bool(re.search(r"[$`]", source)) and fnmatch.fnmatch(os.path.basename(file), os.path.basename(source))


def _copied(call: flows.Call, inv: dict, root: str, lost: set[str]) -> bool:
    """Whether an earlier step copied or moved every one of these files to another place."""
    sources = []
    for cmd, here in call.steps():
        if cmd["at"] >= inv["step"]["at"] or os.path.basename(cmd["words"][0]) not in ("cp", "mv"):
            continue
        plain = [w for w in cmd["words"][1:] if not w.startswith("-")]
        into = any(re.match(r"-[a-zA-Z]*t|--target-directory", w) for w in cmd["words"][1:])
        sources += [os.path.realpath(os.path.join(here, commandline.expand(w, cmd["names"])))
                    for w in (plain if into else plain[:-1])]
    files = [os.path.realpath(os.path.join(root, f)) for f in lost]
    return all(any(_names(s, f) for s in sources) for f in files)


def lose_edits(call: flows.Call):
    """A reset, a checkout or a restore over edits that no commit holds."""
    if not re.search(r"\b(?:reset|checkout|switch|restore)\b", call.command):
        return None
    moment, line = False, _Line()
    saved: dict[str, tuple[_Saved, list[dict]]] = {}
    for inv in _placed(call):
        at = line.root(inv["dir"])
        kept, unread = saved.setdefault(at, (_Saved(), []))
        unread.append(inv)
        line.see(inv)
        lost = None if line.fresh(inv["dir"]) else _would_lose(inv)
        if lost is None:
            continue
        moment = True
        while lost and unread:                       # what was saved counts only when something is lost
            kept.see(unread.pop(0))
        left = set(lost.splitlines()) - kept.committed - kept.stashed
        if left and not _copied(call, inv, at, left):
            return flows.Hold("There are edits here that no commit holds, and this deletes them for good. Commit them on a "
                              "branch first. To come level with the server, use git pull --ff-only.")
    return flows.Pass() if moment else None


def _linked(folder: str) -> bool:
    """Whether the folder is in a linked worktree, whose `.git` is a file that names a `worktrees` folder."""
    git = os.path.join(_Line().root(folder), ".git")
    if not os.path.isfile(git):
        return False
    with open(git, encoding="utf-8", errors="replace") as f:
        return "/worktrees/" in f.read(4096)


def shared_identity(call: flows.Call):
    """`git config user.email ...` in a linked worktree, which changes the author for every worktree."""
    if "config" not in call.command:
        return None
    moment, added, line = False, [], _Line()
    for inv in _placed(call):
        line.see(inv)
        args = inv["args"]
        if inv["sub"] == "worktree" and args[:1] == ["add"]:
            added += [os.path.normpath(os.path.join(inv["dir"], w)) for w in _plain(args[1:], {"-b", "-B", "--reason"})[:1]]
        if inv["sub"] != "config":
            continue
        plain = _plain(args, set())
        plain = plain[1:] if plain[:1] == ["set"] else plain
        options = {a.split("=")[0] for a in args if a.startswith("-")} - {"--local", "--add", "--replace-all", "--all"}
        if len(plain) < 2 or not IDENTITY.fullmatch(plain[0]) or options:
            continue                                 # a reading, a removal, or a file of its own (--global, --worktree)
        moment = True
        if not line.fresh(inv["dir"]) and (inv["dir"] in added or _linked(inv["dir"])):
            return flows.Hold("All worktrees of a repository share this setting, so every later commit in them gets this "
                              "author. For one command write git -c user.name=... -c user.email=... <command>.")
    return flows.Pass() if moment else None


def push_local(call: flows.Call):
    """A push of a branch that is only for a proof on this machine."""
    if "push" not in call.command:
        return None
    moment, line = False, _Line()
    for inv in _placed(call):
        line.see(inv)
        at, args = inv["dir"], inv["args"]
        options = _options(args, "o")
        if inv["sub"] != "push" or options & {"-d", "--delete", "-n", "--dry-run"}:
            continue
        moment = True
        plain = _plain(args, commandline.PUSH_WITH_VALUE - {"--signed"})
        every = bool(options & {"--all", "--branches", "--mirror"})
        patterns = [s.lstrip("+").partition(":")[0] for s in plain[1:] if "*" in s]
        sent = ask(at, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() if every or patterns else []
        if not every:
            sent = [b for b in sent if any(fnmatch.fnmatch(f"refs/heads/{b}", p) or fnmatch.fnmatch(b, p) for p in patterns)]
        for spec in plain[1:] or ([] if every or "--tags" in options else ["HEAD"]):
            source, colon, target = spec.lstrip("+").partition(":")
            if source or not colon:                  # `:name` deletes
                sent += [line.branch(at) if source in ("HEAD", "@") else source, target]
        local = call.settings.get("branches", ["plant/*", "proof/*"])
        remote = plain[0] if plain else "origin"
        if any(fnmatch.fnmatch(s.removeprefix("refs/heads/"), p) for s in sent if s for p in local) \
                and not _here(ask(at, "remote", "get-url", remote) or remote):
            return flows.Hold("This branch is for a proof on this machine and is never pushed. Put what should be sent "
                              "on a branch with another name.")
    return flows.Pass() if moment else None
