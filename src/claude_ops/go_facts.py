"""go-facts — the checkable facts about a branch that was tested at one commit and is about to be merged at another.

A reviewer who is asked to approve a merge is usually told two commits. The first is the one the
tests ran on, and the second is the same branch after it was rebased onto a newer base. The approval
rests on a few facts about the pair, and each of them is easy to state wrongly by hand.

- **Is it the same change?** The change id (`git patch-id --stable` of the branch's own diff from its
  merge base) of both commits, against each base the reader may mean. A change id depends on the base
  it is read against, so the answer for the wrong base is a confident wrong answer, and this prints it
  for every base given and says whether they agree.
- **Is each file's change the same?** Every file the branch changes, with the id of the branch's own change
  to that file at each commit (the patch id of the file's diff from the commit's own merge base), and the
  paths where the two differ. A file's whole content is printed too, for reference only, because it
  legitimately differs after a clean rebase whenever the base also changed that file.
- **Does the rebased commit add a line the tested one did not?** The lines the branch's own change adds at
  the rebased commit that its own change did not add at the tested one, by file and line, counted copy by copy.
  A clean rebase adds none. The same lines in another place do not count, because only the lines are compared.
- **Which test functions does the change add, and which does it only change?** By file and name, read from the diff of each commit, for Python test files (test_*.py and *_test.py). A claim that a change adds tests can then be read against the diff. A changed file in a test folder of another kind is listed as not read, because a count of none for a language that was not read would be a false answer. It is printed as information and does not change the exit status.
- **Did either commit take the base into the branch?** The merge commits in each commit's own history that
  have a parent the base already holds, which is the branch merged with the base in place of rebased onto it.
  This is printed as a fact and does not change the exit status.
- **Did the rebase touch only what the base moved?** The files that differ between the two commits,
  against the files the base itself changed between the two merge bases. A path in only one list is a
  file the rebase changed by hand, or one the base moved that the rebase left alone.

    claude-ops go-facts TESTED REBASED --base REF [--base REF ...] [--repo FOLDER] [--json]

One more fact is for a caller in Python and is not printed by the command. `taken_back(root, commit, base)`
names the files a branch sets back to a version the base held before, which is what a branch made from an old
copy of the base does while its own tests pass.

The first `--base` is the one the file lists are read against. A fact that cannot be read (a commit
that does not exist, a base with no merge base, an empty change) is printed as `unknown` and is never
guessed. Nothing is counted that was not read from git.

Exit status 0 means every fact was read and every comparison agrees. 1 means a comparison disagrees.
3 means nothing disagrees but at least one fact is unknown.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

from .worktree import GIT, change_id

UNKNOWN = "unknown"


def _out(root: Path, *args: str, env=None, stdin: bytes | None = None) -> Optional[bytes]:
    """Standard output of a git call, or None when it failed or took too long."""
    try:
        r = subprocess.run([GIT, "-C", str(root), *args], input=stdin, capture_output=True, timeout=120, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def resolve(root: Path, ref: str, *, env=None) -> Optional[str]:
    out = _out(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", env=env)
    return out.decode().strip() if out else None


def _paths(root: Path, a: str, b: str, *, env=None) -> Optional[list[str]]:
    out = _out(root, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", a, b, env=env)
    if out is None:
        return None
    return sorted(p.decode(errors="surrogateescape") for p in out.split(b"\0") if p)


def _hashes(root: Path, commit: str, paths: list[str], *, env=None) -> Optional[dict[str, str]]:
    """The content hash of each path at `commit`, `deleted` for a path it does not hold."""
    if not paths:
        return {}
    ask = "".join(f"{commit}:{p}\n" for p in paths).encode(errors="surrogateescape")
    out = _out(root, "cat-file", "--batch-check", env=env, stdin=ask)
    if out is None:
        return None
    lines = out.decode(errors="surrogateescape").splitlines()
    if len(lines) != len(paths):
        return None
    found = {}
    for path, line in zip(paths, lines):
        words = line.split()
        found[path] = words[0] if len(words) == 3 and words[1] == "blob" else "deleted" if line.endswith(" missing") else None
        if found[path] is None:
            return None
    return found


def _own_change(root: Path, start: str, commit: str, path: str, *, env=None) -> Optional[str]:
    """The patch id of the branch's own change to one file, from `start` (the commit's merge base). It is
    `none` when the branch does not change the file, and None when it cannot be read. The diff has no context
    lines, so a line the base changed next to the branch's own edit is not part of it."""
    d = _out(root, "--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "-U0", start, commit, "--", path, env=env)
    if d is None:
        return None
    if not d.strip():
        return "none"
    ids = _out(root, "patch-id", "--stable", env=env, stdin=d)
    words = ids.decode(errors="replace").split() if ids else []
    return words[0] if words else None


def added_lines(root: Path, start: str, commit: str, *, env=None) -> Optional[Counter]:
    """The lines the branch's own change adds, as a multiset of (file, line): its diff from `start` (the
    commit's merge base) with no context lines. None when git cannot read it."""
    d = _out(root, "diff", "--no-color", "--no-ext-diff", "--no-renames", "-U0", start, commit, env=env)
    if d is None:
        return None
    found: Counter = Counter()
    path = ""
    for line in d.decode(errors="surrogateescape").splitlines():
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/")
        elif line.startswith("+") and not line.startswith("+++"):
            found[(path, line[1:])] += 1
    return found


def base_merges(root: Path, commit: str, base: str, *, env=None) -> Optional[list[str]]:
    """The merge commits in `commit`'s own history from `base` that took the base into the branch (a parent
    after the first is a commit `base` holds), oldest first. None when git cannot read it."""
    out = _out(root, "rev-list", "--reverse", "--merges", "--parents", f"{base}..{commit}", env=env)
    if out is None:
        return None
    found = []
    for line in out.decode().splitlines():
        shas = line.split()
        for parent in shas[2:]:
            held = subprocess.run([GIT, "-C", str(root), "merge-base", "--is-ancestor", parent, base],
                                  capture_output=True, timeout=120, env=env)
            if held.returncode == 0:
                found.append(shas[0])
                break
            if held.returncode != 1:
                return None
    return found


_RAW = re.compile(rb"^:\d{6} \d{6} ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) ([A-Z])\d*$")
#: how many paths one git call is given, so a branch that changes thousands of files stays under the argument limit
_PATHS_A_CALL = 300


def _raw_rows(out: bytes) -> list[tuple[Optional[str], str, str, str, str]]:
    """(commit, old content hash, new content hash, status letter, path) for each file line of a `--raw -z`
    listing. The commit is None for `git diff`, and the last `commit <id>` line before the row for `git log`
    with `--format=commit %H`. With `-z` a path is its own field, so one with a space or a newline in it is whole."""
    rows, commit = [], None
    fields = out.split(b"\0")
    i = 0
    while i < len(fields):
        field = fields[i].lstrip(b"\n")
        m = _RAW.match(field)
        if m and i + 1 < len(fields):
            rows.append((commit, m[1].decode(), m[2].decode(), m[3].decode(),
                         fields[i + 1].decode(errors="surrogateescape")))
            i += 2
            continue
        if field.startswith(b"commit "):
            commit = field[7:].decode().strip()
        i += 1
    return rows


def _base_rows(root: Path, start: str, paths: list[str], *, since: Optional[str] = None,
               env=None) -> Optional[list[tuple[Optional[str], str, str, str, str]]]:
    """`_raw_rows` of the first-parent history of `start` over `paths`, newest first within each path, the whole of
    it or what is newer than `since`. None when git cannot read it."""
    rows: list[tuple[Optional[str], str, str, str, str]] = []
    window = [f"--since={since}"] if since else []
    for at in range(0, len(paths), _PATHS_A_CALL):
        out = _out(root, "--literal-pathspecs", "log", *window, "--first-parent", "-m", "--raw", "-z", "--no-abbrev",
                   "--no-renames", "--no-ext-diff", "--format=commit %H", start, "--", *paths[at:at + _PATHS_A_CALL],
                   env=env)
        if out is None:
            return None
        rows += _raw_rows(out)
    return rows


def taken_back(root: Path, commit: str, base: str, *, since: str = "7 days ago",
               env=None) -> Optional[list[tuple[str, str, str]]]:
    """The files `commit` sets back to what `base` held before: (path, how, the base commit whose work goes),
    sorted by path. None when git cannot read it.

    A branch made from an old copy of the base, or a file copied whole from one, carries the base's own older
    version of a file. Its tests pass, because they are the older tests as well, and it merges without a conflict
    and removes what the base gained since. So for each file whose content the branch changes from its merge base
    with `base`, and whose content the base itself changed since `since`:

    - `older version`: its content at `commit` is exactly what the base's file held before one of the base's
      commits, however long ago. The commit named is the newest such one, so its work and everything the base did
      to the file after it are what the merge would remove. A file the base deleted and the branch brings back as
      it was is one of these, and the commit named is the one that deleted it.
    - `deleted`: the branch deletes a file that the base added since `since`, and the commit named is the one
      that added it.

    `since` is a date as git reads one, compared with each base commit's commit date. It says which of the
    base's work is recent enough to matter and not how old the copy may be: a file that the base left alone since
    then may be put back freely. Only the base's own line of history is read (first parents, with a merge read as
    what it brought in), so a file is compared with what the base branch itself held and never with a side branch.
    A branch that is only behind the base names nothing, because it does not change those files, and neither does
    one that changes only a file's mode. A revert made on purpose reads the same as one made by accident, so this
    is a fact for a reviewer to rule on and not a verdict."""
    out = _out(root, "merge-base", commit, base, env=env)
    start = out.decode().strip() if out else ""
    if not start:
        return None
    out = _out(root, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--no-ext-diff", start, commit, env=env)
    if out is None:
        return None
    now, gone = {}, set()
    for _commit, old, new, status, path in _raw_rows(out):
        if status == "D":
            gone.add(path)
        elif new != old:                                               # the same content is a change of mode alone
            now[path] = new
    recent = _base_rows(root, start, sorted({*now, *gone}), since=since, env=env)
    if recent is None:
        return None
    found: dict[str, tuple[str, str]] = {}
    moved = set()
    for base_commit, old, new, status, path in recent:                 # newest first, so the first match is kept
        if not base_commit:
            continue
        if path in gone and status == "A":
            found.setdefault(path, ("deleted", base_commit))
        elif path in now and new != old:
            moved.add(path)
            if now[path] == old:
                found.setdefault(path, ("older version", base_commit))
    # a copy from before the window: the whole history is read only for the files the recent part did not settle
    whole = _base_rows(root, start, sorted(moved - found.keys()), env=env)
    if whole is None:
        return None
    for base_commit, old, _new, _status, path in whole:
        if base_commit and now[path] == old:
            found.setdefault(path, ("older version", base_commit))
    return [(path, how, base_commit) for path, (how, base_commit) in sorted(found.items())]


#: a file is read as a Python test file when its name says so. Another language is not guessed at.
_TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
_DEF = re.compile(r"^(\s*)(?:async\s+)?def\s+(test\w*)\s*\(")
_ANY_DEF = re.compile(r"^(\s*)(?:async\s+)?def\s+\w+\s*\(")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _test_spans(text: str) -> dict[str, tuple[int, int]]:
    """Each test function of a Python file, by name, as the lines it covers (1-based, inclusive)."""
    lines = text.splitlines()
    spans: dict[str, tuple[int, int]] = {}
    for n, line in enumerate(lines, 1):
        m = _DEF.match(line)
        if not m:
            continue
        indent = len(m.group(1))
        end = n
        for k in range(n + 1, len(lines) + 1):
            row = lines[k - 1]
            if row.strip() and (len(row) - len(row.lstrip())) <= indent and not row.lstrip().startswith(("#", "@", ")")):
                break
            if row.strip():
                end = k          # a blank line after the last statement is between functions, not in one
        spans[m.group(2)] = (n, end)
    return spans


def test_functions(root: Path, start: str, commit: str, *, env=None) -> Optional[dict]:
    """The test functions the branch's own change adds and the ones it only changes, by file and name, read from
    its diff from `start`. A Python file named test_*.py or *_test.py is read. A changed file of another kind that
    looks like a test file by its folder is listed in `unread`, since a count of none for a language that was not
    read would be a false answer. None when git cannot read it."""
    names = _paths(root, start, commit, env=env)
    if names is None:
        return None
    out: dict = {"added": [], "changed": [], "removed": [], "unread": []}
    for path in names:
        if not _TEST_FILE.search(path):
            if re.search(r"(^|/)(tests?|spec|__tests__)/", path):
                out["unread"].append(path)
            continue
        new = _out(root, "show", f"{commit}:{path}", env=env)
        old = _out(root, "show", f"{start}:{path}", env=env)
        new_spans = _test_spans(new.decode(errors="replace")) if new is not None else {}
        old_spans = _test_spans(old.decode(errors="replace")) if old is not None else {}
        diff = _out(root, "--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "-U0", start, commit, "--", path, env=env)
        if diff is None:
            return None
        touched: set[int] = set()
        cuts: list[int] = []      # a pure deletion sits between line `at` and `at + 1` of the new file
        for line in diff.decode(errors="replace").splitlines():
            m = _HUNK.match(line)
            if m:
                at, count = int(m.group(3)), int(m.group(4)) if m.group(4) is not None else 1
                if count:
                    touched.update(range(at, at + count))
                else:
                    cuts.append(at)
        for name, (a, b) in sorted(new_spans.items()):
            if name not in old_spans:
                out["added"].append({"path": path, "name": name})
            elif any(a <= n <= b for n in touched) or any(a <= c and c + 1 <= b for c in cuts):
                out["changed"].append({"path": path, "name": name})
        for name in sorted(set(old_spans) - set(new_spans)):
            out["removed"].append({"path": path, "name": name})
    return out


def facts(root: Path, tested: str, rebased: str, bases: list[str], *, env=None) -> dict:
    """Every fact about the pair, as plain data. `unknown` stands for a fact that could not be read, and
    a comparison that needs one is `None` rather than true or false."""
    root = Path(root)
    t, r = resolve(root, tested, env=env), resolve(root, rebased, env=env)
    out: dict = {"tested": t or UNKNOWN, "rebased": r or UNKNOWN, "bases": [], "change_ids_agree": None,
                 "files": UNKNOWN, "files_agree": None, "between": UNKNOWN, "between_is_base_move": None,
                 "new_lines": UNKNOWN, "adds_nothing_new": None, "base_merges": UNKNOWN,
                 "tests": UNKNOWN}
    base_shas = [(b, resolve(root, b, env=env)) for b in bases]
    ids_agree: list[Optional[bool]] = []
    for name, sha in base_shas:
        row = {"base": name, "sha": sha or UNKNOWN, "tested_id": UNKNOWN, "rebased_id": UNKNOWN, "agree": None}
        if sha and t and r:
            a, b = change_id(root, t, sha, env=env), change_id(root, r, sha, env=env)
            row["tested_id"], row["rebased_id"] = a or UNKNOWN, b or UNKNOWN
            row["agree"] = None if a is None or b is None else a == b
        out["bases"].append(row)
        ids_agree.append(row["agree"])
    if ids_agree:
        out["change_ids_agree"] = False if False in ids_agree else None if None in ids_agree else True
    first = base_shas[0][1] if base_shas else None
    if not (t and r and first):
        return out
    merges = {"tested": base_merges(root, t, first, env=env), "rebased": base_merges(root, r, first, env=env)}
    if None not in merges.values():
        out["base_merges"] = merges
    mb_t = _out(root, "merge-base", first, t, env=env)
    mb_r = _out(root, "merge-base", first, r, env=env)
    mb_t, mb_r = (mb_t.decode().strip() if mb_t else None), (mb_r.decode().strip() if mb_r else None)
    if mb_t and mb_r:
        own_t, own_r = _paths(root, mb_t, t, env=env), _paths(root, mb_r, r, env=env)
        if own_t is not None and own_r is not None:
            paths = sorted(set(own_t) | set(own_r))
            ht, hr = _hashes(root, t, paths, env=env), _hashes(root, r, paths, env=env)
            if paths and ht is not None and hr is not None:   # no changed file at all is nothing to compare
                rows = []
                for p in paths:
                    ct, cr = _own_change(root, mb_t, t, p, env=env), _own_change(root, mb_r, r, p, env=env)
                    rows.append({"path": p, "tested": ht[p], "rebased": hr[p], "tested_change": ct or UNKNOWN,
                                 "rebased_change": cr or UNKNOWN,
                                 "same_change": None if ct is None or cr is None else ct == cr})
                flags = [row["same_change"] for row in rows]
                out["files"] = rows
                out["files_agree"] = False if False in flags else None if None in flags else True
                out["files_differ"] = [row["path"] for row in rows if row["same_change"] is False]
        add_t, add_r = added_lines(root, mb_t, t, env=env), added_lines(root, mb_r, r, env=env)
        if add_t is not None and add_r is not None:
            extra = add_r - add_t
            new = [k for k in add_r for _ in range(extra.get(k, 0))]
            out["new_lines"] = [{"path": path, "line": text} for path, text in new]
            out["adds_nothing_new"] = not new
        tt, tr = test_functions(root, mb_t, t, env=env), test_functions(root, mb_r, r, env=env)
        if tt is not None and tr is not None:
            out["tests"] = {"tested": tt, "rebased": tr}
        between, moved = _paths(root, t, r, env=env), _paths(root, mb_t, mb_r, env=env)
        if between is not None and moved is not None:
            out["between"] = {"changed_between_the_commits": between, "changed_by_the_base": moved,
                              "only_between_the_commits": sorted(set(between) - set(moved)),
                              "only_by_the_base": sorted(set(moved) - set(between))}
            out["between_is_base_move"] = between == moved
    return out


def status(f: dict) -> int:
    """0 when every comparison was made and agrees, 1 when one disagrees, 3 when none disagrees and one is unknown."""
    checks = [f["change_ids_agree"], f["files_agree"], f["between_is_base_move"], f["adds_nothing_new"]]
    if False in checks:
        return 1
    return 0 if all(c is True for c in checks) else 3


def _word(v) -> str:
    return UNKNOWN if v is None else "yes" if v else "NO"


def render(f: dict) -> str:
    lines = [f"tested  {f['tested']}", f"rebased {f['rebased']}", ""]
    lines.append(f"Same change on every base given? {_word(f['change_ids_agree'])}")
    for row in f["bases"]:
        lines.append(f"  against {row['base']} ({row['sha'][:12]})  tested {row['tested_id']}  rebased {row['rebased_id']}"
                     f"  agree {_word(row['agree'])}")
    lines.append("")
    if f["files"] == UNKNOWN:
        lines.append("Files the branch changes, at each commit: unknown")
    else:
        lines.append(f"Files the branch changes: {len(f['files'])}. Same change to each file at both commits? {_word(f['files_agree'])}")
        for row in f["files"]:
            mark = {True: "  ", False: "!=", None: "??"}[row["same_change"]]
            lines.append(f"  {mark} {row['path']}  change {row['tested_change']} / {row['rebased_change']}"
                         f"  (content {row['tested']} / {row['rebased']}, for reference)")
    lines.append("")
    if f["new_lines"] == UNKNOWN:
        lines.append("Lines the rebased commit adds that the tested one did not: unknown")
    else:
        lines.append(f"Lines the rebased commit adds that the tested one did not: {len(f['new_lines'])}. "
                     f"None? {_word(f['adds_nothing_new'])}")
        for row in f["new_lines"][:5]:
            lines.append(f"  {row['path']} +{row['line'].strip()[:80]!r}")
        if len(f["new_lines"]) > 5:
            lines.append(f"  and {len(f['new_lines']) - 5} more")
    ts = f["tests"]
    if ts == UNKNOWN:
        lines.append("Test functions the change adds or changes: unknown")
    else:
        for side in ("tested", "rebased"):
            one = ts[side]
            lines.append(f"Test functions at the {side} commit. Added {len(one['added'])}, only changed {len(one['changed'])}, "
                         f"removed {len(one['removed'])}"
                         + (f". Test files not read (not Python) {len(one['unread'])}" if one["unread"] else ""))
            for key in ("added", "changed", "removed"):
                for row in one[key]:
                    lines.append(f"  {key} {row['path']}::{row['name']}")
            for path in one["unread"]:
                lines.append(f"  not read {path}")
    m = f["base_merges"]
    lines.append("Merges of the base into the branch: unknown" if m == UNKNOWN else
                 f"Merges of the base into the branch: tested {len(m['tested'])}, rebased {len(m['rebased'])}"
                 + "".join(f"\n  {k} {c[:12]}" for k in ("tested", "rebased") for c in m[k]))
    lines.append("")
    b = f["between"]
    if b == UNKNOWN:
        lines.append("Files that differ between the commits, against what the base moved: unknown")
    else:
        lines.append(f"Files that differ between the two commits are exactly the files the base moved? {_word(f['between_is_base_move'])}")
        for key, label in (("only_between_the_commits", "differ between the commits but the base did not move them"),
                           ("only_by_the_base", "moved by the base but identical in both commits")):
            for p in b[key]:
                lines.append(f"  {p}  ({label})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops go-facts", description=__doc__.split("\n\n")[0])
    p.add_argument("tested", help="the commit the tests ran on")
    p.add_argument("rebased", help="the commit about to be merged (the same, when it was not rebased)")
    p.add_argument("--base", action="append", required=True, metavar="REF",
                   help="a base to read the change id against; repeat for each candidate, the first also sets the file lists")
    p.add_argument("--repo", default=".", help="the repository folder (default: the current folder)")
    p.add_argument("--json", action="store_true", help="print the facts as JSON")
    a = p.parse_args(argv)
    f = facts(Path(a.repo), a.tested, a.rebased, a.base)
    print(json.dumps(f, indent=2) if a.json else render(f))
    return status(f)


if __name__ == "__main__":
    sys.exit(main())
