"""merge.py — merge a GitHub pull request only when every check on its current head has passed.

Waiting for checks and merging as two separate steps lets a pull request be merged while a check
is failing: the wait reads one moment, the merge happens at another, and a shortened log line can
hide a red job. This does both in one step through the gh CLI. It reads the checks from gh's JSON
(never a printed table), refuses on any check that did not pass and on a pull request with no
checks at all, and merges with --match-head-commit, so a push between the reading and the merge
makes GitHub refuse the merge instead of merging code nobody checked.

It merges only the head the pull request had when the command started. A push while it waits for the
checks ends it with exit 8 and nothing merged, because the new head is not what the person who typed
the command looked at. `--follow-head` merges whatever head is green at the end instead, as before.

    claude-ops merge 123                         # the repository of the current folder
    claude-ops merge 123 --repo owner/name --method squash --timeout 45m
    claude-ops merge 123 --repo owner/name --dependency-bump minor   # only a bot's dependency update
    claude-ops merge 12 34 56 --repo owner/name                      # several at once, in turn
    claude-ops merge 12 34 56 --repo owner/name --confirm-prod       # then wait for the deploy

`--method auto` uses the first of merge, squash and rebase the repository allows, so one command
serves repositories with different settings. When the branch refuses that way (a straight history, for
example), it takes the next one. `--dependency-bump patch|minor` refuses anything but a
bot's update of lockfiles and manifests within that level (dependency_bump.py), before any waiting.
`pull_request_commits` and `security_alerts` read what two more of that module's readings need, for
a caller that merges updates by itself: whose the commits are, and which open alerts an update closes.

Several numbers merge in turn (`cascade`): each is merged only when it is clean, and a pull request
that falls behind its base is brought up to date between merges, so a set of green pull requests
under a branch rule that requires them to be up to date merges one after another without a person.
`--confirm-prod` then waits for the last merge commit's own checks and for a deployment of it to
succeed.

The pull request and the checks on its head are read over GitHub's REST API (`read_pull_request`),
which has its own hourly allowance, so a used-up GraphQL allowance no longer stops the wait. A read
that GitHub refuses for its rate limit, or that gets no answer, is tried again at the next look and
never counts as a failed check. `wait_until_green` is the wait on its own, which `claude-ops checks`
uses (checks.py).

The same reading says whether GitHub can merge the pull request at all. One that conflicts with its base ends the
wait with exit 9, since no waiting changes that. One that is only behind a base that asks for up-to-date branches is
brought up to date, and the wait goes on for the checks of the commit that made.

Checks say what was true of the base they ran on. With `refresh_after_s` (two hours for the command), a pull request
whose checks began longer ago than that, and whose base has gained commits since, is brought up to date once and waits
for new checks. Otherwise the last line says how old the checks were and how many commits the base gained.

A repository on the approval list of the merge gate's settings (hooks/merge_gate.py) merges only when its approval command
says yes to the very head being merged. The gate's hook asks that command for the calls of a session. This asks it again right
before the merge, so a merge that a script starts is asked too. Without a settings file nothing is asked. A settings file
that is there and cannot be read, and a command that fails or does not answer, refuse the merge.

Exit codes: 0 merged, 2 checks still running at the timeout (or none reported), 3 a check did not
pass, 4 gh refused the merge or GitHub could not be read, 5 the pull request is not open, 6 not the
dependency update asked for, 8 its head moved while it waited, 9 it conflicts with its base,
11 its head is not approved. The cascade uses 0 all merged, 2 some
still not ready at the timeout, 3 one refused (a moved head among the reasons), 7 the production
confirmation did not pass.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time
from dataclasses import dataclass
from urllib.parse import quote

from . import dependency_bump
from . import dependency_bump as dependency_bump_mod

#: a check counts as passed only with one of these conclusions
PASSED = {"SUCCESS", "SKIPPED"}
#: a check whose result is not in yet
WAITING = {"", "PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}
#: a workflow run that has not finished
RUNNING = {"queued", "in_progress", "requested", "waiting", "pending", "action_required"}
METHODS = ("merge", "squash", "rebase", "auto")
#: GitHub's words when a branch refuses one way of merging that the repository's settings allow, because it wants a straight
#: history for example. Nothing was merged then, so `auto` goes on with the next way
NOT_THIS_WAY = {"merge": re.compile(r"\bmerge commits are not allowed\b", re.I),
                "squash": re.compile(r"\bsquash merges are not allowed\b", re.I),
                "rebase": re.compile(r"\brebase merges are not allowed\b", re.I)}
#: the fields of a pull request as gh prints them, which `read_pull_request` gives in the same shape;
#: the dependency gate reads the rest through gh
FIELDS = "headRefOid,state,statusCheckRollup,mergeCommit,baseRefName"
GATE_FIELDS = FIELDS + ",title,body,author,files,url"
#: a refused read that is GitHub's rate limit: its words for the hourly and the secondary limits, a 429,
#: or the header that says no requests are left
RATE_LIMITED = re.compile(r"rate limit|abuse detection|HTTP 429|x-ratelimit-remaining:\s*0(?!\d)", re.IGNORECASE)
#: the HTTP status of a refused call, as gh prints it (`gh: Not Found (HTTP 404)`) or in the answer's body
HTTP_STATUS = re.compile(r'\(HTTP (\d{3})\)|"status":\s*"?(\d{3})')
#: statuses that a later read cannot change: no access, no such pull request or repository, a bad request
FINAL = {401, 403, 404, 410, 422}
#: but once a wait has read a pull request, one such answer is more likely a slip of GitHub's than the truth, so it
#: takes this many looks in a row that end that way
REFUSED_LOOKS = 3
#: the exits of a pull request that conflicts with its base, and of one behind it (the second never leaves this module)
CONFLICT, BEHIND = 9, 10
#: the exit of a pull request whose head the approval command did not approve
NOT_APPROVED = 11


def _gh(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, env=env)


def _one(check: dict) -> tuple[str, str, str]:
    """Pure. (name, "passed" | "waiting" | "failed", the result in one word) for one rollup entry.
    Check runs carry status and conclusion, commit statuses carry state."""
    name = check.get("name") or check.get("context") or "?"
    if "state" in check and "conclusion" not in check:            # a commit status
        state = (check.get("state") or "").upper()
        if state in WAITING:
            return name, "waiting", state.lower()
        return name, "passed" if state == "SUCCESS" else "failed", state.lower()
    if (check.get("status") or "").upper() != "COMPLETED":
        return name, "waiting", ((check.get("status") or "").lower() or "pending")
    result = (check.get("conclusion") or "").upper()
    return name, "passed" if result in PASSED else "failed", (result.lower() or "none")


def verdict(rollup: list[dict]) -> tuple[str, list[str]]:
    """Pure. ("passed" | "waiting" | "failed" | "none", the checks that hold it up), from gh's
    statusCheckRollup. A check that did not pass is named with its result, so a caller can say
    which one and why.

    A conclusion this function does not count as passed stops the merge, `neutral` included. Some
    scanners report a real finding that way, and a merge is the one moment where the cautious
    reading is the right one. The message a caller builds carries the check's own words, so a
    finding can be told apart from a check that had nothing to do."""
    if not rollup:
        return "none", []
    waiting, bad = [], []
    for check in rollup:
        name, state, result = _one(check)
        if state == "waiting":
            waiting.append(name)
        elif state == "failed":
            bad.append(f"{name}: {result}")
    if bad:
        return "failed", bad
    if waiting:
        return "waiting", waiting
    return "passed", []


def failed_names(rollup: list[dict]) -> list[str]:
    """Pure. The bare names of the checks that did not pass."""
    return [name for check in rollup for name, state, _ in [_one(check)] if state == "failed"]


def still_running(rollup: list[dict]) -> list[str]:
    """Pure. The names of the checks whose result is not in yet."""
    return [name for check in rollup for name, state, _ in [_one(check)] if state == "waiting"]


def _run_id(check: dict) -> int | None:
    """Pure. The check run's id for one rollup entry, or None. A GitHub Actions job's details
    address ends in /job/<id>, and that number is the check run's id. Another app's address is its
    own page and names no run, so it gives None."""
    if check.get("databaseId"):
        return int(check["databaseId"])
    m = re.search(r"/job/(\d+)$", check.get("detailsUrl") or "")
    return int(m.group(1)) if m else None


@dataclass(frozen=True)
class Unreadable:
    """A read GitHub did not answer. `retry` is True when a later read can succeed (a rate limit, a
    server error, no answer at all) and False when it cannot (no such pull request, no access).
    `rate_limited` says the refusal was GitHub's rate limit. Never a failed check."""
    reason: str
    retry: bool
    rate_limited: bool = False


def _refused(r: subprocess.CompletedProcess, what: str) -> Unreadable:
    """Pure. Why gh could not read `what`, and whether a later read can succeed. gh exits 1 both for a
    refusal and for a call that got no answer, so the words it printed decide which this was."""
    err, out = (r.stderr or "").strip(), (r.stdout or "").strip()
    words = " ".join((err or out or f"gh exited {r.returncode}").split())[:300]
    both = f"{err}\n{out}"
    if RATE_LIMITED.search(both):
        return Unreadable(f"GitHub's rate limit refused the read of {what} ({words})", True, True)
    m = HTTP_STATUS.search(both)
    if m and int(m.group(1) or m.group(2)) in FINAL:
        return Unreadable(f"GitHub refused the read of {what} ({words})", False)
    return Unreadable(f"could not read {what} ({words})", True)


def _pages(text: str) -> list | None:
    """Pure. Each JSON value gh api --paginate printed, one a page and back to back, or None when one
    is not JSON."""
    pages, at, dec = [], 0, json.JSONDecoder()
    try:
        while True:
            while at < len(text) and text[at].isspace():
                at += 1
            if at >= len(text):
                return pages
            page, at = dec.raw_decode(text, at)
            pages.append(page)
    except ValueError:
        return None


def _listed(gh, path: str, key: str, what: str) -> list[dict] | Unreadable:
    """The entries under `key` on every page of the REST list at `path`, or why they could not be read."""
    r = gh(["api", path, "--paginate"])
    if r.returncode != 0:
        return _refused(r, what)
    pages = _pages(r.stdout or "")
    if pages is None or not all(isinstance(page, dict) for page in pages):
        return Unreadable(f"GitHub's answer for {what} was not a list of pages", True)
    return [entry for page in pages for entry in (page.get(key) or [])]


def _rows(gh, path: str, what: str) -> list[dict] | Unreadable:
    """Every entry of the REST list at `path`, whose pages are plain lists, or why it could not be read."""
    r = gh(["api", path, "--paginate"])
    if r.returncode != 0:
        return _refused(r, what)
    pages = _pages(r.stdout or "")
    if pages is None or not all(isinstance(page, list) for page in pages):
        return Unreadable(f"GitHub's answer for {what} was not a list", True)
    return [entry for page in pages for entry in page]


#: the most commits GitHub's REST API lists for one pull request
COMMITS_LISTED = 250


def pull_request_commits(number: str, repo: str | None = None, *, gh=None,
                         env: dict | None = None) -> list[dict] | Unreadable:
    """Every commit of the pull request as GitHub's REST API lists it, oldest first, or why they could
    not be read. `dependency_bump.commits_refusal` reads the answer. GitHub lists COMMITS_LISTED
    commits at most, so a pull request with that many is unreadable: the rest cannot be seen."""
    gh = gh or (lambda a: _gh(a, env))
    what = f"the commits of pull request {number}"
    rows = _rows(gh, f"repos/{_rest_where(repo)}/pulls/{number}/commits?per_page=100", what)
    if not isinstance(rows, Unreadable) and len(rows) >= COMMITS_LISTED:
        return Unreadable(f"GitHub lists only the first {COMMITS_LISTED} of {what}", False)
    return rows


def security_alerts(repo: str | None = None, *, gh=None, env: dict | None = None) -> list[dict] | Unreadable:
    """The repository's open Dependabot alerts as GitHub's REST API lists them, or why they could not
    be read (alerts are off for the repository, or the login may not read them).
    `dependency_bump.fixes` reads the answer."""
    gh = gh or (lambda a: _gh(a, env))
    return _rows(gh, f"repos/{_rest_where(repo)}/dependabot/alerts?state=open&per_page=100",
                 "the repository's open security alerts")


def _all_runs(repo: str | None, sha: str, gh) -> list[dict] | None:
    """Every check run on `sha`, across all pages, or None when they cannot be read."""
    where = _name_with_owner(repo, gh)
    if not (where and sha):
        return None
    runs = _listed(gh, f"repos/{where}/commits/{sha}/check-runs?per_page=100", "check_runs", "the check runs")
    return None if isinstance(runs, Unreadable) else runs


def rollup_of(runs: list[dict], statuses: list[dict]) -> list[dict]:
    """Pure. A commit's check runs and commit statuses as the REST API lists them, in the shape of gh's
    statusCheckRollup, so `verdict`, `gate_blockers` and `why_not_merged` read them unchanged. A check
    run keeps its id as `databaseId`, which is how `run_words` finds its own words.

    Only the statuses themselves are kept. The combined status's own `state` is "pending" for a commit
    that has no status at all, so reading it would hold every pull request whose checks are all check
    runs."""
    out = [{"__typename": "CheckRun", "name": r.get("name") or "",
            "status": (r.get("status") or "").upper(), "conclusion": (r.get("conclusion") or "").upper(),
            "databaseId": r.get("id"), "detailsUrl": r.get("details_url") or "",
            "startedAt": r.get("started_at") or "", "completedAt": r.get("completed_at") or ""}
           for r in runs]
    out += [{"__typename": "StatusContext", "context": s.get("context") or "",
             "state": (s.get("state") or "").upper(), "targetUrl": s.get("target_url") or "",
             "createdAt": s.get("created_at") or "",
             "description": s.get("description") or ""}
            for s in statuses]
    return out


def _rest_where(repo: str | None) -> str:
    """`repo`, or gh api's own placeholders, which gh fills from the current folder's repository (or
    GH_REPO) without the GraphQL query `gh repo view` makes."""
    return repo or "{owner}/{repo}"


def read_pull_request(number: str, repo: str | None, gh, *, checks: bool = True) -> dict | Unreadable:
    """The pull request and every check on its head, read over GitHub's REST API, or why it could not
    be read.

    The answer has the fields `gh pr view --json FIELDS` gives (`state` OPEN, CLOSED or MERGED,
    `headRefOid`, `baseRefName`, `mergeCommit`, `statusCheckRollup`). gh pr view reads them through
    GraphQL, whose hourly allowance is separate from REST's and can be used up while REST still has
    room, and a refusal there is an exit of 1 like any other. Here a refusal comes back as an
    Unreadable, never as a check that failed.

    The checks are read for the head this same reading returned, never for the merge commit GitHub
    also names on an open pull request. Three calls (the pull request, its head's check runs on every
    page, and its head's commit statuses), or one with `checks=False`.

    `mergeable` (MERGEABLE, CONFLICTING or UNKNOWN) and `mergeStateStatus` (CLEAN, BEHIND, DIRTY, ...) are what GitHub
    says of merging it into its base, in the words gh uses. UNKNOWN is a head it has not worked out yet."""
    where = _rest_where(repo)
    r = gh(["api", f"repos/{where}/pulls/{number}"])
    if r.returncode != 0:
        return _refused(r, f"pull request {number}")
    try:
        got = json.loads(r.stdout)
        head, base = got["head"]["sha"], got["base"]["ref"]
    except (ValueError, KeyError, TypeError):
        return Unreadable(f"GitHub's answer for pull request {number} was not a pull request", True)
    merged = bool(got.get("merged") or got.get("merged_at"))
    pr = {"state": "MERGED" if merged else ("OPEN" if got.get("state") == "open" else "CLOSED"),
          "headRefOid": head, "baseRefName": base,
          "mergeCommit": {"oid": got.get("merge_commit_sha") or ""} if merged else None,
          "mergeable": {True: "MERGEABLE", False: "CONFLICTING"}.get(got.get("mergeable"), "UNKNOWN"),
          "mergeStateStatus": str(got.get("mergeable_state") or "unknown").upper(),
          "statusCheckRollup": []}
    if not checks:
        return pr
    runs = _listed(gh, f"repos/{where}/commits/{head}/check-runs?per_page=100", "check_runs",
                   f"the check runs on {head[:12]}")
    if isinstance(runs, Unreadable):
        return runs
    statuses = _listed(gh, f"repos/{where}/commits/{head}/status?per_page=100", "statuses",
                       f"the commit statuses on {head[:12]}")
    if isinstance(statuses, Unreadable):
        return statuses
    pr["statusCheckRollup"] = rollup_of(runs, statuses)
    return pr


def _said(run_: dict) -> str:
    output = run_.get("output") or {}
    title = (output.get("title") or "").strip()
    summary = (output.get("summary") or "").strip()
    first = next((line.strip(" #").strip() for line in summary.splitlines() if line.strip()), "")
    return ". ".join(part for part in (title, first) if part)


def _newest(runs: list[dict]) -> dict:
    return max(runs, key=lambda r: (r.get("completed_at") or "", r.get("started_at") or "", r.get("id") or 0))


def run_words(repo: str | None, sha: str, entries: list[dict], gh) -> list[str]:
    """Pure in its matching. What each rollup entry in `entries` said, in the same order ("" where
    it said nothing or could not be read).

    A check run reports a title and a summary of its own, and neither is in the rollup, so they are
    read from the commit's check runs. They are the difference between "the scan is neutral" and the
    scan's own "1 secret uncovered". They only make a message better, so a failed read never raises.

    Each entry is matched to its own check run by id (`_run_id`), so when one name belongs to two
    runs, a failed run is shown with its own words and never with the words of the run that
    passed beside it. An entry without an id falls back to the newest run of its name."""
    if not entries:
        return []
    runs = _all_runs(repo, sha, gh) or []
    by_id = {r.get("id"): r for r in runs if r.get("id") is not None}
    out = []
    for e in entries:
        rid = _run_id(e)
        run_ = by_id.get(rid) if rid is not None else None
        if run_ is None and rid is None:
            name = e.get("name") or e.get("context")
            mine = [r for r in runs if r.get("name") == name]
            run_ = _newest(mine) if mine else None
        out.append(_said(run_) if run_ else "")
    return out


def required_checks(repo: str | None, base: str, gh) -> list[str] | None:
    """The check names the base branch requires, or None when they cannot be read.

    A branch without protection, and a token without the right to read it, both answer nothing, and
    neither means the branch requires nothing. None says "unknown", so a caller gates on the runs
    in flight instead of trusting a short list."""
    where = _name_with_owner(repo, gh)
    if not (where and base):
        return None
    r = gh(["api", f"repos/{where}/branches/{base}/protection/required_status_checks"])
    if r.returncode != 0:
        return None
    try:
        got = json.loads(r.stdout)
    except ValueError:
        return None
    names = [c.get("context") for c in (got.get("checks") or []) if c.get("context")]
    return names or list(got.get("contexts") or [])


def workflow_runs(repo: str | None, sha: str, gh) -> list[dict] | None:
    """The workflow runs GitHub has for a commit, whatever started them, or None when they could not be read."""
    where = _name_with_owner(repo, gh)
    if not (where and sha):
        return None
    r = gh(["api", f"repos/{where}/actions/runs?head_sha={sha}&per_page=100"])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout).get("workflow_runs") or []
    except (ValueError, AttributeError):
        return None


def workflows_never_started(repo: str | None, sha: str, gh) -> bool:
    """Whether the repository has active workflows and none of them ran on this commit. GitHub starts no pull_request
    workflow while a pull request conflicts with its base, so there the checks of other apps can all be green with no
    test run at all. False when either list could not be read."""
    if workflow_runs(repo, sha, gh) != []:
        return False
    r = gh(["api", f"repos/{_name_with_owner(repo, gh)}/actions/workflows?per_page=100"])
    try:
        return r.returncode == 0 and any(w.get("state") == "active" for w in json.loads(r.stdout).get("workflows") or [])
    except (ValueError, AttributeError):
        return False


def runs_in_flight(repo: str | None, sha: str, gh) -> list[str]:
    """The workflow runs on this head that have not finished, as "<name> (<status>)".

    This is the check that does not depend on a repository having protection rules. A run exists
    from the moment the platform creates it, which is a little before its checks appear on the pull
    request, so a run listed here is work the pull request has not reported yet."""
    out = []
    for run_ in workflow_runs(repo, sha, gh) or []:
        status = (run_.get("status") or "").lower()
        if status in RUNNING:
            out.append(f"{run_.get('name') or run_.get('display_title') or 'a workflow'} ({status})")
    return out


def gate_blockers(rollup: list[dict], repo: str | None, base: str, sha: str, gh) -> list[str]:
    """Why this head is not ready to merge although every check it reported has passed.

    A pull request reports the checks that exist, and nothing about the ones still being created.
    One fast check that goes green on a new head therefore reads as "everything passed" for the few
    seconds before the slow one appears. Two readings close that window. The runs on the head name
    work that has not finished, whether or not its checks exist yet, and the base branch's required
    checks name work that must report at all."""
    blockers = list(runs_in_flight(repo, sha, gh))
    reported = {c.get("name") or c.get("context") for c in rollup}
    for name in required_checks(repo, base, gh) or []:
        if name not in reported:
            blockers.append(f"{name} is required on {base} and has not reported")
    return blockers


def why_not_merged(rollup: list[dict], repo: str | None, sha: str, gh) -> str:
    """The reason a merge stopped, in the checks' own words where they gave any, and naming the
    checks that had not finished, so a caller is not left thinking the finished ones are the whole
    story. Each failed check is shown with the words of its own run (see `run_words`)."""
    failed = [c for c in rollup if _one(c)[1] == "failed"]
    words = run_words(repo, sha, failed, gh)
    parts = []
    for check, said in zip(failed, words):
        name, _, result = _one(check)
        item = f"{name}: {result}"
        parts.append(f"{item} ({said})" if said else item)
    message = "not every check passed: " + "; ".join(parts)
    running = still_running(rollup)
    if running:
        message += f". Still running, so it was not waited out: {', '.join(running)}"
    return message


def _view(number: str, repo: str | None, gh, fields: str = FIELDS) -> dict:
    args = ["pr", "view", str(number), "--json", fields]
    r = gh(args + (["--repo", repo] if repo else []))
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    return json.loads(r.stdout)


def pull_request(number: str, repo: str | None = None, *, fields: str = GATE_FIELDS, gh=None,
                 env: dict | None = None) -> dict:
    """The pull request as gh prints it, with `fields`. Raises RuntimeError when gh cannot read it.
    `env` is the environment gh runs with (it needs HOME for its login)."""
    return _view(number, repo, gh or (lambda a: _gh(a, env)), fields)


def allowed_methods(repo: str | None, gh) -> list[str]:
    """The merge methods the repository allows, in this module's order of preference."""
    args = ["repo", "view", "--json", "mergeCommitAllowed,squashMergeAllowed,rebaseMergeAllowed"]
    r = gh(args + ([repo] if repo else []))
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    got = json.loads(r.stdout)
    keys = (("merge", "mergeCommitAllowed"), ("squash", "squashMergeAllowed"), ("rebase", "rebaseMergeAllowed"))
    return [m for m, k in keys if got.get(k)]


def not_approved(number: str, repo: str | None, head: str, gh, env: dict | None = None) -> str:
    """Why this head may not be merged by the approval lists of this machine (hooks/merge_gate.py `gates`), or "". The
    repository is asked for by the name GitHub gives it, because an old name still reaches a renamed one and would be on no
    list."""
    from .hooks import merge_gate   # noqa: PLC0415 - the hooks read a good part of the package, and only a merge asks
    try:
        found = merge_gate.gates(env)
    except merge_gate.Unreadable as e:
        return f"{e}, so nothing says whether this merge needs an approval"
    if not found:
        return ""
    r = gh(["api", f"repos/{_rest_where(repo)}", "--jq", ".full_name"])
    name = r.stdout.strip() if r.returncode == 0 else ""
    if "/" not in name:
        return f"GitHub did not say which repository this is ({(r.stderr or r.stdout or '').strip()[:200]}), so nothing says whether it needs an approval"
    return merge_gate.unapproved_merge({name, repo or name}, int(number), head, found, env)


def merge_when_green(number: str, repo: str | None = None, *, method: str = "merge",
                     timeout_s: float = 1800, poll_s: float = 20, settle_s: float = 60,
                     allow_no_checks: bool = False, dependency_bump: str | None = None,
                     dependency_bots=None, dependency_follow: bool = False,
                     expect_head: str | None = None, follow_head: bool = False, update_behind: bool = False,
                     refresh_after_s: float | None = None, now=time.time,
                     gh=None, env: dict | None = None, sleep=time.sleep,
                     clock=time.monotonic) -> tuple[int, str]:
    """Wait for every check on the pull request's head, then merge it if all passed.

    Returns (exit code, what happened). A pull request reports the checks that exist, so a head
    whose fast check has gone green while its slow one is still being created reads as "everything
    passed". The gate therefore asks for more than the rollup. No workflow run on the head may be
    unfinished, every check the base branch requires must have reported where that list can be
    read, and the whole picture must still hold `settle_s` later, because a run is created a moment
    after a push. The cost is one `settle_s` before a merge, and it is what stops an untested head
    reaching the base branch.

    `settle_s` is also how long "no checks yet" counts as waiting. `dependency_bump` ("patch" or
    "minor") merges only a bot's update of lockfiles and manifests within that level, read once
    before any waiting. `dependency_follow` is dependency_bump.review's `follow`.

    It merges only `expect_head`, or the head of its first look when that is None: a head that moves
    while it waits returns 8 with nothing merged. `follow_head` merges the head green at the end.

    A pull request that conflicts with its base returns 9. `update_behind` brings one that is only behind its base up
    to date (`gh pr update-branch`) and waits for the checks of the commit that made, which must sit on the head it
    may merge. It writes to the pull request's branch, so a caller asks for it. `timeout_s` covers all of it. The line it
    returns then names both commits, the one it was asked for and the one it merged.

    The head it is about to merge, an updated one too, has to be approved where the merge gate's settings ask for that
    (`not_approved`), and ends with 11 otherwise.

    `refresh_after_s` does the same, once, for a green pull request whose checks began longer ago than that when its
    base has gained commits since (see `_base_moved`). A time that cannot be read counts as old. When the base moves
    again during the new checks it merges and says so. An update of either kind is merged only when it left the pull
    request's own change as it was (`change_of`), and ends with 8 otherwise. `now` is the time of day in seconds.

    The wait is `wait_until_green`, which reads over REST and waits out a rate limit."""
    if method not in METHODS:
        return 2, f"method is one of {', '.join(METHODS)}"
    if gh is None:
        gh = lambda a: _gh(a, env)   # noqa: E731 - the default gh, with the caller's environment
    if dependency_bump is not None:
        try:
            pr = _view(number, repo, gh, GATE_FIELDS)
            diff = _diff(number, repo, gh)
        except RuntimeError as e:
            return 4, f"could not read the pull request: {e}"
        gate = dependency_bump_review(pr, dependency_bump, diff,
                                      dependency_bots or dependency_bump_mod.UPDATERS, follow=dependency_follow)
        if not gate.ok:
            return 6, "not merged on its own: " + gate.reason
    others: list[str] = []                 # the ways that are left when the branch refuses the first one
    if method == "auto":
        try:
            allowed = allowed_methods(repo, gh)
        except RuntimeError as e:
            return 4, f"could not read the repository's merge methods: {e}"
        if not allowed:
            return 4, "the repository allows no merge method gh knows"
        method, *others = allowed
    end = clock() + timeout_s
    asked = ""                             # the head it was asked to merge, once an update put another one on top
    why = ""                               # why old checks were refreshed, which it does only once
    aged = ""                              # what the last line says of the checks it merged on
    while True:
        code, said, pr = wait_until_green(number, repo, timeout_s=max(0.0, end - clock()), poll_s=poll_s,
                                          settle_s=settle_s, allow_no_checks=allow_no_checks,
                                          expect_head=expect_head, follow_head=follow_head,
                                          stop_behind=update_behind, gh=gh, sleep=sleep, clock=clock)
        if code not in (0, BEHIND):
            break
        if code == 0 and refresh_after_s is None:
            break
        if code == 0:
            moved = _base_moved(repo, pr, gh, now())
            if isinstance(moved, Unreadable) and moved.retry:
                sleep(poll_s)                  # one failed read must not throw away the wait for the checks
                moved = _base_moved(repo, pr, gh, now())
            if isinstance(moved, Unreadable):
                return 4, f"not merged: it could not be read whether the base moved since the checks: {moved.reason}"
            aged = moved.said if moved.commits else ""
            if not moved.commits or why or (moved.age_s is not None and moved.age_s <= refresh_after_s):
                break
            why = moved.said
        asked = asked or pr["headRefOid"]
        code, said, expect_head = _bring_up_to_date(number, repo, pr["headRefOid"], pr["baseRefName"], end=end,
                                                    poll_s=poll_s, gh=gh, sleep=sleep, clock=clock)
        if code != 0:
            if code == 4 and why:
                said += (". When a person has looked at it, a longer --refresh-checks-after (refresh_after_s) merges it on "
                         "the checks it has")
            break
    if code != 0:
        return code, f"{said}. It was not merged on its old checks: {why}" if why else said
    head = pr["headRefOid"]
    if (unapproved := not_approved(number, repo, head, gh, env)):
        return NOT_APPROVED, f"not merged: {unapproved}"
    while True:
        r = gh(["pr", "merge", str(number), f"--{method}", "--match-head-commit", head]
               + (["--repo", repo] if repo else []))
        if r.returncode == 0 or not others or not NOT_THIS_WAY[method].search(r.stderr or r.stdout or ""):
            break
        method = others.pop(0)
    if r.returncode != 0:
        return 4, f"gh refused the merge: {(r.stderr or r.stdout).strip()[:300]}"
    after = read_pull_request(number, repo, gh, checks=False)
    if isinstance(after, Unreadable):
        return 4, f"merged, but could not read it back: {after.reason}"
    if after.get("state") != "MERGED":
        return 4, f"gh said it merged, but the pull request is {(after.get('state') or '').lower()}"
    oid = (after.get("mergeCommit") or {}).get("oid", "")
    said = f"merged {head[:12]} as {oid[:12]} ({method}), every check on it passed"
    if asked and asked != head:
        said += f". It was asked for {asked[:12]}, and {head[:12]} is that commit brought up to date with its base"
    if why:
        said += f", because {why}"
    if aged:
        said += f". {'After that, ' if why else ''}{aged}"
    return 0, said


@dataclass(frozen=True)
class Moved:
    """How old the checks of a pull request are (None when a time could not be read), how many commits its base gained
    after they began, and both in words."""
    age_s: float | None
    commits: int
    said: str


def _began(rollup: list[dict]) -> float | None:
    """Pure. When the first of these checks began, in seconds, or None when the time of one cannot be read."""
    out = []
    for c in rollup:
        try:
            at = dt.datetime.fromisoformat((c.get("startedAt") or c.get("createdAt") or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        if at.tzinfo is None:
            return None
        out.append(at.timestamp())
    return min(out, default=None)


def _base_moved(repo: str | None, pr: dict, gh, now: float) -> Moved | Unreadable:
    """What the pull request's base gained since its checks began. Without a readable time it is every commit that the
    base has and the head lacks. A pull request without checks has none that could be old."""
    rollup, base, where = pr.get("statusCheckRollup") or [], pr.get("baseRefName") or "", _rest_where(repo)
    if not rollup:
        return Moved(0.0, 0, "")
    began = _began(rollup)
    if began is None:
        r = gh(["api", f"repos/{where}/compare/{pr['headRefOid']}...{quote(base, safe='/')}?per_page=100"])
        read = lambda got: list(reversed(got["commits"]))   # noqa: E731 - the comparison lists the oldest first
    else:
        since = dt.datetime.fromtimestamp(began, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = gh(["api", f"repos/{where}/commits?sha={quote(base, safe='')}&since={since}&per_page=100"])
        read = list
    if r.returncode != 0:
        return _refused(r, f"the commits on {base}")
    try:
        gained = read(json.loads(r.stdout))
        newest = f"{gained[0]['sha'][:12]} ({gained[0]['commit']['message'].splitlines()[0][:80]})" if gained else ""
    except (ValueError, KeyError, TypeError, IndexError):
        return Unreadable(f"GitHub's answer for the commits on {base} was not a list of commits", True)
    age = None if began is None else max(0.0, now - began)
    old = "nobody can say when its checks began" if age is None else f"its checks began {_ago(age)} earlier"
    n = f"{len(gained)}{' or more' if len(gained) >= 100 else ''} commit{'s' if len(gained) != 1 else ''}"
    return Moved(age, len(gained), f"{old}, and {base} gained {n} {'it lacks' if age is None else 'since'}, the newest {newest}")


def _ago(seconds: float) -> str:
    hours, minutes = divmod(int(seconds // 60), 60)
    words = [f"{n} {what}{'s' if n != 1 else ''}" for n, what in ((hours, "hour"), (minutes, "minute")) if n]
    return " ".join(words) or "less than a minute"


def change_of(diff: str) -> str:
    """Pure. A diff without its line numbers and blob ids, so the same change on a newer base reads the same."""
    return "\n".join("@@" if line.startswith("@@ ") else line for line in diff.splitlines() if not line.startswith("index "))


def _change_at(repo: str | None, base: str, head: str, gh) -> str | None:
    """What `head` changes against `base`, as `change_of` reads it, or None when GitHub does not give the diff."""
    r = gh(["api", f"repos/{_rest_where(repo)}/compare/{quote(base, safe='/')}...{head}",
            "-H", "Accept: application/vnd.github.diff"])
    return change_of(r.stdout) if r.returncode == 0 else None


def _bring_up_to_date(number: str, repo: str | None, head: str, base: str, *, end: float, poll_s: float, gh,
                      sleep, clock) -> tuple[int, str, str]:
    """Merge the base into the pull request's branch, and wait until GitHub names the new head. Returns (0, "", the new
    head) when its first parent is `head` and it changes the same as `head` did, else (4 or 8 or 2, why, "")."""
    before = _change_at(repo, base, head, gh)
    if before is None:
        return 4, "it has to be brought up to date, and GitHub did not give its diff to compare, so nothing was changed", ""
    r = gh(["pr", "update-branch", str(number)] + (["--repo", repo] if repo else []))
    if r.returncode != 0:
        return 4, f"it is behind its base and could not be brought up to date ({(r.stderr or r.stdout).strip()[:200]})", ""
    while True:
        pr = read_pull_request(number, repo, gh, checks=False)
        now = "" if isinstance(pr, Unreadable) else pr.get("headRefOid") or ""
        if now and now != head:
            if first_parent(repo, now, gh) == head:
                if _change_at(repo, base, now, gh) == before:
                    return 0, "", now
                return 8, (f"bringing it up to date altered the change itself ({now[:12]} is not what {head[:12]} was), "
                           "so it needs a new approval and nothing was merged"), ""
            return 8, (f"its head moved from {head[:12]} to {now[:12]} while it was brought up to date, so nothing was "
                       "merged. Run it again to merge the new head"), ""
        if clock() >= end:
            return 2, "it was brought up to date, and its new head was not there at the timeout", ""
        sleep(poll_s)


def wait_until_green(number: str, repo: str | None = None, *, timeout_s: float = 1800, poll_s: float = 20,
                     settle_s: float = 60, allow_no_checks: bool = False, expect_head: str | None = None,
                     follow_head: bool = False, need_open: bool = True, give_up_without_checks: bool = True,
                     stop_behind: bool = False,
                     gh=None, env: dict | None = None, sleep=time.sleep,
                     clock=time.monotonic) -> tuple[int, str, dict | None]:
    """Wait until every check on the pull request's head has passed, nothing more is coming, and that
    has held for `settle_s`. Returns (exit code, what happened, the pull request as last read, or None).

    The codes are merge's own. 0 green (the pull request is the reading to merge), 2 not ready at the
    timeout, 3 a check did not pass, 4 GitHub could not be read, 5 not open (only with `need_open`),
    8 the head moved (only without `follow_head`), 9 it conflicts with its base.

    With `need_open`, a wait that means to merge, a conflict ends it whatever the checks say. Without it, a wait for the
    checks alone, a conflict counts only when the checks say "passed" or nothing and no workflow of the repository ran on
    the head (`workflows_never_started`), because then the tests never ran. Two looks in a row must see it, as with a
    failed check. `stop_behind` returns BEHIND for a pull request behind its base, for merge_when_green to update it.

    Each look is one `read_pull_request`. A read refused for the rate limit, or one that got no answer,
    is tried again at the next look and only ends the wait at the timeout, with 4. A refusal no later
    read can change (no such pull request, no access) ends it at once, with 4. After a look that could be read it takes
    REFUSED_LOOKS of them in a row, since GitHub now and then answers 404 for a commit it named a moment before. A look
    that could not be read restarts `settle_s`, since it saw nothing that could hold.

    A failed check ends the wait only when a second look, `poll_s` later, reads the same head and still a
    failure. For a few seconds after a push GitHub can answer with the commit before it, whose checks have
    long ended, and a wait started at once would report that commit's failure as the new one's. The second
    look costs a real failure one `poll_s`, and nothing is waited for once the timeout has passed.

    "Passed" means more than the reported checks passing (see `merge_when_green` and `gate_blockers`).
    With `give_up_without_checks` a head that reports no checks after `settle_s` ends with 2; without it
    the wait goes on to the timeout, for a caller that starts waiting before any check exists."""
    gh = gh or (lambda a: _gh(a, env))
    where = _rest_where(repo)
    t0 = clock()
    ready_at = None
    failed_head = None                     # the head the last look saw fail
    conflict_head = None                   # and the one it saw in conflict with the base
    read_once, refusals = False, 0
    pinned = None if follow_head else expect_head
    while True:
        pr = read_pull_request(number, repo, gh)
        waited = clock() - t0
        if isinstance(pr, Unreadable):
            ready_at = None
            refusals = 0 if pr.retry else refusals + 1
            if refusals >= (REFUSED_LOOKS if read_once else 1):
                return 4, f"could not read the pull request: {pr.reason}", None
            if waited >= timeout_s:
                return 4, f"GitHub could not be read until the timeout: {pr.reason}", None
            sleep(poll_s)
            continue
        read_once, refusals = True, 0
        if need_open and pr.get("state") != "OPEN":
            return 5, f"the pull request is {(pr.get('state') or 'unknown').lower()}, not open", pr
        head = pr.get("headRefOid") or ""
        if not follow_head:
            pinned = pinned or head
            if head and head != pinned:
                return 8, (f"its head moved from {pinned[:12]} to {head[:12]} while this waited, so nothing was "
                           "merged. Run it again to merge the new head"), pr
        rollup = pr.get("statusCheckRollup") or []
        state, names = verdict(rollup)
        if state == "failed":
            if head == failed_head or waited >= timeout_s:
                return 3, why_not_merged(rollup, where, head, gh), pr
            failed_head, ready_at = head, None
            sleep(poll_s)
            continue
        failed_head = None
        if pr.get("state") == "OPEN" and pr.get("mergeable") == "CONFLICTING" and (
                need_open or (state in ("passed", "none") and workflows_never_started(where, head, gh))):
            if head == conflict_head or waited >= timeout_s:
                return CONFLICT, conflict_words(pr, len(rollup), need_open), pr
            conflict_head, ready_at = head, None
            sleep(poll_s)
            continue
        conflict_head = None
        if stop_behind and pr.get("mergeStateStatus") == "BEHIND":
            return BEHIND, "behind its base", pr
        if state == "passed" or (state == "none" and allow_no_checks and waited >= settle_s):
            blockers = gate_blockers(rollup, where, pr.get("baseRefName") or "", head, gh)
            if blockers:
                ready_at = None
                if waited >= timeout_s:
                    return 2, "not ready at the timeout: " + "; ".join(blockers), pr
                sleep(poll_s)
                continue
            if ready_at is None:
                ready_at = clock()         # read it again after settle_s, in case more is coming
            if clock() - ready_at >= settle_s:
                return 0, f"every check on {head[:12]} passed", pr
            if waited >= timeout_s:
                return 2, "the checks passed but had not settled at the timeout", pr
            sleep(poll_s)
            continue
        ready_at = None
        if state == "none" and give_up_without_checks and waited >= settle_s and not allow_no_checks:
            return 2, "no checks were reported on its head (pass --allow-no-checks to merge anyway)", pr
        if waited >= timeout_s:
            if state == "none":
                return 2, f"no checks were reported on {head[:12]} by the timeout", pr
            return 2, "checks still running at the timeout: " + ", ".join(names), pr
        sleep(poll_s)


def conflict_words(pr: dict, checks: int, to_merge: bool) -> str:
    """Pure. Why a pull request in conflict with its base ends a wait, and what helps."""
    base, head = pr.get("baseRefName") or "its base", (pr.get("headRefOid") or "")[:12]
    helps = f"Merge {base} into its branch, or rebase it, and run this again"
    if to_merge:
        return f"it conflicts with {base}, so GitHub cannot merge it. {helps}"
    seen = f"only {checks} check(s) of other apps ran on it" if checks else "nothing ran on it"
    return (f"{head} conflicts with {base}, and GitHub starts no pull request workflow while it does. None of this "
            f"repository's workflows ran on {head}, {seen}. {helps}")


def _diff(number: str, repo: str | None, gh) -> str:
    r = gh(["pr", "diff", str(number)] + (["--repo", repo] if repo else []))
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    return r.stdout


def dependency_bump_review(pr: dict, up_to: str, diff: str | None = None,
                           bots=dependency_bump.UPDATERS, *, follow: bool = False) -> dependency_bump.Verdict:
    """The gate `--dependency-bump` applies, over a pull request read with GATE_FIELDS. `follow` is
    dependency_bump.review's."""
    return dependency_bump.review_pr(pr, up_to=up_to, diff=diff, bots=bots, follow=follow)


def decision_comment(merged: bool, reason: str) -> str:
    """Pure. One short, public line to leave on a dependency pull request once a program has decided
    it, so a reader sees the outcome and why on the pull request itself rather than nowhere. `merged`
    is True when it was merged on its own, False when it was held for a maintainer. `reason` is shown
    as given, as the rest of that one sentence, so a caller passes a reason written for the public (the
    ones `review` and `verdict` return are); never an internal note. Only a name that starts with @ is changed: it goes into code
    marks, because GitHub reads the scope of `@types/node` as a person and notifies the account of that
    name."""
    head = "Auto-merged" if merged else "Auto-merge held"
    reason = _MENTION.sub(lambda m: m.group(0) if m.group(1) is None else f"`{m.group(1)}`",
                          (reason or "").strip().rstrip("."))
    return f"{head}, {reason}." if reason else f"{head}."


#: a stretch of code, left as it is, or a name GitHub would read as a mention (an address such as a@b is none)
_MENTION = re.compile(r"`[^`]*`|(?<![\w.@/-])(@[A-Za-z0-9][\w-]*(?:/[\w-]+(?:\.[\w-]+)*)?)")


def leave_decision(number: str, repo: str | None, merged: bool, reason: str, *, gh=None,
                   env: dict | None = None) -> tuple[bool, str]:
    """Post decision_comment on the pull request. (True, the comment's address) or (False, why not).
    It never raises for a refusal, because the decision it tells of has been made already. It does not
    look for an earlier comment, so a caller calls it once for each decision."""
    gh = gh or (lambda a: _gh(a, env))
    r = gh(["pr", "comment", str(number), *(["--repo", repo] if repo else []),
            "--body", decision_comment(merged, reason)])
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "gh said nothing").strip()[:300]
    return True, (r.stdout or "").strip()


# ---------------------------------------------------------------------------
# Cascade: merge several pull requests, each only when it is green, bringing a
# pull request that falls behind its base up to date between merges.
# ---------------------------------------------------------------------------

#: what a look at a pull request's merge state reads
STATE_FIELDS = "number,state,mergeable,mergeStateStatus,headRefOid"

_REFUSAL = {
    "dirty": "refused: it has a merge conflict; resolve it, then run again",
    "draft": "refused: it is a draft; mark it ready, then run again",
    "closed": "refused: it is closed, not open",
}
_WAITING = {
    "behind": "still behind its base at the timeout",
    "waiting": "still waiting on its checks at the timeout",
}


def merge_state(number: str, repo: str | None, gh) -> dict:
    """The pull request's state, mergeability and merge-state status, as gh prints them."""
    return _view(number, repo, gh, STATE_FIELDS)


def classify(pr: dict) -> str:
    """Pure. One word for where a pull request stands, from its state and merge-state status:
    "merged", "closed", "clean" (green and up to date, ready to merge), "behind" (its base moved
    on, needs update-branch), "dirty" (a merge conflict), "draft", or "waiting" (its checks are
    still running, or a branch rule is not yet satisfied)."""
    state = (pr.get("state") or "").upper()
    if state == "MERGED":
        return "merged"
    if state and state != "OPEN":
        return "closed"
    if (pr.get("mergeable") or "").upper() == "CONFLICTING":
        return "dirty"
    status = (pr.get("mergeStateStatus") or "").upper()
    if status == "DIRTY":
        return "dirty"
    if status == "DRAFT":
        return "draft"
    if status == "BEHIND":
        return "behind"
    if status in ("CLEAN", "HAS_HOOKS"):
        return "clean"
    return "waiting"   # BLOCKED, UNSTABLE, UNKNOWN, or not computed yet


def _merge_sha(number: str, repo: str | None, gh) -> str:
    """The commit a merged pull request became, or "" when it cannot be read."""
    try:
        pr = _view(number, repo, gh, "mergeCommit")
    except RuntimeError:
        return ""
    return (pr.get("mergeCommit") or {}).get("oid", "") or ""


def _name_with_owner(repo: str | None, gh) -> str | None:
    """`repo` as given, or the current folder's repository when it is None."""
    if repo:
        return repo
    r = gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def first_parent(repo: str | None, sha: str, gh) -> str:
    """The first parent of commit `sha`, or "" when it cannot be read."""
    name = _name_with_owner(repo, gh)
    if not name or not sha:
        return ""
    r = gh(["api", f"repos/{name}/commits/{sha}", "--jq", ".parents[0].sha"])
    return r.stdout.strip() if r.returncode == 0 else ""


def cascade(numbers, repo: str | None = None, *, method: str = "merge", timeout_s: float = 1800,
            poll_s: float = 20, settle_s: float = 60, confirm_prod: bool = False,
            prod_environment: str | None = None, follow_head: bool = False, gh=None,
            env: dict | None = None, sleep=time.sleep, clock=time.monotonic,
            merge_one=None) -> tuple[int, str]:
    """Merge several pull requests, each only when every check on its head has passed.

    Each pass looks at every pull request still open and merges the first that is clean, through
    `merge_one` (the single-pull-request merge, so each merge still reads the checks in the same
    step it merges). A pull request that has fallen behind its base is brought up to date with
    `gh pr update-branch`, one at a time, its checks then re-run, and the loop waits. It never
    merges a pull request that is not clean. It stops when every one is merged, when one is refused
    (a conflict, a draft, a check that did not pass, or a merge gh would not do), or at the timeout
    with some still not ready.

    Under a branch rule that requires a pull request to be up to date, merging one makes the others
    fall behind; this updates and re-checks each in turn, so a set of green pull requests merges
    one after another.

    `confirm_prod`: after the last merge, wait for that commit's own checks to pass and for a
    deployment of it to reach success (`confirm_production`); `prod_environment` keeps only
    deployments whose environment name contains it.

    Each pull request merges only the head it had at the first look, or the merge commit its own
    `update-branch` made on top of that head (its first parent). A head that moved any other way is
    refused, unless `follow_head`.

    `timeout_s` is the budget for the next merge to happen, reset by each merge. Returns (exit code,
    one line per pull request): 0 every one merged, 2 some still not ready at the timeout, 3 one was
    refused, 7 merged but the production confirmation did not pass.
    """
    if method not in METHODS:
        return 2, f"method is one of {', '.join(METHODS)}"
    if gh is None:
        gh = lambda a: _gh(a, env)   # noqa: E731 - the default gh, with the caller's environment
    if merge_one is None:
        merge_one = merge_when_green
    numbers = [str(n) for n in numbers]
    outcome = {n: "waiting to be looked at" for n in numbers}
    remaining = list(numbers)
    kinds: dict = {}
    refused = False
    last_sha = ""
    pins: dict = {}            # the head each one may merge
    updated: set = set()       # the ones this brought up to date since their pin
    deadline = clock() + timeout_s
    while remaining:
        try:
            states = {n: merge_state(n, repo, gh) for n in remaining}
        except RuntimeError as e:
            outcome[remaining[0]] = f"refused: could not read it ({e})"
            refused = True
            break
        kinds = {n: classify(states[n]) for n in remaining}

        moved = None
        for n in remaining:
            head = states[n].get("headRefOid") or ""
            if follow_head or not head or kinds[n] == "merged":
                continue
            if n not in pins:
                pins[n] = head
            elif head != pins[n]:
                if n in updated and first_parent(repo, head, gh) == pins[n]:
                    pins[n] = head
                    updated.discard(n)
                else:
                    moved = (n, pins[n], head)
                    break
        if moved:
            n, was, now = moved
            outcome[n] = (f"refused: its head moved from {was[:12]} to {now[:12]} while this waited, and not by "
                          "its own update-branch. Run it again to merge the new head")
            remaining.remove(n)
            refused = True
            break

        for n in [m for m in remaining if kinds[m] == "merged"]:
            if not outcome[n].startswith("merged"):
                outcome[n] = "merged already (nothing to do)"
            remaining.remove(n)
        if not remaining:
            break

        clean = [n for n in remaining if kinds[n] == "clean"]
        if clean:
            n = clean[0]
            code, said = merge_one(n, repo, method=method, timeout_s=timeout_s, poll_s=poll_s,
                                   settle_s=settle_s, expect_head=pins.get(n), follow_head=follow_head,
                                   gh=gh, env=env, sleep=sleep, clock=clock)
            if code == 0:
                outcome[n] = said
                remaining.remove(n)
                if confirm_prod:
                    last_sha = _merge_sha(n, repo, gh) or last_sha
                deadline = clock() + timeout_s   # a merge is progress: a fresh budget for the next
                continue
            outcome[n] = "refused: " + said
            remaining.remove(n)
            refused = True
            break

        stuck = [n for n in remaining if kinds[n] in ("dirty", "draft", "closed")]
        if stuck:
            n = stuck[0]
            outcome[n] = _REFUSAL[kinds[n]]
            remaining.remove(n)
            refused = True
            break

        behind = [n for n in remaining if kinds[n] == "behind"]
        if behind:
            n = behind[0]
            r = gh(["pr", "update-branch", n] + (["--repo", repo] if repo else []))
            if r.returncode != 0:
                outcome[n] = f"refused: could not bring it up to date ({(r.stderr or r.stdout).strip()[:200]})"
                remaining.remove(n)
                refused = True
                break
            outcome[n] = "brought up to date, its checks are running"
            updated.add(n)

        if clock() >= deadline:
            break
        sleep(poll_s)

    for n in remaining:
        outcome[n] = ("not reached, an earlier pull request was refused" if refused
                      else _WAITING.get(kinds.get(n, "waiting"), "still not ready at the timeout"))

    merged = sum(1 for n in numbers if outcome[n].startswith("merged"))
    code = 3 if refused else (0 if merged == len(numbers) else 2)
    lines = [f"#{n}  {outcome[n]}" for n in numbers]

    if confirm_prod and last_sha and not refused:
        ok, msg = confirm_production(_name_with_owner(repo, gh), last_sha,
                                     environment=prod_environment, gh=gh, env=env,
                                     timeout_s=timeout_s, poll_s=poll_s, sleep=sleep, clock=clock)
        lines.append(f"production  {msg}")
        if not ok:
            code = 7
    return code, "\n".join(lines)


def confirm_production(repo: str | None, sha: str, *, environment: str | None = None, gh=None,
                       env: dict | None = None, timeout_s: float = 1800, poll_s: float = 20,
                       settle_s: float = 60, sleep=time.sleep, clock=time.monotonic) -> tuple[bool, str]:
    """Wait for a commit's own checks to pass and for a deployment of it to reach success.

    A repository whose workflows run on pull requests only has no check on a merge commit, ever. So once the deployment
    has succeeded, a commit with no check and no workflow run for `settle_s` counts as one that gets none, and the line
    says so.

    `environment` keeps only deployments whose environment name contains it (any, when None).
    Returns (ok, one line). ok is False when a check did not pass, a deployment reported failure or
    error, or the timeout passed first."""
    if gh is None:
        gh = lambda a: _gh(a, env)   # noqa: E731
    if not repo:
        return False, "the repository is not known (pass --repo)"
    deadline = clock() + timeout_s
    ci_ok = dep_ok = False
    ci_word, dep_word = "running", "not created"
    empty_since = None                     # since when nothing at all has run on the commit
    while True:
        if not ci_ok:
            ci = _commit_checks(repo, sha, gh)
            if ci == "failed":
                return False, f"the merge commit {sha[:12]} did not pass its checks"
            ci_ok = ci == "passed"
            ci_word = {"passed": "passed", "none": "none reported"}.get(ci, ci)
            if ci != "none" or workflow_runs(repo, sha, gh) != []:
                empty_since = None
            elif empty_since is None:
                empty_since = clock()
        if not dep_ok:
            dep = _deployment_state(repo, sha, environment, gh)
            if dep in ("failure", "error"):
                return False, f"the production deployment of {sha[:12]} reported {dep}"
            dep_ok = dep == "success"
            dep_word = "succeeded" if dep_ok else dep
        if ci_ok and dep_ok:
            return True, f"the merge commit {sha[:12]} passed its checks and its deployment succeeded"
        if dep_ok and empty_since is not None and clock() - empty_since >= settle_s:
            return True, f"the deployment of the merge commit {sha[:12]} succeeded, and no check runs on that commit"
        if clock() >= deadline:
            return False, f"timed out (checks {ci_word}, deployment {dep_word})"
        sleep(poll_s)


def _commit_checks(repo: str, sha: str, gh) -> str:
    """"passed", "failed", "waiting" or "none" (it has none, or none yet) for the check runs on a commit."""
    r = gh(["api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100"])
    if r.returncode != 0:
        return "waiting"
    runs = (json.loads(r.stdout or "{}").get("check_runs")) or []
    if not runs:
        return "none"
    if any((c.get("status") or "").lower() != "completed" for c in runs):
        return "waiting"
    bad = any((c.get("conclusion") or "").lower() not in ("success", "neutral", "skipped") for c in runs)
    return "failed" if bad else "passed"


def _deployment_state(repo: str, sha: str, environment: str | None, gh) -> str:
    """The latest status of the newest deployment of a commit from GitHub's Deployments: "success",
    "failure", "error", or "waiting" (none created yet, or no status yet). `environment` keeps only
    deployments whose environment name contains it."""
    r = gh(["api", f"repos/{repo}/deployments?sha={sha}&per_page=30"])
    if r.returncode != 0:
        return "waiting"
    deps = json.loads(r.stdout or "[]")
    if environment:
        deps = [d for d in deps if environment.lower() in (d.get("environment") or "").lower()]
    if not deps:
        return "waiting"
    did = deps[0].get("id")
    r2 = gh(["api", f"repos/{repo}/deployments/{did}/statuses?per_page=1"])
    if r2.returncode != 0:
        return "waiting"
    sts = json.loads(r2.stdout or "[]")
    return (sts[0].get("state") or "waiting").lower() if sts else "waiting"
