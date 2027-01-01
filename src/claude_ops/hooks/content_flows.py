"""Flows (see `claude_ops.hooks.flows`) that look at what a `git commit` would record and a `git push` would publish.

- `repo_files`, at a commit: agent instructions, memory files and scratch notes that would enter a public repository,
  and new programs and archives in any repository.
- `push_shapes`, at a push: added lines with the shape of a secret that a scanner flagged before, in every commit no
  remote has yet, because a scanner reads each commit and not their sum (`claude_ops.secret_shapes`).
- `workflow_files`, at a commit of a file under `.github/workflows`: a self-hosted runner in a public repository, and
  on a self-hosted runner a Python matrix or low-priority I/O.

    "repo-files": {"function": "claude_ops.hooks.content_flows:repo_files", "tools": "Bash", "seconds": 3,
                   "broken": "holds", "settings": {"allow": ["^jane/agent-tools:", ":gradle/wrapper/gradle-wrapper\\\\.jar$"]}},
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

When git or GitHub does not answer, the flow raises and the frame does what its `broken` says. Commits that a script
makes are not seen here, and a push still reads their lines.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

from claude_ops import github_remote, secret_shapes
from claude_ops.hooks import commandline as cl
from claude_ops.hooks import public_voice
from claude_ops.hooks.flows import Call, Hold, Pass

INSTRUCTIONS = [r"(^|/)(CLAUDE|AGENTS|GEMINI|MEMORY|SKILL)(\.local)?\.md$", r"(^|/)\.claude/", r"(^|/)memory/[^/]+\.md$"]
SCRATCH = [r"(?i)(^|/)([^/]*[-_ ])?(scratch|notes?|plan|todo|findings|handover)\.md$"]
PROGRAMS = [r"(?i)\.(jar|war|class|exe|dll|so|dylib|msi|dmg|pkg|deb|rpm|apk|aab|ipa|whl|pyc"
            r"|zip|tar|tgz|gz|bz2|xz|zst|7z|rar)$"]
#: how the content of a program begins, whatever its name says (ELF, Windows, Java and the Mac's forms)
MAGIC = (b"\x7fELF", b"MZ\x90\x00", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe")
WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
PYTHON_KEY = re.compile(r"(?mi)(?:^|[\s{,\"'])python[\w-]*[\"']?\s*:")
LOW_IO = re.compile(r"\btaskpolicy\b[^\n]*\s(?:-b\b|-[dg]\s*(?:throttle|utility|passive)|-c\s*(?:background|maintenance|utility))"
                    r"|\bionice\b[^\n]*\s(?:-c\s*|--class[ =])(?:3|idle)|\bLowPriority(?:Background)?IO\b"
                    r"|\bProcessType\b\W+(?:string\W+)?Background")
HOUR_S = 3600
NAMED = 4


class GitDidNotAnswer(Exception):
    pass


class GitHubDidNotAnswer(Exception):
    pass


def _ask(g: cl.Git, *args: str) -> str:
    out = g.run(*args)
    if out is None:
        raise GitDidNotAnswer
    return out.decode(errors="replace")


def _top(folder: str) -> str | None:
    """The work tree that holds `folder`, found without git. None for a folder that is not there yet."""
    d = os.path.abspath(folder)
    while os.path.isdir(d):
        if os.path.exists(os.path.join(d, ".git")):
            return d
        if d == os.path.dirname(d):
            break
        d = os.path.dirname(d)
    return None


def _lines(command: str, cwd: str, depth: int = 2) -> Iterator[tuple[str, str]]:
    """The line and the lines that a shell on it is given (`bash -c "..."`), each with its folder."""
    yield command, cwd
    if depth:
        for cmd, here in cl.steps(command, cwd):
            inner = cl.inner_line(cmd)
            if inner:
                yield from _lines(inner, here, depth - 1)


def _search(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


class Commit:
    """What one `git commit` would record: `files` is path -> (whether it is new, whether the index holds its content)."""

    def __init__(self, g: cl.Git, top: str):
        self.g, self.top, self.files = g, top, {}
        self.untracked: set[str] = set()
        self._slug: str | None = None

    def take(self, g: cl.Git, *args: str, index: bool = False) -> None:
        words = _ask(g, "diff", "--name-status", "--no-renames", "--diff-filter=d", "-z", *args).split("\0")
        for status, path in zip(words[::2], words[1::2]):
            self.files[path] = (status == "A", index)

    @property
    def slug(self) -> str:
        if self._slug is None:
            self._slug = github_remote.of_folder(self.top) or ""
        return self._slug

    def allowed(self, path: str, settings: dict) -> bool:
        return _search(settings.get("allow", []), f"{self.slug}:{path}")

    def public(self, settings: dict) -> bool:
        if not self.slug:
            return False
        said = public_voice.visibility(self.slug, os.path.expanduser(settings.get("visibility_cache") or public_voice.DEFAULT_CACHE), HOUR_S)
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

    def is_program(self, path: str, patterns: list[str]) -> bool:
        if _search(patterns, path):
            return True
        try:
            with open(os.path.join(self.top, path), "rb") as f:
                return f.read(4) in MAGIC
        except OSError:
            return False


def commits(command: str, cwd: str) -> Iterator[Commit]:
    """Each commit of the line, with the files it and the `git add` before it name."""
    if not re.search(r"\bgit\b.*\bcommit\b", command, re.S):
        return
    for line, here in _lines(command, cwd):
        invs = cl.git_invocations(line, here)
        for at, inv in enumerate(invs):
            plan, top = cl.commit_plan(inv), _top(inv["dir"])
            if plan is None or top is None:
                continue
            g = cl.Git(inv["dir"], inv["globals"])
            made = Commit(g, top)
            if not plan["paths"] or plan["include"]:
                made.take(g, "--cached", index=True)
            if plan["all"]:
                made.take(g, g.base())
            if plan["paths"]:
                made.take(g, g.base(), "--", *(cl.expand(p, inv["names"]) for p in plan["paths"]))
            for before in invs[:at]:
                add = cl.add_plan(before)
                if add is None or _top(before["dir"]) != top:
                    continue
                specs = [":/"] if add["sweeping"] else [cl.expand(p, before["names"]) for p in add["paths"]]
                if specs:
                    ga = cl.Git(before["dir"], before["globals"])
                    made.take(ga, ga.base(), "--", *specs)
                    found = cl.untracked_files(ga, specs, add["force"])
                    made.untracked.update(found)
                    made.files.update({p: (True, False) for p in found})
            yield made


def _said(paths: list[str]) -> str:
    return ", ".join(paths[:NAMED]) + (f" and {len(paths) - NAMED} more" if len(paths) > NAMED else "")


def _answer(seen: bool, faults: list[str]) -> Hold | Pass | None:
    return Hold(" ".join(faults)) if faults else Pass() if seen else None


def file_kinds(made: Commit, settings: dict) -> tuple[list[str], list[str]]:
    """(the new programs and archives, the files that do not belong in a public repository)."""
    new = [p for p, (is_new, _) in made.files.items() if is_new]
    programs = [p for p in new if made.is_program(p, settings.get("programs", PROGRAMS))]
    private = [p for p in made.files if _search(settings.get("instructions", INSTRUCTIONS), p)]
    private += [p for p in new if p not in private and _search(settings.get("scratch", SCRATCH), p)]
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
            faults.append(f"{made.slug} is public, and this commit would record agent instructions or scratch notes "
                          f"({_said(private)}). Unstage them (`git restore --staged FILE`) and keep them on this machine.")
    if faults:
        faults.append("When such a file belongs there, the person can add it to `allow` in the settings of this check.")
    return _answer(seen, faults)


_COMMIT = re.compile(r"^\x01([0-9a-f]{7,40})$", re.M)


def _unpushed(plan: dict) -> Iterator[tuple[str, list[cl.Row]]]:
    """(commit, the lines it adds) of every commit that the push brings and no remote has yet."""
    log = _ask(plan["git"], "log", "-p", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "-U0", "--format=%x01%h",
               "--src-prefix=a/", "--dst-prefix=b/", *plan["refs"], "--not", "--remotes")
    parts = _COMMIT.split(log)
    for sha, diff in zip(parts[1::2], parts[2::2]):
        yield sha, cl.added_lines(diff.encode(errors="replace"))


def push_shapes(call: Call) -> Hold | Pass | None:
    if not call.settings.get("shapes") or not re.search(r"\bgit\b.*\bpush\b", call.command, re.S):
        return None
    seen, found = False, []
    wanted = call.settings.get("repositories")
    for line, here in _lines(call.command, call.cwd):
        for plan in cl.push_plans(line, here):
            if _top(plan["git"].cwd) is None:
                continue
            if wanted and not _search(wanted, github_remote.slug(cl.push_url(plan)) or ""):
                continue
            shapes = secret_shapes.load(Path(call.settings["shapes"]).expanduser()) if not seen else shapes
            seen = True
            # a commit earlier on the same line is not made yet, so what it would record is read too
            for sha, rows in [*_unpushed(plan), ("this commit", cl.commit_lines(line, here))]:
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
    lines = [x for x in (re.sub(r"(^|\s)#.*", "", row).rstrip() for row in text.splitlines()) if x]
    for body in _blocks(lines, "jobs", 0):
        rows = body.split("\n")[1:]
        depth = min((len(r) - len(r.lstrip()) for r in rows), default=0)
        for job in re.split(rf"(?m)^ {{{depth}}}(?=\S)", "\n".join(rows))[1:]:
            own = job.split("\n")[1:]
            inside = min((len(r) - len(r.lstrip()) for r in own), default=0)
            matrix = "\n".join(_blocks(own, "matrix"))
            runs_on = "\n".join(_blocks(own, "runs-on", inside))
            yield runs_on + ("\n" + matrix if "matrix." in runs_on else ""), matrix, "\n".join(own)


def workflow_faults(text: str, public, settings: dict) -> list[str]:
    """What is wrong in one workflow. `public()` is asked only when the answer depends on it."""
    faults = []
    for runs_on, matrix, body in jobs(text):
        sure = _search(settings.get("runners", ["self-hosted"]), runs_on)
        if not sure and not _search(settings.get("private_runners", []), runs_on):
            continue
        wrong = []
        if PYTHON_KEY.search(matrix):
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
