"""removed-work — recent commits whose lines a change would mostly take away, for a reviewer to look at.

A change that was built from an older copy of a file removes whatever was added to that file since. When
the newer work came with its own test and the test is removed too, every remaining test passes, so no
test run can see the loss. A person reading the change can, once told where to look. This reads git and
names the place.

For a base and a head it takes the lines the change removes from each file (against the merge base of the
two) and asks `git blame` which commit wrote each one. It names a commit when all of this holds:

- the commit is at most DAYS days older than the base (by committer time, 14 unless given),
- in one file the change removes at least MIN_LINES of that commit's lines (8 unless given),
- and those are at least MIN_SHARE of the lines of that commit which were still in the file at the base
  (a half unless given).

A line counts as removed only when its text does not come back in the same file, so a block that is moved,
indented again or kept inside a larger rewrite is not counted, and neither is a file that is only renamed.
Empty lines are nobody's work. Older code may be rewritten freely: a rewrite removes old lines on purpose.

    claude-ops removed-work origin/main                       # the branch checked out here, against main
    claude-ops removed-work origin/main topic --repo ~/src/app --days 30 --path src --json

It reports and never refuses. The exit status is 0 whatever it finds and 2 for wrong usage only, so it can
sit beside a review without stopping anything. What it could not read is printed as `unknown` and is never
taken for "nothing found": a folder that is no git repository, a base or head git cannot read, a file
whose blame did not answer in time, and every file left once the whole reading has used its time
(`--budget`, 20 seconds unless given). A binary file has no lines and is not read.

A shallow clone holds only the last commits, and git gives every older line to the commit where the history
is cut. Such lines are nobody's here. When a file loses MIN_LINES of them and the cut lies within the days
read, it is printed as `unknown`, because the commit that wrote them may be a recent one.

In Python, `removed_work(base, head, repo=...)` returns a `Reading` with `found`, `unknown`,
`files_changed` and `files_read`, and `judge`, `removed_lines` and `blamed` are the parts that need no git.
A reading costs three git processes, one more when any file loses enough lines to matter, and two for each
such file.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from .worktree import GIT

Env = Optional[Mapping[str, str]]

DAYS, MIN_LINES, MIN_SHARE = 14, 8, 0.5
#: seconds the whole reading may take, and seconds one git call may take
BUDGET_S, CALL_S = 20.0, 10.0

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BLAME_LINE = re.compile(r"^([0-9a-f]{40,64}) \d+ (\d+)(?: \d+)?$")


# ---------------------------------------------------------------------------------------------------------
# the parts that need no git


def removed_lines(diff: str) -> tuple[list[int], Counter]:
    """What one file's `git diff -U0` takes away and brings: the line numbers it removes, counted in the
    file as it was at the base, and the texts of the lines it adds (stripped), each with how often.

    A hunk's lines are taken by the counts in its own header, so a removed line that itself starts with
    `-- ` or `@@` is read as the line it is and never as a header."""
    removed: list[int] = []
    added: Counter = Counter()
    lines = diff.split("\n")
    i = 0
    while i < len(lines):
        m = _HUNK.match(lines[i])
        i += 1
        if not m:
            continue
        start = int(m[1])
        old = 1 if m[2] is None else int(m[2])
        new = 1 if m[4] is None else int(m[4])
        removed.extend(range(start, start + old))
        while (old or new) and i < len(lines):
            line = lines[i]
            if line.startswith("\\"):          # "\ No newline at end of file"
                i += 1
            elif old and line.startswith("-"):
                old -= 1
                i += 1
            elif new and line.startswith("+"):
                new -= 1
                added[line[1:].strip()] += 1
                i += 1
            else:                              # not this hunk's line: the diff is not what the header said
                break
    return removed, added


@dataclass
class Blame:
    """One file's `git blame --porcelain`, by line number in the file as it was at the base."""
    who: dict = field(default_factory=dict)        # line number -> the commit that wrote it
    text: dict = field(default_factory=dict)       # line number -> the line, stripped
    when: dict = field(default_factory=dict)       # commit -> its committer time, in seconds
    subject: dict = field(default_factory=dict)    # commit -> its subject line
    boundary: set = field(default_factory=set)     # commits the blame stopped at: they hold older lines too


def blamed(porcelain: str) -> Blame:
    """Read `git blame --porcelain` output. A commit's own facts are printed once, at its first line."""
    b = Blame()
    commit, at = "", 0
    for line in porcelain.split("\n"):
        if line.startswith("\t"):
            b.text[at] = line[1:].strip()
            continue
        m = _BLAME_LINE.match(line)
        if m:
            commit, at = m[1], int(m[2])
            b.who[at] = commit
        elif line.startswith("committer-time "):
            b.when[commit] = int(line.split()[1])
        elif line.startswith("summary "):
            b.subject[commit] = line[len("summary "):]
        elif line == "boundary":
            b.boundary.add(commit)
    return b


def lost(removed: Sequence[int], added: Counter, blame: Blame) -> Counter:
    """How many lines of each commit one file loses. A line whose text comes back in the file is not lost."""
    back, gone = Counter(added), Counter()
    for at in removed:
        text, commit = blame.text.get(at), blame.who.get(at)
        if not text or commit is None:
            continue
        if back[text] > 0:                     # moved or kept
            back[text] -= 1
            continue
        gone[commit] += 1
    return gone


def judge(removed: Sequence[int], added: Counter, blame: Blame, *, since: int,
          min_lines: int = MIN_LINES, min_share: float = MIN_SHARE) -> list[tuple[str, int, int]]:
    """The commits one file loses most of to a change: [(commit, its lines the change takes away, its lines
    that were in the file at the base)], the largest loss first.

    `removed` and `added` are `removed_lines` of the file's diff, `blame` is the file at the base, and
    `since` is the committer time before which a commit is old code."""
    alive = Counter(c for at, c in blame.who.items() if blame.text.get(at))
    out = []
    for commit, n in lost(removed, added, blame).items():
        if commit in blame.boundary or blame.when.get(commit, 0) < since:
            continue
        if n >= min_lines and n >= min_share * alive[commit]:
            out.append((commit, n, alive[commit]))
    return sorted(out, key=lambda x: (-x[1], x[0]))


def changed_files(numstat: str) -> list[tuple[str, str, Optional[int]]]:
    """`git diff --numstat -z -M` as [(path at the base, path at the head, lines removed)], with None for
    a binary file. A renamed file is one entry with both of its paths."""
    out = []
    parts = numstat.split("\0")
    i = 0
    while i < len(parts):
        record = parts[i]
        i += 1
        if not record:
            continue
        _added, gone, name = record.split("\t", 2)
        if name == "":                         # a rename: the two paths follow, each ended by a NUL
            old, new = parts[i], parts[i + 1]
            i += 2
        else:
            old = new = name
        out.append((old, new, None if gone == "-" else int(gone)))
    return out


# ---------------------------------------------------------------------------------------------------------
# the reading


@dataclass
class Removed:
    """One recent commit a change would mostly take away."""
    commit: str
    subject: str
    committed_at: int          # committer time, seconds
    age_days: float            # how much older than the base it is
    removed: int               # over the files below
    alive: int                 # its lines in those files at the base
    files: list = field(default_factory=list)      # [{"file", "removed", "alive"}]


@dataclass
class Reading:
    base: Optional[str] = None                     # the base's commit: the days are counted back from its time
    merge_base: Optional[str] = None               # where the change left the base: its lines are read from here
    head: Optional[str] = None
    days: int = DAYS
    min_lines: int = MIN_LINES
    min_share: float = MIN_SHARE
    found: list = field(default_factory=list)      # [Removed]
    unknown: list = field(default_factory=list)    # what could not be read, each with why
    files_changed: int = 0                         # the files the change touches
    files_read: int = 0                            # those that lose `min_lines` lines or more, and were read (one read in part too)
    readable: bool = True                          # False when nothing at all could be read

    def as_dict(self) -> dict:
        return asdict(self)


def _git(repo: Path, *args: str, timeout: float, env: Env, names: bool = False) -> tuple[Optional[str], str]:
    """(what git printed, "") or (None, why not). `names` keeps a path's odd bytes so it can be given back."""
    try:
        r = subprocess.run([GIT, "-C", str(repo), *args], capture_output=True, text=True, env=env,
                           timeout=max(timeout, 0.1), errors="surrogateescape" if names else "replace")
    except subprocess.TimeoutExpired:
        command = next(a for a, before in zip(args, ("", *args)) if before != "-c" and not a.startswith("-"))
        return None, f"git {command} did not answer within {timeout:.3g} s"
    except OSError as e:
        return None, f"git could not be started ({type(e).__name__})"
    if r.returncode != 0:
        why = (r.stderr.strip().splitlines() or ["no reason given"])[0]
        return None, f"git said: {why[:160]}"
    return r.stdout, ""


def _cut(repo: Path, *, timeout: float, env: Env) -> tuple[Optional[set], str]:
    """The commits where a shallow clone's history is cut, none for a whole one: git keeps their names in a file."""
    at, why = _git(repo, "rev-parse", "--git-path", "shallow", timeout=timeout, env=env, names=True)
    if at is None:
        return None, why
    try:
        return set((repo / at.rstrip("\n")).read_text().split()), ""
    except FileNotFoundError:
        return set(), ""
    except OSError as e:
        return None, f"{type(e).__name__}"


def removed_work(base: str, head: str = "HEAD", *, repo: str | Path = ".", days: int = DAYS,
                 min_lines: int = MIN_LINES, min_share: float = MIN_SHARE, paths: Sequence[str] = (),
                 budget_s: float = BUDGET_S, call_s: float = CALL_S, env: Env = None,
                 clock: Callable[[], float] = time.monotonic) -> Reading:
    """Read which recent commits the change from `base` to `head` would mostly remove. See the module's text.

    `paths` limits the reading to those files or folders, `env` is the environment of every git call, and
    the reading stops after `budget_s` seconds, naming every file it did not reach as unknown."""
    repo = Path(repo).expanduser()
    out = Reading(days=days, min_lines=min_lines, min_share=min_share)
    began = clock()

    def left() -> float:
        return budget_s - (clock() - began)

    def cannot(why: str) -> Reading:
        out.readable = False
        out.unknown.append(why)
        return out

    if not repo.is_dir():
        return cannot(f"{repo} is not a folder")
    for ref in (base, head):
        if not ref or ref.startswith("-"):         # git would read it as an option, never as a commit
            return cannot(f"{ref!r} is not the name of a commit")
    # one call reads both commits and the base's time. Git prints a commit once when both names mean it
    both, why = _git(repo, "log", "--no-walk=unsorted", "--no-show-signature", "--format=%H %ct",
                     f"{base}^{{commit}}", f"{head}^{{commit}}", "--", timeout=call_s, env=env)
    rows = [line.split() for line in (both or "").splitlines() if line.strip()]
    if len(rows) == 1:
        rows = rows * 2
    if both is None or len(rows) != 2 or not all(len(row) == 2 and row[1].isdigit() for row in rows):
        if "not a git repository" in why:
            return cannot(f"{repo} is not a git repository")
        for ref in (base, head):                   # say which of the two it is, now that it matters
            one, _ = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", timeout=call_s, env=env)
            if one is None or not one.strip():
                return cannot(f"git cannot read the commit {ref} in {repo}")
        return cannot(f"{base} and {head} could not be read in {repo}" + (f" ({why})" if why else ""))
    (out.base, stamp), (out.head, _) = rows
    fork, why = _git(repo, "merge-base", out.base, out.head, timeout=call_s, env=env)
    if fork is None or not fork.strip():
        cut, _ = _cut(repo, timeout=call_s, env=env)
        return cannot(f"{base} and {head} share no history in {repo}" + (", whose older history is not here" if cut else ""))
    out.merge_base = fork.strip()
    base_time = int(stamp)
    since = max(0, base_time - days * 86400)       # git reads no date before 1970
    since_iso = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    numstat, why = _git(repo, "-c", "core.quotePath=false", "diff", "--numstat", "-z", "-M", out.merge_base, out.head,
                        "--", *paths, timeout=min(call_s, max(left(), 0.1)), env=env, names=True)
    if numstat is None:
        return cannot(f"the files the change touches could not be listed ({why})")
    try:
        files = changed_files(numstat)
    except (ValueError, IndexError):
        return cannot("the list of files the change touches could not be understood")
    out.files_changed = len(files)

    per_commit: dict = {}
    cut: Optional[set] = None
    for old, new, gone in files:
        if gone is None or gone < min_lines:       # binary, or too few lines go for any commit to lose enough
            continue
        shown = old.encode("utf-8", "replace").decode("utf-8", "replace")
        late = f"{shown} was not read, because the {budget_s:.3g} s this reading may take had passed"
        if left() <= 0:
            out.unknown.append(late)
            continue
        if cut is None:                            # once, at the first file that is read
            cut, why = _cut(repo, timeout=min(call_s, max(left(), 0.1)), env=env)
            if cut is None:
                out.unknown.append(f"{shown} was not read, because it could not be told whether the history is cut ({why})")
                continue
        # these are names and no patterns: a folder called [id] is not the folders called i and d
        diff, why = _git(repo, "-c", "core.quotePath=false", "--literal-pathspecs", "diff", "-U0", "-M", "--no-color", "--no-ext-diff",
                         "--no-textconv", out.merge_base, out.head, "--", *dict.fromkeys((old, new)),
                         timeout=min(call_s, max(left(), 0.1)), env=env)
        if diff is None:
            out.unknown.append(late if left() <= 0 else f"{shown} was not read ({why})")
            continue
        blame, why = _git(repo, "blame", "--porcelain", "-w", "--root", f"--since={since_iso}", out.merge_base, "--", old,
                          timeout=min(call_s, max(left(), 0.1)), env=env)
        if blame is None:
            out.unknown.append(late if left() <= 0 else f"{shown} was not read ({why})")
            continue
        out.files_read += 1
        lines, added = removed_lines(diff)
        read = blamed(blame)
        read.boundary |= cut & set(read.when)
        nobodys = [(c, n) for c, n in lost(lines, added, read).items() if c in cut and read.when[c] >= since]
        if sum(n for _, n in nobodys) >= min_lines:
            out.unknown.append(f"{shown} was read in part, because the history here is cut at "
                               f"{' and '.join(sorted(c[:9] for c, _ in nobodys))} and {sum(n for _, n in nobodys)} of the lines "
                               "it loses were written there or before")
        for commit, n, alive in judge(lines, added, read, since=since, min_lines=min_lines, min_share=min_share):
            one = per_commit.setdefault(commit, Removed(
                commit=commit, subject=read.subject.get(commit, ""), committed_at=read.when[commit],
                age_days=round((base_time - read.when[commit]) / 86400, 1), removed=0, alive=0))
            one.removed += n
            one.alive += alive
            one.files.append({"file": shown, "removed": n, "alive": alive})
    out.found = sorted(per_commit.values(), key=lambda r: (-r.removed, r.commit))
    return out


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def said(r: Reading) -> str:
    """The reading in ordinary sentences, one for each commit, then one line for each thing not read."""
    if not r.readable:
        return "\n".join(f"unknown: {u}" for u in r.unknown)
    lines = []
    for f in r.found:
        first, rest = f.files[0], f.files[1:]
        subject = f.subject or "no subject"
        line = (f"This change removes {first['removed']} of the {first['alive']} lines that {f.commit[:9]} "
                f"({subject}, committed {f.age_days:g} days before the base) still had in {first['file']}")
        line += "".join(f", and {x['removed']} of its {x['alive']} in {x['file']}" for x in rest)
        lines.append(line + ".")
    if not r.found and r.unknown:
        lines.append(f"In the {_count(r.files_read, 'file')} read, no commit of the {r.days} days before the base "
                     "loses most of its lines to this change.")
    elif not r.found:
        lines.append(f"No commit of the {r.days} days before the base loses most of its lines to this change "
                     f"({_count(r.files_changed, 'file')} changed, {r.files_read or 'none'} with {r.min_lines} lines "
                     "or more removed).")
    if r.unknown:
        lines.append(f"{_count(len(r.unknown), 'file')} could not be read whole, so there the answer is unknown and not nothing.")
        lines += [f"unknown: {u}" for u in r.unknown]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops removed-work", description=(
        "Name the recent commits whose lines a change would mostly remove, so a reviewer looks at them. "
        "It reports and never refuses: exit 0 whatever it finds, 2 for wrong usage."))
    ap.add_argument("base", help="the branch or commit the change will merge into, for example origin/main")
    ap.add_argument("head", nargs="?", default="HEAD", help="the change's own commit (HEAD unless given)")
    ap.add_argument("--repo", default=".", help="the git repository's folder (the current one unless given)")
    ap.add_argument("--days", type=int, default=DAYS, help=f"how recent a commit must be, in days before the base ({DAYS})")
    ap.add_argument("--min-lines", type=int, default=MIN_LINES,
                    help=f"name a commit only when at least this many of its lines go in one file ({MIN_LINES})")
    ap.add_argument("--min-share", type=float, default=MIN_SHARE,
                    help=f"and only when they are at least this share of its lines still in that file ({MIN_SHARE:g})")
    ap.add_argument("--path", action="append", default=[], help="read only this file or folder (repeatable)")
    ap.add_argument("--budget", type=float, default=BUDGET_S,
                    help=f"seconds the whole reading may take; files left after that are unknown ({BUDGET_S:.0f})")
    ap.add_argument("--json", action="store_true", help="print the reading as JSON")
    a = ap.parse_args(argv)
    if a.days < 1 or a.min_lines < 1 or not 0 < a.min_share <= 1 or a.budget <= 0:
        ap.error("--days and --min-lines are at least 1, --min-share is above 0 and at most 1, --budget is above 0")
    r = removed_work(a.base, a.head, repo=a.repo, days=a.days, min_lines=a.min_lines, min_share=a.min_share,
                     paths=a.path, budget_s=a.budget)
    print(json.dumps(r.as_dict(), indent=2) if a.json else said(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
