"""go-facts — the checkable facts about a branch that was tested at one commit and is about to be merged at another.

A reviewer who is asked to approve a merge is usually told two commits. The first is the one the
tests ran on, and the second is the same branch after it was rebased onto a newer base. The approval
rests on a few facts about the pair, and each of them is easy to state wrongly by hand.

- **Is it the same change?** The change id (`git patch-id --stable` of the branch's own diff from its
  merge base) of both commits, against each base the reader may mean. A change id depends on the base
  it is read against, so the answer for the wrong base is a confident wrong answer, and this prints it
  for every base given and says whether they agree.
- **Are the files the same?** Every file the branch changes, with its content hash at each commit, and
  the paths where the two commits differ.
- **Did the rebase touch only what the base moved?** The files that differ between the two commits,
  against the files the base itself changed between the two merge bases. A path in only one list is a
  file the rebase changed by hand, or one the base moved that the rebase left alone.

    claude-ops go-facts TESTED REBASED --base REF [--base REF ...] [--repo FOLDER] [--json]

The first `--base` is the one the file lists are read against. A fact that cannot be read (a commit
that does not exist, a base with no merge base, an empty change) is printed as `unknown` and is never
guessed. Nothing is counted that was not read from git.

Exit status 0 means every fact was read and every comparison agrees. 1 means a comparison disagrees.
3 means nothing disagrees but at least one fact is unknown.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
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


def facts(root: Path, tested: str, rebased: str, bases: list[str], *, env=None) -> dict:
    """Every fact about the pair, as plain data. `unknown` stands for a fact that could not be read, and
    a comparison that needs one is `None` rather than true or false."""
    root = Path(root)
    t, r = resolve(root, tested, env=env), resolve(root, rebased, env=env)
    out: dict = {"tested": t or UNKNOWN, "rebased": r or UNKNOWN, "bases": [], "change_ids_agree": None,
                 "files": UNKNOWN, "files_agree": None, "between": UNKNOWN, "between_is_base_move": None}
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
    mb_t = _out(root, "merge-base", first, t, env=env)
    mb_r = _out(root, "merge-base", first, r, env=env)
    mb_t, mb_r = (mb_t.decode().strip() if mb_t else None), (mb_r.decode().strip() if mb_r else None)
    if mb_t and mb_r:
        own_t, own_r = _paths(root, mb_t, t, env=env), _paths(root, mb_r, r, env=env)
        if own_t is not None and own_r is not None:
            paths = sorted(set(own_t) | set(own_r))
            ht, hr = _hashes(root, t, paths, env=env), _hashes(root, r, paths, env=env)
            if paths and ht is not None and hr is not None:   # no changed file at all is nothing to compare
                differ = [p for p in paths if ht[p] != hr[p]]
                out["files"] = [{"path": p, "tested": ht[p], "rebased": hr[p]} for p in paths]
                out["files_agree"] = not differ
                out["files_differ"] = differ
        between, moved = _paths(root, t, r, env=env), _paths(root, mb_t, mb_r, env=env)
        if between is not None and moved is not None:
            out["between"] = {"changed_between_the_commits": between, "changed_by_the_base": moved,
                              "only_between_the_commits": sorted(set(between) - set(moved)),
                              "only_by_the_base": sorted(set(moved) - set(between))}
            out["between_is_base_move"] = between == moved
    return out


def status(f: dict) -> int:
    """0 when every comparison was made and agrees, 1 when one disagrees, 3 when none disagrees and one is unknown."""
    checks = [f["change_ids_agree"], f["files_agree"], f["between_is_base_move"]]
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
        lines.append(f"Files the branch changes: {len(f['files'])}. Same content at both commits? {_word(f['files_agree'])}")
        for row in f["files"]:
            mark = "  " if row["tested"] == row["rebased"] else "!="
            lines.append(f"  {mark} {row['path']}  tested {row['tested']}  rebased {row['rebased']}")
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
