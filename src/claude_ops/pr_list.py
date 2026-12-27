"""pr_list: every pull request `gh pr list` matches, never only its newest page.

`gh pr list` stops at `--limit` (30 when none is given) and says nothing about what it left out. A
caller that reads "the open pull requests" with a fixed limit therefore reads the newest N, and once a
repository has more than N open it drops the oldest without a word. A check over that list then
passes for every older pull request it never saw, and a rule such as "the pull request opened first
keeps the name" cannot find the first one.

`read` asks with a limit, and when the answer fills that limit it asks again with a larger one, until
an answer comes back shorter than its limit. That is the only sign gh gives that nothing was left
out. When even the ceiling is filled, `read` answers no rows and says why, so a caller can never hold
part of the list as if it were all of it.

    claude-ops pr-list --json number,headRefName [--repo owner/name] [--state open] [--base B] [--head H]
    claude-ops pr-list --json number,headRefName,baseRefName --lines    # one row per line, fields by spaces

The command exits 0 with the rows, or 1 with the reason on standard error.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

#: the first limit asked for. gh stops when it runs out of pull requests, so a high first limit costs
#: nothing in a small repository and saves a second call in a large one
FIRST = 1000
#: the largest limit asked for; an answer that fills it is refused, never returned in part
CEILING = 20_000
#: how much the limit grows after an answer that filled it
GROWTH = 5
TIMEOUT_S = 120


def read(fields, repo: str | None = None, *, state: str = "open", base: str | None = None,
         head: str | None = None, cwd=None, env: dict | None = None, run=None,
         first: int = FIRST, ceiling: int = CEILING, timeout_s: float = TIMEOUT_S) -> tuple[list[dict], str | None]:
    """(rows, None) with every pull request gh lists for these filters, newest first, each a dict of
    `fields` (a list, or names joined by commas, as `gh pr list --json` takes them). ([], why) when gh
    could not run, failed, answered something that is not a listing, or filled even `ceiling`.

    `repo` is owner/name. Without it gh lists the repository of `cwd` (or of the working folder).
    `cwd` and `env` are passed to `run` only when given, so a stand-in for `run` needs neither. `run`
    defaults to subprocess.run, looked up at each call."""
    run = run or subprocess.run
    names = fields if isinstance(fields, str) else ",".join(fields)
    ceiling = max(1, ceiling)
    limit = min(max(1, first), ceiling)
    extra = {k: v for k, v in (("cwd", cwd), ("env", env)) if v is not None}
    while True:
        argv = ["gh", "pr", "list", "--state", state, "--json", names, "--limit", str(limit)]
        for flag, value in (("--repo", repo), ("--base", base), ("--head", head)):
            if value:
                argv += [flag, value]
        try:
            p = run(argv, capture_output=True, text=True, timeout=timeout_s, **extra)
        except (OSError, subprocess.SubprocessError) as e:
            return [], f"gh could not run: {e}"
        if p.returncode != 0:
            err = (p.stderr or "").strip().splitlines()
            return [], f"gh exited {p.returncode}" + (f": {err[0]}" if err else "")
        try:
            rows = json.loads(p.stdout or "[]")
        except ValueError:
            return [], "gh answered something that is not a listing"
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            return [], "gh answered something that is not a listing"
        if len(rows) < limit:
            return rows, None
        if limit >= ceiling:
            return [], (f"gh listed {len(rows)} pull requests, as many as this reads at most ({ceiling}), "
                        "so some may be missing and none are returned")
        limit = min(limit * GROWTH, ceiling)


def _cell(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops pr-list",
                                 description="every pull request gh lists, or a reason and exit 1")
    ap.add_argument("--json", required=True, help="the fields, as gh pr list --json takes them")
    ap.add_argument("--repo", help="owner/name; without it, the repository of the working folder")
    ap.add_argument("--state", default="open")
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--lines", action="store_true",
                    help="one row per line, the fields in the order given, separated by spaces")
    a = ap.parse_args(argv)
    rows, why = read(a.json, a.repo, state=a.state, base=a.base, head=a.head)
    if why:
        print(f"pr-list: {why}", file=sys.stderr)
        return 1
    if a.lines:
        names = [n.strip() for n in a.json.split(",") if n.strip()]
        for r in rows:
            print(" ".join(_cell(r.get(n, "")) for n in names))
    else:
        print(json.dumps(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
