"""pr_changes — what the open pull requests of a repository change, by file and function.

When several sessions build in one repository, two of them can build the same thing: each reads
the code as it is on the main branch, and neither sees the other's open pull request until the
second one conflicts at the merge. This reads every open pull request (`gh pr list`) and, for each,
the files and the functions its branch changes against its base branch (a `git diff`, then the
file's own definitions: Python by its syntax tree, SQL by its CREATE statements, shell by its
function openers, TypeScript and JavaScript by their top-level functions), and matches that against
a text (a brief, a work item, a thing about to be claimed), so a session about to build is told
which open pull request already changes the same function, by number.

- `changes(repo, git_dir)` lists the open pull requests as {number, branch, base, title, files:
  {path: [function, ...]}}. A branch is read as `origin/<branch>` in `git_dir` (so fetch first, or
  pass `fetch=True` and the missing branches are fetched once), a function appears when a changed
  line falls inside its definition, and a change outside any definition leaves the file with an
  empty list. A pull request git could not read (its branch is not fetched, `git_dir` is no git
  repository) comes back with `files` {} and `unread`, the reason, and is never mistaken for one
  that changes nothing; when gh could not list the pull requests at all, the reason goes into the
  `unread` list the caller passes. A pull request from a fork has no branch on origin, and one of
  the same name there is another thing, so it is read by its own commit id (`fetch=True` brings it
  from `refs/pull/<number>/head`, and no ref is written). The answer is cached in a JSON file
  for ten minutes, per repository and per repository folder (the worktrees of one clone share an entry, and the
  entries of other repositories stay), because the readers of it run often. A cached pull request
  that was unread is read again on the next call, and nothing is cached when gh failed. Once the
  cache is older than that, the listing is asked again, and a pull request whose head commit and
  base are the ones the last reading saw keeps that reading's files, so only the pull requests
  whose head moved are read again.
  `deadline_s` puts one clock over the whole read. Every gh and git call is limited by what is
  left of it (never by more than `TIMEOUT_S`), and the pull requests the read did not reach come
  back unread with the reason, so the next call within the cache's age reads only those. Without
  it the only limit is `TIMEOUT_S` for each call, and a read of N pull requests makes hundreds of
  calls, so its worst case is hundreds of times that limit.
- `names_in(text)` finds the file paths and the function names a text names: a path with a
  directory and a code extension, a word followed by `(`, a word in backticks, the last part of a
  dotted name, or a word with an underscore. Short and everyday words are left out.
- `overlaps(changes, text)` lists {number, title, path, function} where an open pull request
  changes a function the text names, or a code file it names by path. With `functions_held`'s
  reading of the named files, a text that names a file and a function of it is answered for the
  function: a pull request that changes other parts of the file is told apart from one that changes
  the function, and from one whose branch no longer has it.
- `warnings(text, repo=..., git_dir=...)` are those as lines, such as "open pull request #12
  (A title) already changes spawn_helpers in src/pkg/dispatch.py", followed by `unread_lines`: one
  line per pull request that could not be read ("open pull request #14 (A title) could not be read:
  origin/fix/x is not in /path (git fetch origin fix/x)"), or one line for all of them when more
  than three are unread. Without those lines a reader that could not read anything would answer
  the same as one that found no overlap, and that silence is the failure this module exists to
  remove.

- `same_work(listing, files)` lists at most five open pull requests that change the same files or
  functions as `files` (such as a pull request's own entry), most alike first: a shared file weighs
  more the fewer pull requests change it, and a shared function more still. One that shares only files
  most of the others change too (a changelog) is no match and is left out. Its answer says whether
  the list is whole, and `same_work_lines` adds a line saying how many could not be read when it is
  not, so a list missing some never reads as all of them.

- `touching(repo, files, git_dir, since=...)` is the same question asked with files in hand: the open
  pull requests that change one of them, what reached the main branch after the commit `since` and
  changed one of them (`landed`, from the clone alone), and a line for each thing that could not be
  read, so an empty answer is never one that was not read.

The read is done in batches of `BATCH` pull requests: one `git rev-list` for each base finds the
merge bases, one `git diff-tree --stdin` prints every diff, and `git cat-file` reads each changed
file's text once (by its blob id, in groups of at most `BLOB_BYTES`), so a repository with hundreds
of open pull requests is read in tens of calls rather than thousands. A pull request the batch
cannot read is read alone, which says why.

    claude-ops pr-changes --repo owner/name [--git-dir DIR] [--fetch] [--deadline SECONDS] [--text "..." | --same-as PR] [--json]

The command exits 1 when `--text` has overlaps (a change of the same file that leaves the named
function alone is printed and is none) or `--same-as` lists any, 2 when nothing (or not
everything) could be read, and 0 otherwise. With `--json` the unread lines go to standard error, so
the output stays JSON.
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import github_remote, pr_list

#: how long a listing is kept before the open pull requests are read again
CACHE_S = 600
#: how long a repository's reading stays in the cache after its listing is too old to answer: a fresh reading
#: keeps the files of every pull request whose head did not move, so a reading kept this long saves the read of
#: each of them, where one dropped at CACHE_S (by a reading of another repository) left the next call to read all
KEEP_S = 7 * 24 * 3600
#: the cache file, unless one is given
CACHE = Path(os.environ.get("CLAUDE_OPS_PR_CHANGES_CACHE") or "/tmp/claude-ops-pr-changes.json")
#: how long gh and git may take, each
TIMEOUT_S = 60


class OutOfTime(subprocess.SubprocessError):
    """Raised by a bounded `run` in place of a call that would start after the read's deadline.
    A SubprocessError, so every caller that already treats a failed call as unread treats it so."""


def within(run, seconds: float, *, clock=time.monotonic):
    """(`run` under one clock for the whole read, a function giving the seconds left). A call
    starts only while time is left, and its own `timeout` is lowered to what is left, so the sum of
    all the calls cannot pass `seconds` by more than the time one call takes to be stopped. Each
    gh and git call has a limit of its own (`TIMEOUT_S`), and that cannot bound a read of hundreds
    of calls: the worst case is the number of calls times the limit."""
    end = clock() + seconds

    def left() -> float:
        return end - clock()

    def bounded(argv, *args, timeout=None, **kw):
        remaining = left()
        if remaining <= 0:
            raise OutOfTime(f"the {seconds:g} s allowed for the whole read ran out")
        return run(argv, *args, timeout=remaining if timeout is None else min(timeout, remaining), **kw)

    return bounded, left


def with_env(run, env: dict | None):
    """`run` with `env` given to every call that names no environment of its own, or `run` itself
    when `env` is None. Every git and gh process a read starts goes through the one `run`, so one
    wrap at the top of `changes` sets the environment of all of them, the listing's included."""
    if env is None:
        return run

    def run_env(argv, *args, **kw):
        if kw.get("env") is None:
            kw["env"] = env
        return run(argv, *args, **kw)

    return run_env
#: the extensions of files whose functions are read, and whose paths count when a text names them
CODE = (".py", ".sql", ".sh", ".bash", ".ts", ".tsx", ".js", ".mjs")
#: words a text uses that are not the name of something a pull request changes
STOP = frozenset("main check print ground setup start stop close write read open test tests self none "
                 "true false return import from def class with else elif while break pass raise yield "
                 "list dict tuple range enumerate sorted print str int float bool bytes super type "
                 "args kwargs path file line text name value conn cursor execute fetchall fetchone "
                 "commit rollback connect run call exists append extend insert update delete select "
                 "where order limit join left right inner group having count sum min max avg".split())
#: the shortest word that can be a function name in a text
MIN_NAME = 4

Range = tuple[int, int]


# --- what a pull request changes --------------------------------------------------------------

def open_prs(repo: str | None, *, git_dir: str | None = None, run=subprocess.run) -> list[dict]:
    """The open pull requests, [{number, branch, base, title}], from gh. `repo` is owner/name, or
    None for the repository `git_dir`'s origin names (`list_prs`). [] when gh failed (`list_prs`
    says why)."""
    return list_prs(repo, git_dir=git_dir, run=run)[0]


def list_prs(repo: str | None, *, git_dir: str | None = None, run=subprocess.run) -> tuple[list[dict], str | None]:
    """(`open_prs`, None), or ([], why) when gh could not list them: it is not there, it failed
    (no login, no network, no such repository) or answered something that is not a listing.

    With no `repo`, the repository is the one `git_dir`'s origin names (github_remote.read), so the
    listing is of the folder the caller named, and ([], why) when that origin names none. gh asked
    with no repository answers for the process's own working folder, which is a different
    repository whenever `git_dir` points elsewhere. With neither, gh asks the working folder.

    A pull request from a fork carries `fork` True."""
    if not repo and git_dir is not None:
        repo, why = github_remote.read(git_dir, run=run, timeout_s=TIMEOUT_S)
        if not repo:
            return [], why
    # every open pull request, never the newest page only (pr_list.read)
    rows, why = pr_list.read("number,headRefName,baseRefName,title,headRefOid,createdAt,isCrossRepository", repo, run=run, timeout_s=TIMEOUT_S)
    if why:
        return [], why
    return [{"number": int(r["number"]), "branch": r.get("headRefName") or "",
             "base": r.get("baseRefName") or "", "title": r.get("title") or "",
             **({"head": r["headRefOid"]} if r.get("headRefOid") else {}),
             **({"created": r["createdAt"]} if r.get("createdAt") else {}),
             **({"fork": True} if r.get("isCrossRepository") is True else {})}
            for r in rows if "number" in r], None


def diff_ranges(diff: str) -> dict[str, list[Range]]:
    """{path: [(first line, last line), ...]} of the lines a unified diff changes in each file, on
    the new side. A hunk that only deletes is the one line where the deletion sits, so the
    definition around it still counts as changed."""
    out: dict[str, list[Range]] = {}
    path = None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            path = row[6:] if row.startswith("+++ b/") else None
            if path is not None:
                out.setdefault(path, [])
        elif row.startswith("@@") and path is not None:
            m = re.search(r"\+(\d+)(?:,(\d+))?", row)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                out[path].append((start, start + max(count, 1) - 1))
    return out


def git(git_dir: str, *args: str, run=subprocess.run) -> str | None:
    """git's output in `git_dir`, or None when it failed."""
    return _git(git_dir, *args, run=run)[0]


def _git(git_dir: str, *args: str, run=subprocess.run) -> tuple[str | None, str]:
    """(git's output, "") in `git_dir`, or (None, why) when it failed: git's first line of error, or
    what stopped it from running."""
    try:
        p = run(["git", "-C", git_dir, *args], capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"git could not run: {e}"
    if p.returncode != 0:
        err = (p.stderr or "").strip().splitlines()
        return None, err[0] if err else f"git exited {p.returncode}"
    return p.stdout, ""


def folder_of(git_dir: str, *, run=subprocess.run) -> tuple[str | None, str | None, str]:
    """(the folder git reads in, the repository's common .git folder, "") for `git_dir`, or
    (None, None, why) when it is no git repository. A working tree answers its top folder. A bare
    clone, or a .git folder itself, answers that folder, because every read here (diff, show,
    merge-base, for-each-ref, fetch) reads refs and objects and never a checked-out file, so it
    reads the same files and functions there as in a working tree of the same repository."""
    top, why = _git(git_dir, "rev-parse", "--show-toplevel", run=run)
    if top is None:
        top, _ = _git(git_dir, "rev-parse", "--absolute-git-dir", run=run)
        if top is None:
            return None, None, f"{os.path.abspath(git_dir)} is not a git repository ({why})"
    top = top.strip()
    common, _ = _git(top, "rev-parse", "--path-format=absolute", "--git-common-dir", run=run)
    return top, (common or "").strip() or top, ""


def refs_in(git_dir: str, *, run=subprocess.run) -> set[str]:
    """The short names of every ref in `git_dir` ("origin/fix/x", "main"), so a listing checks its
    branches without one git call each."""
    out = git(git_dir, "for-each-ref", "--format=%(refname:short)", run=run) or ""
    return {row.strip() for row in out.splitlines() if row.strip()}


def definitions(path: str, text: str) -> list[tuple[str, int, int]]:
    """[(name, first line, last line)] of the definitions in a file: Python functions, classes and
    methods (a method by its own name), SQL CREATE statements (the object's name without its
    schema), shell functions, and TypeScript or JavaScript top-level functions and consts."""
    ext = os.path.splitext(path)[1].lower()
    lines = text.splitlines()
    if ext == ".py":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return []
        out = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.append((node.name, node.lineno, node.end_lineno or node.lineno))
                if isinstance(node, ast.ClassDef):
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            out.append((sub.name, sub.lineno, sub.end_lineno or sub.lineno))
        return out
    if ext == ".sql":
        starts = [(m.group(1).split(".")[-1].strip('"'), n)
                  for n, row in enumerate(lines, 1)
                  for m in [re.match(r"\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?"
                                     r"(?:FUNCTION|VIEW|TABLE|TRIGGER|INDEX|TYPE|PROCEDURE)\s+"
                                     r"(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)", row, re.I)] if m]
        return _blocks(starts, lines, re.compile(r"^(CREATE|INSERT|GRANT|ALTER|DROP|UPDATE|DELETE|COMMENT"
                                                  r"|COMMIT|BEGIN|SELECT|WITH|REVOKE|DO)\b", re.I))
    if ext in (".sh", ".bash"):
        starts = [(m.group(1), n) for n, row in enumerate(lines, 1)
                  for m in [re.match(r"(?:function\s+)?([A-Za-z_]\w*)\s*\(\)\s*\{", row)] if m]
        out = []
        for name, start in starts:
            end = next((n for n in range(start + 1, len(lines) + 1) if lines[n - 1].startswith("}")), len(lines))
            out.append((name, start, end))
        return out
    if ext in (".ts", ".tsx", ".js", ".mjs"):
        head = re.compile(r"(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s+([A-Za-z_]\w*)"
                          r"|(?:const|let|var)\s+([A-Za-z_]\w*)\s*=|class\s+([A-Za-z_]\w*))")
        starts = []
        for n, row in enumerate(lines, 1):
            m = head.match(row)
            if m:
                starts.append((next(g for g in m.groups() if g), n))
        return _blocks(starts, lines, re.compile(r"(?:export\s+)?(?:default\s+)?(?:async\s+)?"
                                                  r"(?:function\s+|(?:const|let|var)\s+\w+\s*=|class\s+)"))
    return []


def _blocks(starts: list[tuple[str, int]], lines: list[str], opener: re.Pattern) -> list[tuple[str, int, int]]:
    """Each start runs to the line before the next top-level opener, or to the end of the file."""
    out = []
    for name, start in starts:
        end = len(lines)
        for n in range(start + 1, len(lines) + 1):
            if opener.match(lines[n - 1]):
                end = n - 1
                break
        out.append((name, start, end))
    return out


def functions_in(defs: list[tuple[str, int, int]], ranges: list[Range]) -> list[str]:
    """The names whose definition holds a changed line, in the file's order, each once."""
    out: list[str] = []
    for name, start, end in defs:
        if any(a <= end and b >= start for a, b in ranges) and name not in out:
            out.append(name)
    return out


#: the words every unread line carries, for a reader that tells those lines from overlaps
UNREAD = "could not be read"


def _asked_as(pr: dict) -> str:
    """What origin is asked for: the pull request's branch, or refs/pull/<n>/head for one from a fork."""
    return f"refs/pull/{pr['number']}/head" if pr.get("fork") else pr.get("branch") or ""


def _head_ref(pr: dict, ref_prefix: str) -> str:
    """What git reads a pull request's head by: a fork's by its commit id, never by its branch name."""
    return (pr.get("head") or _asked_as(pr)) if pr.get("fork") else f"{ref_prefix}{pr.get('branch') or ''}"


def read_files(git_dir: str, base: str, branch: str, *, run=subprocess.run, ref_prefix: str = "origin/",
               refs: set[str] | None = None, head: str | None = None) -> tuple[dict[str, list[str]], str | None]:
    """({path: [function, ...]}, None) of what `branch` changes over `base`, read in `git_dir`, or
    ({}, why) when git could not read it: the branch's ref is not there (not fetched yet, or
    deleted), the base's is not, or the diff failed. The why names the ref, the folder and, for a
    remote prefix, the fetch that brings it. `refs` (from `refs_in`) spares a git call per ref. With
    `head`, that is what is read, and `branch` only names the fetch the why advises."""
    head, root = head or f"{ref_prefix}{branch}", f"{ref_prefix}{base}"
    for ref, name in ((head, branch), (root, base)):
        if refs is not None and ref in refs:
            continue
        if git(git_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", run=run) is None:
            remote = ref_prefix.rstrip("/")
            how = f" (git fetch {remote} {name})" if remote and ref_prefix.endswith("/") else ""
            return {}, f"{ref} is not in {git_dir}{how}"
    diff, why = _git(git_dir, "diff", "--no-color", "-U0", "--no-ext-diff", f"{root}...{head}", run=run)
    if diff is None:
        return {}, f"git diff {root}...{head} in {git_dir} failed ({why})"
    out: dict[str, list[str]] = {}
    for path, ranges in diff_ranges(diff).items():
        if not path.lower().endswith(CODE):
            out[path] = []
            continue
        text = git(git_dir, "show", f"{head}:{path}", run=run)
        out[path] = functions_in(definitions(path, text), ranges) if text is not None else []
    return out, None


#: how many pull requests one batch of git calls reads; the deadline is looked at between batches
BATCH = 50
#: a commit id as git prints it (SHA-1, or SHA-256)
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def ref_oids(git_dir: str, *, run=subprocess.run) -> dict[str, str]:
    """{short ref name: the commit it points at} of every ref in `git_dir`, from one git call."""
    out = git(git_dir, "for-each-ref", "--format=%(objectname) %(refname:short)", run=run) or ""
    oids: dict[str, str] = {}
    for row in out.splitlines():
        sha, _, name = row.strip().partition(" ")
        if name:
            oids[name] = sha
    return oids


def _oids_for(git_dir: str, rows: list[dict], *, run=subprocess.run) -> dict[str, str]:
    """`ref_oids`, plus {id: id} for the head of each pull request from a fork among `rows` that the clone holds as a
    commit, from one `git cat-file --batch-check`, and no process when there is no such id. The refs alone when that
    call could not run."""
    oids = ref_oids(git_dir, run=run)
    ids = list(dict.fromkeys(r["head"] for r in rows if r.get("fork") and _SHA.fullmatch(r.get("head") or "")))
    if not ids:
        return oids
    try:
        p = run(["git", "-C", git_dir, "cat-file", "--batch-check"], input="".join(f"{s}\n" for s in ids),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return oids
    if p.returncode != 0:
        return oids
    for sha, row in zip(ids, p.stdout.splitlines()):
        words = row.split()
        if len(words) == 3 and words[1] == "commit":
            oids[sha] = sha
    return oids


def merge_bases(git_dir: str, pairs: dict, *, run=subprocess.run) -> dict:
    """{key: the merge base of its (base, head) commits} for each key of `pairs`, from one `git rev-list` for each
    base: the commits a head reaches that the base does not, with the base's commits they stand on (the boundary).
    A head that reaches the base's history at one commit has that commit as its merge base, and a head the base
    already holds is its own. A head that reaches it at several (a branch that merged the base back in) is asked of
    `git merge-base` alone. A key git could not answer for is absent."""
    out: dict = {}
    by_base: dict[str, list] = {}
    for key, (base, head) in pairs.items():
        by_base.setdefault(base, []).append((key, head))
    for base, items in by_base.items():
        heads = list(dict.fromkeys(h for _, h in items))
        p = run(["git", "-C", git_dir, "rev-list", "--boundary", "--parents", "--stdin"],
                input="".join(f"{h}\n" for h in heads) + f"^{base}\n",
                capture_output=True, text=True, timeout=TIMEOUT_S)
        parents: dict[str, list[str]] | None = None
        boundary: set[str] = set()
        if p.returncode == 0:
            parents = {}
            for row in p.stdout.splitlines():
                if row.startswith("-"):
                    boundary.add(row[1:].split()[0])
                elif row.strip():
                    sha, *ps = row.split()
                    parents[sha] = ps
        alone = []
        for key, head in items:
            if parents is None:
                alone.append((key, head))
            elif head not in parents:
                out[key] = head
            else:
                seen, stack, reached = {head}, [head], set()
                while stack:
                    for q in parents.get(stack.pop(), ()):
                        if q in boundary:
                            reached.add(q)
                        elif q in parents and q not in seen:
                            seen.add(q)
                            stack.append(q)
                if len(reached) == 1:
                    out[key] = reached.pop()
                else:
                    alone.append((key, head))
        for key, head in alone:
            mb = git(git_dir, "merge-base", base, head, run=run)
            if mb and mb.strip():
                out[key] = mb.strip()
    return out


def diffs_of(git_dir: str, pairs: list[tuple[str, str]], *, run=subprocess.run) -> dict[str, str] | None:
    """{head: its diff over its merge base, as `git diff -U0` prints it} for each (head, merge base) of `pairs`, from
    one `git diff-tree --stdin` (a line "<head> <merge base>" compares the two, and its output starts with the head's
    own line). Each head may appear once. A head with an empty diff is absent. None when git failed."""
    if not pairs:
        return {}
    p = run(["git", "-C", git_dir, "diff-tree", "--stdin", "-r", "-M", "-p", "-U0", "--no-color", "--no-ext-diff"],
            input="".join(f"{h} {b}\n" for h, b in pairs), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=TIMEOUT_S)
    if p.returncode != 0:
        return None
    wanted = {h for h, _ in pairs}
    out: dict[str, str] = {}
    head, buf = None, []
    for row in p.stdout.splitlines(keepends=True):
        line = row.rstrip("\n")
        if line in wanted and _SHA.fullmatch(line):
            if head is not None:
                out[head] = "".join(buf)
            head, buf = line, []
        elif head is not None:
            buf.append(row)
    if head is not None:
        out[head] = "".join(buf)
    return out


def blob_texts(git_dir: str, specs: list[str], *, run=subprocess.run) -> dict[str, tuple[str, str]] | None:
    """{"<commit>:<path>": (the blob's id, its text)} for each spec, from one `git cat-file --batch`. A spec git
    holds no file for is absent. None when git failed."""
    specs = [s for s in dict.fromkeys(specs) if "\n" not in s]
    if not specs:
        return {}
    p = run(["git", "-C", git_dir, "cat-file", "--batch"], input="".join(f"{s}\n" for s in specs).encode(),
            capture_output=True, timeout=TIMEOUT_S)
    if p.returncode != 0:
        return None
    data, at, out = p.stdout, 0, {}
    for spec in specs:
        nl = data.find(b"\n", at)
        if nl < 0:
            break
        words = data[at:nl].decode("utf-8", "replace").split()
        at = nl + 1
        if len(words) != 3 or not words[2].isdigit():
            continue                                    # "<spec> missing", "<spec> ambiguous": nothing follows
        size = int(words[2])
        if words[1] == "blob":
            out[spec] = (words[0], data[at:at + size].decode("utf-8", "replace"))
        at += size + 1
    return out


#: the most file text one cat-file call brings, so a batch never holds every file it reads at once
BLOB_BYTES = 2_000_000


def blob_ids(git_dir: str, specs: list[str], *, run=subprocess.run) -> dict[str, tuple[str, int]] | None:
    """{"<commit>:<path>": (the blob's id, its size in bytes)} for each spec, from one `git cat-file --batch-check`,
    which reads no file's text. A spec git holds no file for is absent. None when git failed."""
    specs = [s for s in dict.fromkeys(specs) if "\n" not in s]
    if not specs:
        return {}
    p = run(["git", "-C", git_dir, "cat-file", "--batch-check"], input="".join(f"{s}\n" for s in specs),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT_S)
    if p.returncode != 0:
        return None
    out = {}
    for spec, row in zip(specs, p.stdout.splitlines()):
        words = row.split()
        if len(words) == 3 and words[1] == "blob" and words[2].isdigit():
            out[spec] = (words[0], int(words[2]))
    return out


def definitions_at(git_dir: str, specs: list[str], *, run=subprocess.run,
                   defs: dict | None = None) -> dict[str, list[tuple[str, int, int]]] | None:
    """{"<commit>:<path>": its `definitions`} for each spec, from two or more `git cat-file` calls for all of them. A spec
    git holds no file for is absent, and None means git failed. Each file not read before is read once, in groups of at
    most BLOB_BYTES, and its text is dropped once parsed. `defs` keeps the definitions by the file's blob id."""
    defs = {} if defs is None else defs
    ids = blob_ids(git_dir, specs, run=run)
    if ids is None:
        return None

    def key_of(spec: str) -> tuple[str, str]:
        return ids[spec][0], os.path.splitext(spec)[1].lower()

    wanted: dict[tuple[str, str], tuple[str, int]] = {}
    for spec in ids:
        if key_of(spec) not in defs:
            wanted.setdefault(key_of(spec), (spec, ids[spec][1]))
    group: list[str] = []
    size = 0
    for spec, n in [*wanted.values(), ("", 0)]:
        if group and (not spec or size + n > BLOB_BYTES):
            texts = blob_texts(git_dir, group, run=run)
            if texts is None:
                return None
            for one in group:
                defs[key_of(one)] = definitions(one.split(":", 1)[1], texts[one][1]) if one in texts else []
            group, size = [], 0
        if spec:
            group.append(spec)
            size += n
    return {spec: defs[key_of(spec)] for spec in ids}


def read_batch(git_dir: str, rows: list[dict], *, run=subprocess.run, ref_prefix: str = "origin/",
               oids: dict[str, str] | None = None, defs: dict | None = None) -> dict[int, dict[str, list[str]]]:
    """{index in `rows`: {path: [function, ...]}} of what each pull request's branch changes over its base, the same
    answer `read_files` gives, read for all of them with one `git rev-list` for each base, one `git diff-tree` and one
    `git cat-file`, where `read_files` makes two or more calls for each. A row this cannot read in the batch (a ref
    `oids` lacks, a merge base git could not find, a head two rows reach from different bases, a batch call that
    failed) is absent, for `read_files` to read alone and say why. `defs` keeps each file's definitions by its blob
    id, so a file several pull requests leave alike is read once."""
    oids = _oids_for(git_dir, rows, run=run) if oids is None else oids
    defs = {} if defs is None else defs
    pairs = {}
    for i, r in enumerate(rows):
        head, base = oids.get(_head_ref(r, ref_prefix)), oids.get(f"{ref_prefix}{r.get('base') or 'main'}")
        if head and base:
            pairs[i] = (base, head)
    bases = merge_bases(git_dir, pairs, run=run)
    by_head: dict[str, str] = {}
    take: dict[int, str] = {}
    for i, mb in bases.items():
        head = pairs[i][1]
        if by_head.setdefault(head, mb) == mb:
            take[i] = head
    texts = diffs_of(git_dir, list(by_head.items()), run=run)
    if texts is None:
        return {}
    ranges = {head: diff_ranges(texts.get(head, "")) for head in by_head}
    specs = [f"{head}:{path}" for head, paths in ranges.items() for path in paths if path.lower().endswith(CODE)]
    held = definitions_at(git_dir, specs, run=run, defs=defs)
    if held is None:
        return {}
    out: dict[int, dict[str, list[str]]] = {}
    for i, head in take.items():
        files: dict[str, list[str]] = {}
        for path, rs in ranges[head].items():
            spec = f"{head}:{path}"
            files[path] = functions_in(held[spec], rs) if spec in held else []
        out[i] = files
    return out


def pr_files(git_dir: str, base: str, branch: str, *, run=subprocess.run, ref_prefix: str = "origin/") -> dict[str, list[str]]:
    """{path: [function, ...]} of what `branch` changes over `base`: `read_files` without its why,
    so {} both for a branch that changes nothing and for one git could not read."""
    return read_files(git_dir, base, branch, run=run, ref_prefix=ref_prefix)[0]


def changes(repo: str | None, git_dir: str = ".", *, run=subprocess.run, prs: list[dict] | None = None,
            cache: Path | None = CACHE, max_age: float = CACHE_S, now=time.time,
            ref_prefix: str = "origin/", fetch: bool = False, unread: list[str] | None = None,
            deadline_s: float | None = None, clock=time.monotonic, env: dict | None = None) -> list[dict]:
    """The open pull requests with what each changes: [{number, branch, base, title, files}], and
    `unread` (the reason) on one git could not read, whose `files` is {}. From the cache while it is
    younger than `max_age` seconds, for the same repository read in the same repository folder; a
    cached pull request that was unread is read again. `fetch` fetches the branches that are not in
    `git_dir` once, before reading. A pull request from a fork (`fork` True) is read by its `head`
    commit, which is fetched from `refs/pull/<number>/head`, never by its branch name.
    `prs` stands in for gh (a listing already in hand, or a test's).
    When gh could not list the pull requests, the answer is [] and the reason is appended to
    `unread` (a list the caller passes), and nothing is cached.

    `deadline_s` is the time the whole call may take, counted by `clock` (seconds, monotonic): see
    `within`. A pull request the read did not reach, or was inside of when the time ran out, comes
    back unread with that reason and `files` {}, is kept that way in the cache, and is the only
    kind the next call within the cache's age reads. So a caller with a wait of its own gets an
    answer in time, and the answer completes over a few calls. None leaves only the limit of each
    call.

    `env` is the environment of every git and gh process the read starts (None inherits this
    process's, as before)."""
    run = with_env(run, env)
    left = None
    if deadline_s is not None:
        run, left = within(run, deadline_s, clock=clock)
    top, common, why = folder_of(git_dir, run=run)
    if top is None:
        rows, failed = list_prs(repo, git_dir=git_dir, run=run) if prs is None else (prs, None)
        if failed and unread is not None:
            unread.append(f"the open pull requests {UNREAD}: {failed}")
        return [{**pr, "files": {}, "unread": why} for pr in rows if pr.get("branch")]
    key = f"{repo or common}@{common}"
    rows: list[dict] | None = None
    at = None
    entry = None
    if cache is not None and prs is None:
        entry = _cached(cache).get(key)
        if entry and now() - float(entry.get("at", 0)) < max_age and isinstance(entry.get("changes"), list):
            rows, at = entry["changes"], float(entry["at"])
            if not any(r.get("unread") for r in rows):
                return rows
    fresh = rows is None
    if fresh:
        listed, failed = list_prs(repo, git_dir=git_dir, run=run) if prs is None else (prs, None)
        if failed:
            if unread is not None:
                unread.append(f"the open pull requests {UNREAD}: {failed}")
            return []
        rows = [{**pr, "files": {}} for pr in listed if pr.get("branch")]
        # a pull request's files depend only on its head and its base (the diff is base...head), so one whose
        # head commit and base are the ones an earlier reading saw keeps that reading's files, at any age
        kept = _kept(entry)
        for r in rows:
            seen = kept.get((r["number"], r.get("head"), r.get("base"), bool(r.get("fork"))))
            if r.get("head") and seen is not None:
                r["files"], r["kept"] = seen, True
    todo = [r for r in rows if (fresh and not r.pop("kept", False)) or r.get("unread")]
    oids = _oids_for(top, todo, run=run)
    refs = set(oids)
    remote = ref_prefix.rstrip("/") if ref_prefix.endswith("/") else ""
    if fetch and remote:
        missing = [n for r in todo for n in ([] if r.get("fork") else [r["branch"]]) + [r.get("base") or "main"]
                   if f"{ref_prefix}{n}" not in refs]
        forks = [_asked_as(r) for r in todo if r.get("fork") and _head_ref(r, ref_prefix) not in refs]
        # apart, because git brings nothing when one name it is asked for is not there
        for names in (missing, forks):
            if names:
                git(top, "fetch", "--quiet", remote, *dict.fromkeys(names), run=run)
        if missing or forks:
            oids = _oids_for(top, todo, run=run)
            refs = set(oids)
    defs: dict = {}
    size = max(1, BATCH)
    for start in range(0, len(todo), size):
        chunk = todo[start:start + size]
        if left is not None and left() <= 0:
            for r in chunk:
                r["unread"] = f"not reached, the {deadline_s:g} s allowed for the whole read ran out"
            continue
        try:
            got = read_batch(top, chunk, run=run, ref_prefix=ref_prefix, oids=oids, defs=defs)
        except (OSError, subprocess.SubprocessError):
            got = None
        if got is None and left is not None and left() <= 0:
            # a batch call was stopped by the deadline, so nothing it answered is kept as if it were all of it
            for r in chunk:
                r["unread"] = f"not finished, the {deadline_s:g} s allowed for the whole read ran out"
            continue
        for i, r in enumerate(chunk):
            if got and i in got:
                r["files"] = got[i]
                r.pop("unread", None)
                continue
            # what the batch could not read is read alone, which says why when git cannot
            if left is not None and left() <= 0:
                r["unread"] = f"not reached, the {deadline_s:g} s allowed for the whole read ran out"
                continue
            files, failed = read_files(top, r.get("base") or "main", _asked_as(r), run=run, ref_prefix=ref_prefix,
                                       refs=refs, head=_head_ref(r, ref_prefix))
            if left is not None and left() <= 0:
                # a call that was stopped reads like a call that found nothing, so what git answered
                # for this pull request may be a part of it and is not kept
                r["unread"] = f"not finished, the {deadline_s:g} s allowed for the whole read ran out"
                continue
            r["files"] = files
            if failed:
                r["unread"] = failed
            else:
                r.pop("unread", None)
    if cache is not None and prs is None:
        entries = {k: v for k, v in _cached(cache).items()
                   if k != key and isinstance(v, dict) and now() - float(v.get("at", 0) or 0) < max(max_age, KEEP_S)}
        entries[key] = {"at": now() if fresh else at, "changes": rows}
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"entries": entries}))
        except OSError:
            pass
    return rows


def _kept(entry) -> dict:
    """{(number, head, base, from a fork): files} of an earlier reading's pull requests that were read and carry their
    head commit, from a cache entry of any age; {} when there is none."""
    rows = entry.get("changes") if isinstance(entry, dict) else None
    return {(r["number"], r["head"], r.get("base"), bool(r.get("fork"))): r["files"] for r in rows or ()
            if isinstance(r, dict) and r.get("head") and not r.get("unread") and isinstance(r.get("files"), dict)
            and "number" in r}


def _cached(cache: Path) -> dict:
    """The cache file's entries, {"<repo>@<common .git>": {at, changes}}; {} when there is no file
    or it is not one of ours (an older one held a single listing)."""
    try:
        kept = json.loads(cache.read_text())
    except (OSError, ValueError):
        return {}
    entries = kept.get("entries") if isinstance(kept, dict) else None
    return entries if isinstance(entries, dict) else {}


# --- what a text names ----------------------------------------------------------------------------

PATH_IN_TEXT = re.compile(r"(?<![\w/])((?:[\w.-]+/)*[\w-][\w.-]*\.(?:py|sql|sh|bash|ts|tsx|js|mjs))\b")
DOTTED_HEAD = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.[A-Za-z_]")
CALLED = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
BACKTICKED = re.compile(r"`([A-Za-z_]\w*)`")
DOTTED = re.compile(r"\b[A-Za-z_]\w*\.([A-Za-z_]\w*)\b")
#: a name with an underscore inside, or one that begins with it and does not end with it (`_take_lock`, never `__init__` or an
#: emphasised `_word_`)
UNDERSCORED = re.compile(r"\b([A-Za-z]\w*_\w+|_+[A-Za-z]\w*[A-Za-z0-9])\b")


def names_in(text: str) -> dict[str, set[str]]:
    """{"files": paths, "functions": names} a text names (see the module's description)."""
    files = {m.group(1) for m in PATH_IN_TEXT.finditer(text or "")}
    functions: set[str] = set()
    for pat in (CALLED, BACKTICKED, DOTTED, DOTTED_HEAD, UNDERSCORED):
        for m in pat.finditer(text or ""):
            name = m.group(1)
            if len(name) >= MIN_NAME and name.lower() not in STOP and not name.isdigit():
                functions.add(name)
    return {"files": files, "functions": functions}


def _named_path(path: str, files: set[str]) -> bool:
    """Whether a text's `files` name `path`: in full, by its end, or by its bare name."""
    return path in files or any(path.endswith("/" + f) or ("/" not in f and path.rsplit("/", 1)[-1] == f) for f in files)


def _listed(listing: list[dict], exclude=()) -> list[dict]:
    skip = {str(e) for e in exclude}
    return [pr for pr in listing if str(pr.get("number")) not in skip and (pr.get("branch") or "") not in skip]


#: the time the look at the named files themselves may take, after the read of the pull requests (`functions_held`)
HELD_S = 10.0
#: the third part of a `functions_held` key for a file as it stood where the branch began
START = "start"


def functions_held(listing: list[dict], text: str, *, git_dir: str = ".", exclude=(), ref_prefix: str = "origin/",
                   run=subprocess.run, env: dict | None = None) -> dict[tuple, frozenset | None] | None:
    """{(branch, path): the functions the file holds there} for each file the text names, on the branch and on the base of
    every pull request that changes it, and under (branch, path, START) where the branch began, so that a branch older
    than the function is told from one that removed it. A file that is not there holds none, and one whose functions cannot be told (a
    syntax error, or no definition in it) is None. {} when the text names no file together with a function, which reads
    nothing, and None when git could not answer. `overlaps` needs it to say that a pull request changes the file and NOT
    the function the text names. For a pull request from a fork, the key's `branch` is `refs/pull/<number>/head` and its
    own side is read by its head commit; a commit the clone does not hold gives None."""
    named = names_in(text)
    if not named["files"] or not named["functions"]:
        return {}
    rows = [(pr, _asked_as(pr), pr.get("base") or "main", path) for pr in _listed(listing, exclude)
            for path in (pr.get("files") or {}) if _named_path(path, named["files"])]
    if not rows:
        return {}
    bounded, _left = within(with_env(run, env), HELD_S)
    where: dict[tuple, str | None] = {(base, path): f"{ref_prefix}{base}:{path}" for _, _, base, path in rows}
    try:
        oids = _oids_for(git_dir, _listed(listing, exclude), run=bounded)
        pairs = {}
        for pr, own, base, path in rows:
            head = _head_ref(pr, ref_prefix)
            where[own, path] = None if pr.get("fork") and head not in oids else f"{head}:{path}"
            if f"{ref_prefix}{base}" in oids and head in oids:
                pairs[own] = (oids[f"{ref_prefix}{base}"], oids[head])
        starts = merge_bases(git_dir, pairs, run=bounded)
        where.update({(own, path, START): f"{starts[own]}:{path}" for _, own, _, path in rows if own in starts})
        got = definitions_at(git_dir, sorted({spec for spec in where.values() if spec}), run=bounded)
    except (OSError, subprocess.SubprocessError):
        got = None
    if got is None:
        return None
    out: dict[tuple, frozenset | None] = {}
    for key, spec in where.items():
        if spec is None:
            out[key] = None
            continue
        defs = got.get(spec)
        out[key] = frozenset() if defs is None else (frozenset(d[0] for d in defs) or None)
    return out


def overlaps(listing: list[dict], text: str, *, exclude=(), held: dict | None = None) -> list[dict]:
    """[{number, title, path, function}] where an open pull request changes a function the text
    names, or a code file it names by path (function ""). `exclude` are numbers or branches to
    leave out, such as the session's own pull request.

    `held` (from `functions_held`) lets the answer be about the function when the text names a file and a function of it.
    A pull request whose branch no longer has that function carries `gone` True beside its name, and one that changes only
    other parts of the file, or whose branch began before the function was there, has the function "" with `not`, the named functions it leaves alone, and `changes`, the
    functions it changes there. Without `held` both are a change of the file."""
    named = names_in(text)
    out: list[dict] = []
    for pr in _listed(listing, exclude):
        for path, fns in (pr.get("files") or {}).items():
            row = {"number": pr["number"], "title": pr.get("title", ""), "path": path}
            touched = [fn for fn in fns if fn in named["functions"]]
            out += [{**row, "function": fn} for fn in touched]
            if touched or not _named_path(path, named["files"]):
                continue
            asked = named["functions"] & ((held or {}).get((pr.get("base") or "main", path)) or frozenset())
            mine = (held or {}).get((_asked_as(pr), path))
            if not asked or mine is None:
                out.append({**row, "function": ""})
                continue
            began = (held or {}).get((_asked_as(pr), path, START))
            if gone := (asked - mine if began is None else (asked - mine) & began):
                out += [{**row, "function": fn, "gone": True} for fn in gone]
            else:
                out.append({**row, "function": "", "not": sorted(asked), "changes": list(fns)})
    seen: set[tuple] = set()
    kept = []
    for o in sorted(out, key=lambda o: (o["number"], o["path"], o["function"])):
        k = (o["number"], o["path"], o["function"])
        if k not in seen:
            seen.add(k)
            kept.append(o)
    return kept


#: how many pull requests the line about the rest of a file names, and how many functions of each
REST_PRS, REST_FNS = 10, 3


def overlap_lines(found: list[dict], text: str, held: dict | None = None) -> list[str]:
    """`overlaps`' answer as lines: one for each change of what the text names, then one for each file whose other parts
    are changed ("2 open pull requests change src/a.py but not spawn_helpers: #12 (move, keep), #13 (no function)"). When the
    text names one file and a function that is not found in it, the last line says so, and that the answer is about the file.
    With `held` None (`functions_held` got no answer) the last line says that the functions could not be read."""
    out, rest = [], {}
    for o in found:
        title = f" ({o['title']})" if o["title"] else ""
        if "not" in o:
            rest.setdefault((o["path"], tuple(o["not"])), []).append(o)
        elif o.get("gone"):
            out.append(f"open pull request #{o['number']}{title} already changes {o['path']}, and its branch has no {o['function']} there")
        else:
            out.append(f"open pull request #{o['number']}{title} already changes "
                       + (f"{o['function']} in {o['path']}" if o["function"] else o["path"]))
    for (path, fns), rows in sorted(rest.items()):
        each = [f"#{o['number']} (" + (", ".join(o["changes"][:REST_FNS]) + (f" and {len(o['changes']) - REST_FNS} more"
                if len(o["changes"]) > REST_FNS else "") if o["changes"] else "no function") + ")" for o in rows]
        more = f" and {len(each) - REST_PRS} more" if len(each) > REST_PRS else ""
        out.append(f"{len(rows)} open pull request{'s change' if len(rows) > 1 else ' changes'} {path} but not "
                   f"{' or '.join(fns)}: {', '.join(each[:REST_PRS])}{more}")
    named = names_in(text)
    paths = {o["path"] for o in found if not o["function"]}
    missing = sorted(named["functions"] - {o["function"] for o in found} - {fn for o in found for fn in o.get("not", ())})
    if held is None and paths and named["functions"]:
        out.append(f"the functions of {', '.join(sorted(paths))} could not be read, so for each pull request named by the file alone "
                   "nothing is said about its functions")
    elif held and len(named["files"]) == 1 and len(paths) == 1 and missing:
        names = ", ".join(missing[:REST_FNS]) + (f" and {len(missing) - REST_FNS} more" if len(missing) > REST_FNS else "")
        out.append(f"nothing is said about {names}, which could not be found among the functions of {next(iter(paths))}" if rest else
                   f"this answers for the whole of {next(iter(paths))}, because {names} could not be found among its functions")
    return out


def same_work(listing: list[dict], files: dict[str, list[str]], *, exclude=(), limit: int = 5) -> dict:
    """The open pull requests of `listing` that change the files or functions of `files` ({path: [function, ...]},
    such as a pull request's own entry), most alike first, at most `limit` of them, and whether the list is whole.

    A shared file weighs log((n + 1) / k) when k of the n other pull requests change it, so a file nearly all of
    them change (a changelog) weighs almost nothing and a file only one other changes weighs most. The sum is
    divided by the square root of how many files the other pull request changes, so one that changes everything is
    not first for everyone, and each function both change in the same file adds 2. One whose shared files are all
    files that more than half of the others change (a changelog, an index) is left out, since sharing those says
    nothing. A pull request `listing` marks unread could change anything, so the answer is {"prs": [{number, title, branch, created, files, functions,
    score}], "sharing": how many share anything, "open": n, "unread": [their numbers], "complete": no unread}."""
    skip = {str(e) for e in exclude}
    others = [p for p in listing if str(p.get("number")) not in skip and (p.get("branch") or "") not in skip]
    read = [p for p in others if not p.get("unread")]
    mine = set(files)
    mine_fns = {(path, fn) for path, fns in files.items() for fn in fns}
    df: dict[str, int] = {}
    for p in read:
        for path in set(p.get("files") or {}) & mine:
            df[path] = df.get(path, 0) + 1
    n = len(read)
    ranked = []
    for p in read:
        theirs = p.get("files") or {}
        shared = sorted(set(theirs) & mine)
        if not shared:
            continue
        fns = sorted((path, fn) for path in shared for fn in theirs[path] if (path, fn) in mine_fns)
        if n > 2 and not fns and all(df[path] > n / 2 for path in shared):
            continue                           # among one or two others, "most of them" is no measure of a file
        score = sum(math.log((n + 1) / df[path]) for path in shared) / math.sqrt(len(theirs)) + 2 * len(fns)
        ranked.append({"number": p["number"], "title": p.get("title", ""), "branch": p.get("branch", ""),
                       "created": p.get("created", ""), "files": shared, "functions": [f"{fn} in {path}" for path, fn in fns],
                       "score": round(score, 3)})
    ranked.sort(key=lambda r: (-r["score"], r["number"]))
    unread = [p["number"] for p in others if p.get("unread")]
    return {"prs": ranked[:max(0, limit)], "sharing": len(ranked), "open": len(others), "unread": unread,
            "complete": not unread}


def same_work_lines(found: dict) -> list[str]:
    """`same_work`'s answer as lines: one for each pull request ("open pull request #12 (A title) also changes
    src/pkg/dispatch.py (spawn_helpers)"), then, when it is not whole, one saying how many could not be read, so a
    list that is missing some never reads as all of them."""
    out = []
    for r in found["prs"]:
        title = f" ({r['title']})" if r.get("title") else ""
        what = ", ".join(r["files"][:3]) + (f" and {len(r['files']) - 3} more" if len(r["files"]) > 3 else "")
        fns = f" ({', '.join(r['functions'][:3])})" if r["functions"] else ""
        out.append(f"open pull request #{r['number']}{title} also changes {what}{fns}")
    if not found["complete"]:
        nums = ", ".join(f"#{n}" for n in found["unread"][:5]) + (", ..." if len(found["unread"]) > 5 else "")
        out.append(f"this list is incomplete: {len(found['unread'])} of {found['open']} open pull requests {UNREAD} ({nums})")
    return out


#: the pull request a commit on the main branch came from, in the subject a merge or a squash gives it
MERGED_AS = re.compile(r"^Merge pull request #(\d+)\b|\(#(\d+)\)$")


def landed(git_dir: str, files, since: str, *, main: str = "origin/main", run=subprocess.run) -> tuple[list[dict], str]:
    """(what reached `main` after the commit `since` and changed one of `files`, newest first, ""), or ([], why) when
    git could not say, so an empty list with no reason means that nothing did. Each is {"number", "commit", "at",
    "files"}, where `number` is the pull request its subject names or None, and `files` the ones of `files` it changed.
    It reads the first parents only, so a merge counts once and with everything it brought. `main` is the clone's own
    copy of the branch, so fetch first when the newest matters."""
    wanted = sorted(set(files))
    if not wanted:
        return [], ""
    said, why = _git(git_dir, "--literal-pathspecs", "log", "--first-parent", "-m", "--name-only", "-z",
                     "--format=%x01%H%x02%cI%x02%s%x02", f"{since}..{main}", "--", *wanted, run=run)
    if said is None:
        return [], why
    out = []
    for block in said.split("\x01")[1:]:
        commit, at, subject, names = block.split("\x02", 3)
        named = MERGED_AS.search(subject)
        changed = {n.strip("\n") for n in names.split("\0")}
        out.append({"number": int(named.group(1) or named.group(2)) if named else None, "commit": commit, "at": at,
                    "files": [f for f in wanted if f in changed]})
    return out, ""


def touching(repo: str | None, files, git_dir: str = ".", *, since: str | None = None, main: str = "origin/main",
             exclude=(), listing: list[dict] | None = None, run=subprocess.run, env: dict | None = None,
             deadline_s: float | None = None, clock=time.monotonic, **kw) -> dict:
    """Which other changes touch one of `files`: {"open": the open pull requests, "live": what reached `main` after the
    commit `since` (`landed`, asked only when `since` is given), "unread": a line for each thing that could not be read}.
    An open one is {"number", "title", "branch", "head", "files"}, with the files it shares.

    An empty list beside a line in "unread" does not mean that nobody touches the files, so show those lines too. A
    shared file does not mean that two changes conflict either, which only a merge of the two can say.

    `exclude` holds the numbers and branches of the caller's own pull requests. `listing` stands in for `changes`, and
    `kw` goes to it. `deadline_s` is one clock over both reads. The clone is read first, so a slow GitHub costs only the
    open pull requests."""
    out: dict = {"open": [], "live": [], "unread": []}
    wanted = set(files)
    if not wanted:
        return out
    skip = {str(e) for e in exclude}
    run = with_env(run, env)
    left = None
    if deadline_s is not None:
        run, left = within(run, deadline_s, clock=clock)
    if since:
        rows, why = landed(git_dir, wanted, since, main=main, run=run)
        if why:
            out["unread"].append(f"what reached {main} after {since[:10]} {UNREAD}: {why}")
        out["live"] = [r for r in rows if str(r["number"]) not in skip]
    problems: list[str] = []
    if listing is None:
        listing = changes(repo, git_dir, run=run, unread=problems, clock=clock,
                          deadline_s=None if left is None else max(0.0, left()), **kw)
    others = _listed(listing, exclude)
    out["unread"] += unread_lines(others, problems)
    for r in others:
        shared = sorted(wanted & set(r.get("files") or {}))
        if shared and not r.get("unread"):
            out["open"].append({"number": r.get("number"), "title": r.get("title", ""), "branch": r.get("branch", ""),
                                "head": r.get("head"), "files": shared})
    return out


def unread_lines(listing: list[dict], problems=()) -> list[str]:
    """The `problems` (what `changes` appended to its `unread` list), then one line per pull request
    git could not read, or one line for all of them when more than three are unread, naming the
    first few and the first reason; [] when everything was read."""
    out = list(problems)
    rows = [r for r in listing if r.get("unread")]
    if len(rows) > 3:
        nums = ", ".join(f"#{r['number']}" for r in rows[:5]) + (", ..." if len(rows) > 5 else "")
        out.append(f"{len(rows)} of {len(listing)} open pull requests {UNREAD} ({nums}): {rows[0]['unread']}")
    else:
        for r in rows:
            title = f" ({r['title']})" if r.get("title") else ""
            out.append(f"open pull request #{r['number']}{title} {UNREAD}: {r['unread']}")
    return out


def warnings(text: str, *, repo: str | None = None, git_dir: str = ".", exclude=(), listing: list[dict] | None = None,
             with_unread: bool = True, env: dict | None = None, held: dict | None = None, **kw) -> list[str]:
    """One line per overlap: "open pull request #12 (A title) already changes spawn_helpers in
    src/pkg/dispatch.py", then `unread_lines` for what could not be read (`with_unread=False` leaves
    those out). `listing` stands in for `changes` (a test's, or one already in hand).
    A text that names no file and no function (`names_in`) can match no pull request, so with no
    `listing` it returns [] before anything is read: no reading could name an overlap, and a line
    about a pull request that could not be read says nothing about such a text. A `listing` already
    in hand still gives its unread lines. `env` is the environment of every process the read
    starts (`changes`). `held` is what `functions_held` read, asked here when the pull requests are read here too, so a
    text that names a file and a function is answered for the function (`overlap_lines`)."""
    named = names_in(text)
    if listing is None and not named["files"] and not named["functions"]:
        return []
    problems: list[str] = []
    rows = changes(repo, git_dir, unread=problems, env=env, **kw) if listing is None else listing
    if held is None and listing is None:
        held = functions_held(rows, text, git_dir=git_dir, exclude=exclude, env=env,
                              **{k: kw[k] for k in ("run", "ref_prefix") if k in kw})
    out = overlap_lines(overlaps(rows, text, exclude=exclude, held=held), text, {} if held is None and listing is not None else held)
    if with_unread:
        out += unread_lines(rows, problems)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops pr-changes", description=__doc__.split("\n")[0])
    ap.add_argument("--repo", help="owner/name; the repository --git-dir's origin names when absent")
    ap.add_argument("--git-dir", default=".", help="a checkout whose origin/<branch> refs are fetched")
    ap.add_argument("--fetch", action="store_true", help="fetch the branches the checkout lacks first")
    ap.add_argument("--text", help="a brief, a work item or a thing to claim: print what open pull requests already change in it")
    ap.add_argument("--same-as", type=int, metavar="PR",
                    help="print the open pull requests that change the same files or functions as this one, most alike first")
    ap.add_argument("--limit", type=int, default=5, help="how many --same-as lists (default 5)")
    ap.add_argument("--exclude", action="append", default=[], metavar="PR", help="a number or branch to leave out (repeatable)")
    ap.add_argument("--prs-file", metavar="FILE", help="a JSON listing of pull requests in place of gh")
    ap.add_argument("--no-cache", action="store_true", help="read the pull requests again")
    ap.add_argument("--deadline", type=float, metavar="SECONDS",
                    help="the time the whole read may take; pull requests it did not reach are reported unread")
    ap.add_argument("--ref-prefix", default="origin/", help="where the branches are read (default origin/)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    prs = json.loads(Path(a.prs_file).read_text()) if a.prs_file else None
    problems: list[str] = []
    rows = changes(a.repo, a.git_dir, prs=prs, cache=None if a.no_cache or prs is not None else CACHE,
                   ref_prefix=a.ref_prefix, fetch=a.fetch, unread=problems, deadline_s=a.deadline)
    unread = unread_lines(rows, problems)
    if a.same_as is not None:
        own = next((r for r in rows if r.get("number") == a.same_as), None)
        if own is None or own.get("unread"):
            print(f"open pull request #{a.same_as} {UNREAD}: " + (own["unread"] if own else "it is not among the open ones"))
            return 2
        found = same_work(rows, own["files"], exclude=[a.same_as, *a.exclude], limit=a.limit)
        if a.json:
            print(json.dumps(found, indent=1))
        else:
            for line in problems + same_work_lines(found):
                print(line)
        return 1 if found["prs"] else (0 if found["complete"] and not problems else 2)
    if a.text:
        held = functions_held(rows, a.text, git_dir=a.git_dir, exclude=a.exclude, ref_prefix=a.ref_prefix)
        found = overlaps(rows, a.text, exclude=a.exclude, held=held)
        if a.json:
            print(json.dumps(found, indent=1))
            for line in unread:
                print(line, file=sys.stderr)
        else:
            for line in overlap_lines(found, a.text, held) + unread:
                print(line)
        return 1 if any("not" not in o for o in found) else (2 if unread else 0)
    if a.json:
        print(json.dumps(rows, indent=1))
        for line in problems:
            print(line, file=sys.stderr)
    else:
        for line in problems:
            print(line)
        for pr in rows:
            print(f"#{pr['number']} {pr['branch']}: {pr['title']}")
            if pr.get("unread"):
                print(f"   {UNREAD}: {pr['unread']}")
            for path, fns in pr["files"].items():
                print(f"   {path}" + (f": {', '.join(fns)}" if fns else ""))
    return 2 if unread else 0


if __name__ == "__main__":
    sys.exit(main())
