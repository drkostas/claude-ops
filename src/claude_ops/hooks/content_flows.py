"""Flows (see `claude_ops.hooks.flows`) that look at what a `git commit` would record and a `git push` would publish.

- `repo_files`, at a commit: new agent instructions, memory files and scratch notes in a public repository, and new
  programs and archives in any repository. A file the repository already holds passes. Every new name is read, and of
  the first thousand new files also how their content begins.
- `push_shapes`, at a push: added lines with the shape of a secret that a scanner flagged before, in every commit no
  remote has yet, because a scanner reads each commit and not their sum (`claude_ops.secret_shapes`).
- `workflow_files`, at a commit of a file under `.github/workflows`: a self-hosted runner in a public repository, and
  on a self-hosted runner a Python matrix or low-priority I/O.

    "repo-files": {"function": "claude_ops.hooks.content_flows:repo_files", "tools": "Bash", "seconds": 3,
                   "broken": "holds", "when_broken": {"tools": "Bash", "input": "\\\\bgit\\\\b"},
                   "settings": {"allow": ["^jane/agent-tools:", ":gradle/wrapper/gradle-wrapper\\\\.jar$"]}},
    "push-shapes": {"function": "claude_ops.hooks.content_flows:push_shapes", "tools": "Bash", "seconds": 3,
                    "settings": {"shapes": "~/work/shapes.json", "repositories": ["^jane/site$"]}},
    "workflow-files": {"function": "claude_ops.hooks.content_flows:workflow_files", "tools": "Bash", "seconds": 3,
                       "settings": {"runners": ["self-hosted", "my-mac"], "private_runners": ["vars\\\\.RUNS_ON"]}}

Every setting is optional but `shapes`, without which `push_shapes` does nothing. `allow` holds patterns that are
searched in `owner/name:path` (`:path` for a repository that is not on GitHub). `instructions`, `scratch` and
`programs` replace the patterns for paths below. `repositories` are patterns for `owner/name`, all when left out.
`runners` are patterns that name a self-hosted runner. `private_runners` name one only in a repository that is not
public, for a variable with a hosted runner as its fallback. `visibility_cache` is the file that keeps, for an hour,
what GitHub said.

The steps of a line are followed in order, since none of them has run yet: what `git add`, `git rm`, `git restore
--staged`, `git reset`, `rm`, a new branch and `--amend` change before the commit, and the commits before a push.
Before a step that is not followed exactly (another branch, `reset --hard` or with a commit, `checkout` or `restore` of
files, `stash`, a name only the shell knows), nothing is guessed: a commit after it passes, and after another branch or
base a push passes too.

Known limits: a file that is deleted and made again on the same line (`rm -r out && make && git add out`) counts as
deleted. A matrix that mixes a self-hosted and a hosted runner counts the Python versions of both.

When git or GitHub does not answer, or answers more than is read, the flow raises and the frame does what its `broken` says. Commits that a script
makes are not seen here, and a push still reads their lines.
"""
from __future__ import annotations

import fnmatch
import glob
import os
import re
import shlex
import tempfile
from collections.abc import Iterator
from pathlib import Path

from claude_ops import github_remote, secret_shapes
from claude_ops.hooks import commandline as cl
from claude_ops.hooks import public_voice
from claude_ops.hooks.flows import Call, Hold, Pass, ended

INSTRUCTIONS = [r"(^|/)(CLAUDE|AGENTS|GEMINI|MEMORY|SKILL)(\.local)?\.md$", r"(^|/)\.claude/", r"(^|/)memory/[^/]+\.md$"]
SCRATCH = [r"(?i)(^|/)(([^/]*[-_ ])?(scratch|plan|findings|handover)|notes?|todo)\.md$"]
PROGRAMS = [r"(?i)\.(jar|war|class|exe|dll|so|dylib|msi|dmg|pkg|deb|rpm|apk|aab|ipa|whl|pyc"
            r"|zip|tar|tgz|gz|bz2|xz|zst|7z|rar)$"]
#: how the content of a program begins, whatever its name says (ELF, Windows, Java and the Mac's forms)
MAGIC = (b"\x7fELF", b"MZ\x90\x00", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe")
WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
PYTHON_KEY = re.compile(r"(?mi)(?:^|[\s{,\"'])python[\w-]*[\"']?[ \t]*:[ \t]*(\[[^\]]*\]|[^\n]+|(?:\n\s*- [^\n]*)+)")
LOW_IO = re.compile(r"\btaskpolicy\b[^\n]*\s(?:-b\b|-[dg]\s*(?:throttle|utility|passive)|-c\s*(?:background|maintenance|utility))"
                    r"|\bionice\b[^\n]*\s(?:-c\s*|--class[ =])(?:3|idle)|\bLowPriority(?:Background)?IO\b"
                    r"|\bProcessType\b\W+(?:string\W+)?Background")
DIFF = ["--no-color", "--no-ext-diff", "--no-textconv", "-U0", "--src-prefix=a/", "--dst-prefix=b/"]
HOUR_S = 3600
#: the git commands that change what the next commit takes. `pull`, `merge` and `rebase` keep the files that are not
#: committed yet, so they need no step
STEPS = ("add", "stage", "rm", "restore", "reset", "checkout", "switch", "stash", "mv", "clean", "apply")
#: how many new files of one commit are opened to see whether they are programs under another name
LOOKS = 1000
NAMED = 4


class Git(cl.Git):
    """git for a flow: None is git's "no", and no answer raises (`flows.ended`), also in the helpers of `commandline`."""

    def run(self, *args: str, ok: tuple = (0,)) -> bytes | None:
        p = ended(self.argv(*args), cwd=self.cwd, timeout=cl.GIT_TIMEOUT_S)
        return p.stdout[:cl.DIFF_LIMIT] if p.returncode in ok else None


class GitRefused(Exception):
    """git said no to a question that it has to answer."""


class GitHubDidNotAnswer(Exception):
    pass


class TooMuchToRead(Exception):
    pass


def _ask(g: Git, *args: str) -> str:
    out = g.run(*args)
    if out is None:
        raise GitRefused
    if len(out) >= cl.DIFF_LIMIT:
        raise TooMuchToRead
    return out.decode(errors="replace")


def _search(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


def _real(path: str) -> str:
    """The absolute path with the links of its folders followed, and not a link that it is itself."""
    path = os.path.abspath(path)
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def _under(patterns: list[str], path: str) -> bool:
    """Whether an absolute path is one of these paths (`*` matches inside one name), or lies below one."""
    parts = path.split("/")
    return any(len(want) <= len(parts) and all(map(fnmatch.fnmatchcase, parts, want))
               for want in (p.rstrip("/").split("/") for p in patterns))


class Commit:
    """What one `git commit` would record: `files` is path -> (whether it is new, whether the index holds its content)."""

    def __init__(self, g: Git, top: str, base: str, files: dict[str, tuple[bool, bool]], untracked: set[str]):
        self.g, self.top, self.base, self.files, self.untracked = g, top, base, files, untracked
        self._slug: str | None = None
        self.looks = 0

    @property
    def slug(self) -> str:
        if self._slug is None:
            said = Git(self.top, []).run("remote", "get-url", "origin")
            self._slug = github_remote.slug((said or b"").decode(errors="replace")) or ""
        return self._slug

    def allowed(self, path: str, settings: dict) -> bool:
        return _search(settings.get("allow", []), f"{self.slug}:{path}")

    def public(self, settings: dict) -> bool:
        if not self.slug:
            return False
        cache = os.path.expanduser(settings.get("visibility_cache") or public_voice.DEFAULT_CACHE)
        said = public_voice.visibility(self.slug, cache, HOUR_S)
        if said is None:
            raise GitHubDidNotAnswer
        return said == "PUBLIC"

    def not_merged_in(self, paths: list[str]) -> list[str]:
        """Without the files a merge in progress brings as the other branch has them."""
        cached = ["--cached"] if all(self.files[p][1] for p in paths) else []
        out = self.g.run("diff", "--name-only", "-z", *cached, "MERGE_HEAD") if paths else None
        if out is None:
            return paths
        differ = self.untracked | set(out.decode(errors="replace").split("\0"))
        return [p for p in paths if p in differ]

    def text(self, path: str) -> str:
        if self.files[path][1]:
            return _ask(self.g, "show", f":{path}")
        with open(os.path.join(self.top, path), encoding="utf-8", errors="replace") as f:
            return f.read(cl.READ_LIMIT)

    def rows(self) -> list[cl.Row]:
        """The lines it adds."""
        out = []
        for cached in (True, False):
            paths = {p for p, (_, index) in self.files.items() if index is cached} - self.untracked
            if paths:
                diff = _ask(self.g, "diff", *DIFF, *(["--cached"] if cached else []), self.base)
                out += [r for r in cl.added_lines(diff.encode(errors="replace")) if r[0] in paths]
        for path in sorted(self.untracked & set(self.files)):
            if not os.path.islink(os.path.join(self.top, path)):
                text = self.text(path)
                out += [] if "\0" in text else [(path, n, row) for n, row in enumerate(text.splitlines(), 1)]
        return out

    def is_program(self, path: str, patterns: list[str]) -> bool:
        full = os.path.join(self.top, path)
        if os.path.islink(full):
            return False
        if _search(patterns, path):
            return True
        self.looks += 1
        if self.looks > LOOKS:
            return False
        try:
            with open(full, "rb") as f:
                return f.read(4) in MAGIC
        except OSError:
            return False


class Tree:
    """One work tree while the line goes on: what the next commit would take, and which commit it comes after."""

    def __init__(self, g: Git, top: str):
        self.g, self.top, self.base = g, top, g.base()
        self.real = os.path.realpath(top)
        self.removed: list[str] = []               # what the line took out of the index, as absolute paths
        self.untracked: set[str] = set()
        self.made: list[Commit] = []
        self.unclear = False                       # a step left the files of the next commit unknown
        self.lost = False                          # and this one which commit it comes after
        self._files: dict[str, tuple[bool, bool]] | None = None

    @property
    def files(self) -> dict[str, tuple[bool, bool]]:
        if self._files is None:
            self._files = {p: (new, True) for p, new in self._status(self.g, "--cached", self.base)[0].items()
                           if not _under(self.removed, self.full(p))}
        return self._files

    def full(self, path: str) -> str:
        return os.path.join(self.real, path)

    def _status(self, g: Git, *args: str) -> tuple[dict[str, bool], list[str]]:
        """(the files a diff changes, and whether each is new; the files it deletes)."""
        words = _ask(g, "diff", "--name-status", "--no-renames", "-z", *args).split("\0")
        found = list(zip(words[::2], words[1::2]))
        return {p: s == "A" for s, p in found if s != "D"}, [p for s, p in found if s == "D"]

    def amend(self, base: str) -> None:
        """The next commit replaces the last one, so it comes after `base`. The index stays as it is."""
        untracked = {p: self.files[p] for p in self.untracked if p in self.files}
        held = [p for p, (_, index) in self.files.items() if not index and p not in untracked]
        self.base, self._files = base, None
        if held:
            now = self._status(Git(self.top, self.g.globals), base, "--", *held)[0]
            for p in held:
                self.files.pop(p, None)
            self.files.update({p: (new, False) for p, new in now.items()})
        self.files.update(untracked)

    def take(self, g: Git, specs: list[str], gone: list[str], others: bool, force: bool = False) -> None:
        """What `git add` of these pathspecs stages (all tracked files for none of them). `gone` was deleted on the line."""
        changed, deleted = self._status(g, self.base, *(["--", *specs] if specs else []))
        # a name with a slash at its end is a repository inside this one, and git records only which commit it is at
        new = [p for p in cl.untracked_files(g, specs, force) if not p.endswith("/")] if others else []
        self.untracked.update(new)
        for p, is_new in {**changed, **dict.fromkeys(new, True)}.items():
            self.files[p] = (is_new, False)
        plain = [s.removeprefix(":(literal)") for s in specs]
        named = [self.real] if not specs or ":/" in specs else [_real(os.path.join(g.cwd, s)) for s in plain]
        missing = [p for p in self.files if gone and _under(gone, self.full(p)) or not os.path.lexists(self.full(p))]
        for p in [*deleted, *(p for p in missing if _under(named, self.full(p)))]:
            self.files.pop(p, None)
            self.removed.append(self.full(p))

    def drop(self, paths: list[str]) -> None:
        for p in [p for p in self.files if _under(paths, self.full(p))]:
            del self.files[p]

    def commit(self, g: Git, plan: dict, names: dict, gone: list[str], amend: bool) -> Commit:
        if self.unclear or self.lost:
            self.lost = self.lost or amend
            return Commit(g, self.top, self.base, {}, set())
        if amend and not self.made and g.run("rev-parse", "--verify", "--quiet", "HEAD^2") is None:
            parent = g.run("rev-parse", "--verify", "--quiet", f"{self.base}^")
            self.amend(parent.decode().strip() if parent else _ask(g, "hash-object", "-t", "tree", os.devnull).strip())
        named = [cl.expand(p, names) for p in plan["paths"]]
        if named and not plan["include"]:
            files = {p: (new, False) for p, new in self._status(g, self.base, "--", *named)[0].items()}
            self.drop([self.full(p) for p in files])
        else:
            if plan["all"] or named:
                self.take(g, named, gone, others=False)
            files, self._files = self.files, {}
        self.made.append(Commit(g, self.top, self.base, files, set(self.untracked)))
        return self.made[-1]


def _matched(pattern: str, here: str) -> list[str]:
    """What the shell's pattern names in the folder `here`, written as the pattern is (glob's root_dir needs 3.10)."""
    if os.path.isabs(pattern):
        return glob.glob(pattern, recursive=True)
    base = os.path.join(here, "")
    # `**` also gives the folder itself, as an empty name, which git would read as the whole folder
    return [p[len(base):] for p in glob.glob(glob.escape(base) + pattern, recursive=True) if p != base]


def _for_git(word: str, here: str, command: str) -> bool:
    """Whether git gets this word as a pattern: one in quotes, or one that names nothing for the shell."""
    return bool(re.search(r"[*?\[]", word)) and (f"'{word}'" in command or f'"{word}"' in command or not _matched(word, here))


def _specs(words: list[str], names: dict, here: str, command: str) -> list[str]:
    """The pathspecs as git gets them: a pattern outside quotes is the shell's, which gives git the names it matches."""
    out = []
    for word in (cl.expand(w, names) for w in words):
        shells = re.search(r"[*?\[]", word) and not word.startswith(":") and f"'{word}'" not in command and f'"{word}"' not in command
        out += [f":(literal){p}" for p in _matched(word, here)] if shells else []
        out += [] if shells and out else [word]
    return out


class Line:
    """The steps of a shell line in order, and of the lines that a shell on it is given (`bash -c "..."`)."""

    def __init__(self) -> None:
        self.trees: dict[str, Tree] = {}
        self.new: dict[str, tempfile.TemporaryDirectory] = {}     # a repository the line creates, and a stand-in for it
        self.gone: list[str] = []

    def tree(self, inv: dict) -> tuple[Git, Tree] | None:
        """git in the folder of this command and its work tree. None for a folder that is not there
        yet, that nobody may enter, or in none."""
        d = os.path.abspath(inv["dir"])
        if not os.path.isdir(d) or not os.access(d, os.X_OK):
            return None
        while d not in self.new and not os.path.exists(os.path.join(d, ".git")):
            if d == os.path.dirname(d):
                return None
            d = os.path.dirname(d)
        given = ["--git-dir", self.new[d].name, "--work-tree", d] if d in self.new else inv["globals"]
        g = Git(inv["dir"], given)
        if d not in self.trees:
            self.trees[d] = Tree(g, d)
        return g, self.trees[d]

    def init(self, inv: dict) -> None:
        named = [a for a in inv["args"] if not a.startswith("-")]
        d = os.path.abspath(os.path.join(inv["dir"], *named[-1:]))
        if os.path.isdir(d) and not os.path.exists(os.path.join(d, ".git")):
            self.new[d] = tempfile.TemporaryDirectory()
            _ask(Git(d, []), "init", "-q", "--bare", self.new[d].name)

    def acts(self, command: str, cwd: str, depth: int = 2) -> Iterator[tuple[Commit | dict, Tree]]:
        """Each commit, and each push as `push_plans` gives it, with its work tree at that moment."""
        for cmd, here in cl.steps(command, cwd):
            words, names = cmd["words"], cmd["names"]
            program = os.path.basename(words[0])
            if program in ("rm", "trash", "mv"):
                plain = [cl.expand(w, names) for w in words[1:] if not w.startswith("-")]
                self.gone += [_real(os.path.join(here, w)) for w in (plain[:-1] if program == "mv" else plain)]
            inv = cl.parse_git(words[1:], here, names) if program == "git" else None
            if inv is None:
                inner = cl.inner_line(cmd) if depth and program != "git" else None
                if inner:
                    yield from self.acts(inner, here, depth - 1)
                continue
            if inv["sub"] == "init":
                self.init(inv)
            if inv["sub"] not in (*STEPS, "commit", "push"):
                continue
            found = self.tree(inv)
            if found is None:
                continue
            g, tree = found
            if inv["sub"] == "commit":
                plan = cl.commit_plan(inv)
                if plan is not None:
                    yield tree.commit(g, plan, names, self.gone, "--amend" in inv["args"]), tree
            elif inv["sub"] == "push":
                for plan in cl.push_plans(shlex.join(["git", "-C", inv["dir"], *inv["globals"], "push", *inv["args"]]), here):
                    yield {**plan, "git": Git(plan["git"].cwd, plan["git"].globals)}, tree
            else:
                self.step(inv, g, tree, names, command)

    def step(self, inv: dict, g: Git, tree: Tree, names: dict, command: str) -> None:
        """One git command that changes what the next commit takes."""
        sub, args = inv["sub"], inv["args"]
        plain = [cl.expand(a, names) for a in args if not a.startswith("-")]
        if sub in ("rm", "restore", "reset"):                 # the shell's own patterns, as the names it gives git
            plain = [p for a in plain for p in ([a] if not re.search(r"[*?\[]", a) or _for_git(a, inv["dir"], command)
                                                else _matched(a, inv["dir"]))]
        full = [_real(os.path.join(inv["dir"], a)) for a in plain]
        if sub in ("add", "stage"):
            plan = cl.add_plan({**inv, "sub": "add"})
            if plan is None:
                return
            specs = _specs(plan["paths"], names, inv["dir"], command) or ([":/"] if plan["sweeping"] else [])
            update = any(a == "--update" or re.fullmatch(r"-[a-zA-Z]*u[a-zA-Z]*", a) for a in args)
            if specs:
                tree.take(g, specs, self.gone, others=not update, force=plan["force"])
        elif sub in ("checkout", "switch"):
            made = {"-b", "-B", "-c", "-C"} & set(args)
            start = plain[1:] if made else plain
            if "--" in args or len(start) > 1 or start and os.path.lexists(full[-1]):
                tree.unclear = True                           # files as another commit or the index has them
            elif start and start != ["HEAD"] or "--orphan" in args or not plain:
                now = self.commit_of(g, "HEAD")
                tree.lost = tree.lost or not start or now is None or self.commit_of(g, start[0]) != now
        elif sub in ("rm", "restore", "reset"):
            tree.unclear = tree.unclear or any("$" in a or "`" in a or a.startswith(":") for a in plain)
            # a pattern of git's own crosses folders, so which files it names is not known here
            tree.unclear = tree.unclear or any(_for_git(a, inv["dir"], command) for a in plain)
            if sub == "rm":
                tree.drop(full)
                tree.removed += full
            elif sub == "restore":
                if any(re.match(r"-[a-zA-Z]*[sWp]|--(source|worktree|patch)", a) for a in args) or not {"--staged", "-S"} & set(args):
                    tree.unclear = True
                tree.drop(full)
            else:
                self.reset(tree, args, plain, full)
        else:
            tree.unclear = True

    @staticmethod
    def reset(tree: Tree, args: list[str], plain: list[str], full: list[str]) -> None:
        """`git reset` of the whole index or of files in it. With another commit than HEAD the base is not known."""
        before = [a for a in (args[:args.index("--")] if "--" in args else args) if not a.startswith("-")]
        if before[:1] == ["HEAD"]:
            plain, full = plain[1:], full[1:]
        elif before and ("--" in args or not os.path.lexists(full[0])):
            tree.lost = True
        if {"--hard", "--merge", "--keep", "-p", "--patch"} & set(args):
            tree.lost = True
        elif plain:
            tree.drop(full)
        elif "--soft" not in args:
            tree.files.clear()

    @staticmethod
    def commit_of(g: Git, name: str) -> str | None:
        out = g.run("rev-parse", "--verify", "--quiet", "--end-of-options", name + "^{commit}")
        return out.decode().strip() if out else None


def commits(command: str, cwd: str) -> Iterator[Commit]:
    """Each commit of the line."""
    if re.search(r"\bgit\b.*\bcommit\b", command, re.S):
        for act, _ in Line().acts(command, cwd):
            if isinstance(act, Commit):
                yield act


def _said(paths: list[str]) -> str:
    return ", ".join(paths[:NAMED]) + (f" and {len(paths) - NAMED} more" if len(paths) > NAMED else "")


def _answer(seen: bool, faults: list[str]) -> Hold | Pass | None:
    return Hold(" ".join(faults)) if faults else Pass() if seen else None


def file_kinds(made: Commit, settings: dict) -> tuple[list[str], list[str]]:
    """(the new programs and archives, the files that do not belong in a public repository)."""
    new = [p for p, (is_new, _) in made.files.items() if is_new]
    programs = [p for p in new if made.is_program(p, settings.get("programs", PROGRAMS))]
    private = [p for p in new if _search([*settings.get("instructions", INSTRUCTIONS), *settings.get("scratch", SCRATCH)], p)]
    return programs, private


def repo_files(call: Call) -> Hold | Pass | None:
    seen, faults = False, []
    for made in commits(call.command, call.cwd):
        seen = True
        programs, private = ([p for p in made.not_merged_in(found) if not made.allowed(p, call.settings)]
                             for found in file_kinds(made, call.settings))
        if programs:
            faults.append(f"this commit would add a program or an archive ({_said(programs)}). Leave it out, or build or "
                          "download it where it is used.")
        if private and made.public(call.settings):
            faults.append(f"{made.slug} is public, and this commit would add agent instructions or scratch notes "
                          f"({_said(private)}). Unstage them (`git restore --staged FILE`) and keep them on this machine.")
    if faults:
        faults.append("When such a file belongs there, the person can add it to `allow` in the settings of this check.")
    return _answer(seen, faults)


_COMMIT = re.compile(r"^\x01([0-9a-f]{7,40})$", re.M)


def _unpushed(plan: dict, tree: Tree) -> Iterator[tuple[str, list[cl.Row]]]:
    """(commit, the lines it adds) of every commit that the push brings and no remote has yet. A ref that names the
    present commit, or nothing yet, is the branch as the line leaves it."""
    g = plan["git"]
    now, base = Line.commit_of(g, "HEAD"), Line.commit_of(g, tree.base)
    refs = []
    for ref in plan["refs"]:
        sha = ref if ref.startswith("--") else Line.commit_of(g, ref)
        refs.append(base if sha in (None, now) else sha)
    refs = [r for r in refs if r]
    if not refs:
        return
    parts = _COMMIT.split(_ask(g, "log", "-p", *DIFF, "--format=%x01%h", *refs, "--not", "--remotes"))
    for sha, diff in zip(parts[1::2], parts[2::2]):
        yield sha, cl.added_lines(diff.encode(errors="replace"))


def push_shapes(call: Call) -> Hold | Pass | None:
    if not call.settings.get("shapes") or not re.search(r"\bgit\b.*\bpush\b", call.command, re.S):
        return None
    seen, shapes, found = False, None, []
    wanted = call.settings.get("repositories")
    for act, tree in Line().acts(call.command, call.cwd):
        if isinstance(act, Commit) or wanted and not _search(wanted, github_remote.slug(cl.push_url(act)) or ""):
            continue
        seen = True
        if tree.lost:
            continue
        shapes = shapes or secret_shapes.load(Path(call.settings["shapes"]).expanduser())
        # a commit earlier on the same line is not made yet, so what it would record is read too
        for sha, rows in [*_unpushed(act, tree), *(("this commit", made.rows()) for made in tree.made)]:
            found += [(sha, m) for m in secret_shapes.matches(rows, shapes)]
    places = list(dict.fromkeys(f"{sha} {m['file']}:{m['line']} ({m['shape']['name']}, {m['shape'].get('fix', 'build it at runtime')})"
                                for sha, m in found))
    return _answer(seen, ["lines of this push look like a secret to the scanner, which reads every commit: "
                          f"{_said(places)}. Change the commit that added them, since a later commit that removes them "
                          "does not help."] if places else [])


def _blocks(lines: list[str], key: str, depth: int | None = None) -> list[str]:
    """The value of each YAML `key` and the deeper lines under it, at any depth or only at `depth`."""
    out = []
    for i, line in enumerate(lines):
        m = re.match(rf"( *)[\"']?{key}[\"']?\s*:(.*)", line)
        if not m or depth is not None and len(m[1]) != depth:
            continue
        body = [m[2]]
        for after in lines[i + 1:]:
            indent = len(after) - len(after.lstrip())
            if indent < len(m[1]) or indent == len(m[1]) and not after.lstrip().startswith("- "):
                break
            body.append(after)
        out.append("\n".join(body))
    return out


def jobs(text: str) -> Iterator[tuple[str, str, str]]:
    """(what the job runs on, its matrix, all its lines) of each job of a workflow, without comments and empty lines."""
    lines = [x for x in (re.sub(r"(^|\s)#.*", "", row).rstrip() for row in text.removeprefix("\ufeff").splitlines()) if x]
    for body in _blocks(lines, "jobs", 0):
        rows = body.split("\n")[1:]
        depth = min((len(r) - len(r.lstrip()) for r in rows), default=0)
        for job in re.split(rf"(?m)^ {{{depth}}}(?=\S)", "\n".join(rows))[1:]:
            own = job.split("\n")[1:]
            inside = min((len(r) - len(r.lstrip()) for r in own), default=0)
            matrix = "\n".join(_blocks(own, "matrix"))
            runs_on = "\n".join(_blocks(own, "runs-on", inside))
            yield runs_on + ("\n" + matrix if "matrix." in runs_on else ""), matrix, "\n".join(own)


def python_versions(matrix: str) -> set[str]:
    """The Python versions a matrix names. One that is worked out while it runs counts as two."""
    found: set[str] = set()
    for value in PYTHON_KEY.findall(matrix):
        found |= {"?", "??"} if "${{" in value else set(re.findall(r"[\w.-]*\w[\w.-]*", value))
    return found


def workflow_faults(text: str, public, settings: dict) -> list[str]:
    """What is wrong in one workflow. `public()` is asked only when the answer depends on it."""
    faults = []
    for runs_on, matrix, body in jobs(text):
        sure = _search(settings.get("runners", ["self-hosted"]), runs_on)
        if not sure and not _search(settings.get("private_runners", []), runs_on):
            continue
        wrong = []
        if len(python_versions(matrix)) > 1:
            wrong.append("a self-hosted runner gets a Python matrix, which installs each version on that machine. Test one "
                         "version there, or use a hosted runner.")
        if LOW_IO.search(body):
            wrong.append("a job on a self-hosted runner gets low-priority I/O, and then waits for its own memory pages. Use "
                         "`nice -n 10` with normal I/O.")
        if sure and public():
            wrong.insert(0, "a public repository would run on a self-hosted runner, where a stranger's pull request runs its "
                            "code. Use a hosted runner such as ubuntu-latest.")
        if sure or wrong and not public():
            faults += wrong
    return list(dict.fromkeys(faults))


def workflow_files(call: Call) -> Hold | Pass | None:
    seen, faults = False, []
    for made in commits(call.command, call.cwd):
        paths = [p for p in made.files if WORKFLOW.match(p)]
        seen = seen or bool(paths)
        for path in made.not_merged_in(paths):
            if not made.allowed(path, call.settings):
                faults += [f"{path}: {f}" for f in workflow_faults(made.text(path), lambda: made.public(call.settings), call.settings)]
    return _answer(seen, faults)
