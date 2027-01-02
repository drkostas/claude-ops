"""merge_when_green: merge only when every check on the head passed, in one step."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_ops import merge


def run(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


def check_run(name, status="COMPLETED", conclusion="SUCCESS"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


BOT_DIFF = ("diff --git a/web/package.json b/web/package.json\n--- a/web/package.json\n+++ b/web/package.json\n"
            "@@ -10,3 +10,3 @@\n   \"dependencies\": {\n-    \"next\": \"16.3.8\",\n+    \"next\": \"16.4.1\",\n")
BOT_PR = {"title": "chore(deps): bump next from 16.3.8 to 16.4.1 in /web", "body": "",
          "author": {"login": "app/dependabot", "is_bot": True},
          "files": [{"path": "web/package.json"}, {"path": "web/package-lock.json"}],
          "url": "https://github.com/owner/repo/pull/7"}


HEAD = "abc123def4567"


def as_rest(view, words=None):
    """A look's rollup entries as GitHub's REST API lists them: (check runs, commit statuses). A check
    run carries the words `words` holds for its name, the way a run reports its own title."""
    words = words or {}
    runs, statuses = [], []
    for e in view:
        if "state" in e and "conclusion" not in e:
            statuses.append({"context": e.get("context"), "state": e["state"].lower()})
        else:
            runs.append({"id": merge._run_id(e), "name": e.get("name"), "status": e["status"].lower(),
                         "conclusion": (e.get("conclusion") or "").lower() or None,
                         "details_url": e.get("detailsUrl") or "", "output": words.get(e.get("name")) or {}})
    return runs, statuses


def rest_pr(head=HEAD, merged=False, merge_sha="fedcba9876543", base="main", state="CLEAN"):
    """A pull request as the REST API returns it, with `state` as its merge state."""
    return {"mergeable": state != "DIRTY", "mergeable_state": state.lower(),
            "state": "closed" if merged else "open", "merged": merged, "head": {"sha": head},
            "base": {"ref": base}, "merge_commit_sha": merge_sha}


class FakeGh:
    """gh with a pull request whose checks move through `views`, one per look at the pull request.
    The pull request and its checks are read over the REST API, the way merge reads them. `pr` is what
    the dependency gate reads with gh pr view; `allowed` what `repo view` says the repository permits."""

    def __init__(self, views, merge_code=0, pr=None, allowed=("merge", "squash", "rebase"), diff=None,
                 check_runs=None, runs=None, required=None):
        self.views, self.calls, self.merge_code, self.merged = list(views), [], merge_code, False
        self.now = self.views[0] if self.views else []
        self.pr, self.allowed, self.diff = pr or BOT_PR, allowed, BOT_DIFF if diff is None else diff
        self.check_runs = check_runs
        # one entry per look, like `views`, so a run can appear after the first read
        self.runs = [[]] if runs is None else [list(r) for r in runs]
        self.required = required

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "api" and "/pulls/" in args[1]:
            if self.merged:
                return run(out=json.dumps(rest_pr(merged=True)))
            self.now = self.views.pop(0) if len(self.views) > 1 else self.views[0]
            return run(out=json.dumps(rest_pr(merge_sha="0000test0merge")))
        if args[0] == "api" and "check-runs" in args[1]:
            words = {r.get("name"): r.get("output") for r in self.check_runs or []}
            runs, _ = as_rest(self.now, words)
            return run(out=json.dumps({"check_runs": runs or list(self.check_runs or [])}))
        if args[0] == "api" and "/commits/" in args[1] and args[1].split("?")[0].endswith("/status"):
            _, statuses = as_rest(self.now)
            return run(out=json.dumps({"state": "pending", "statuses": statuses, "total_count": len(statuses)}))
        if args[0] == "api" and "actions/runs" in args[1]:
            now = self.runs.pop(0) if len(self.runs) > 1 else self.runs[0]
            return run(out=json.dumps({"workflow_runs": now}))
        if args[0] == "api" and "required_status_checks" in args[1]:
            if self.required is None:
                return run(1, err="Branch not protected")
            return run(out=json.dumps({"checks": [{"context": c} for c in self.required]}))
        if args[:3] == ["repo", "view", "--json"] and "nameWithOwner" in args[3]:
            return run(out="owner/repo\n")
        if args[:2] == ["pr", "diff"]:
            return run(out=self.diff)
        if args[:2] == ["pr", "merge"]:
            self.merged = self.merge_code == 0
            return run(self.merge_code, err="" if self.merge_code == 0 else "head moved")
        if args[:2] == ["repo", "view"]:
            return run(out=json.dumps({"mergeCommitAllowed": "merge" in self.allowed,
                                       "squashMergeAllowed": "squash" in self.allowed,
                                       "rebaseMergeAllowed": "rebase" in self.allowed}))
        if args[:2] == ["pr", "view"]:          # only the dependency gate and pull_request still ask gh
            return run(out=json.dumps({"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main",
                                       "statusCheckRollup": self.now, **self.pr}))
        return run(1, err="unexpected: " + " ".join(args))


class NoApi(FakeGh):
    """gh whose API calls all fail."""

    def __call__(self, args):
        if args[0] == "api":
            self.calls.append(args)
            return run(1, err="no")
        return super().__call__(args)


def go(gh, **kw):
    t = [0.0]
    return merge.merge_when_green("7", "owner/repo", gh=gh, poll_s=10, settle_s=30,
                                  sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], **kw)


def test_verdict():
    assert merge.verdict([]) == ("none", [])
    assert merge.verdict([check_run("a"), check_run("b", conclusion="SKIPPED")]) == ("passed", [])
    assert merge.verdict([check_run("a", status="IN_PROGRESS", conclusion="")]) == ("waiting", ["a"])
    assert merge.verdict([check_run("a", conclusion="FAILURE")]) == ("failed", ["a: failure"])
    assert merge.verdict([check_run("a", conclusion="NEUTRAL")])[0] == "failed"
    assert merge.verdict([{"context": "ci/x", "state": "PENDING"}]) == ("waiting", ["ci/x"])
    assert merge.verdict([{"context": "ci/x", "state": "ERROR"}]) == ("failed", ["ci/x: error"])


def test_waits_then_merges_with_the_head_it_checked():
    gh = FakeGh([[check_run("tests", status="IN_PROGRESS", conclusion="")], [check_run("tests")]])
    code, said = go(gh)
    assert code == 0 and "every check on it passed" in said
    merge_call = [c for c in gh.calls if c[:2] == ["pr", "merge"]][0]
    assert "--merge" in merge_call and merge_call[merge_call.index("--match-head-commit") + 1] == "abc123def4567"


def test_a_failed_check_is_never_merged():
    gh = FakeGh([[check_run("lint"), check_run("tests", conclusion="FAILURE")]])
    code, said = go(gh)
    assert code == 3 and "tests: failure" in said
    assert not any(c[:2] == ["pr", "merge"] for c in gh.calls)


def test_no_checks_is_refused_unless_allowed():
    code, said = go(FakeGh([[]]))
    assert code == 2 and "no checks" in said
    code, _ = go(FakeGh([[]]), allow_no_checks=True)
    assert code == 0


def test_running_checks_past_the_timeout_are_not_merged():
    gh = FakeGh([[check_run("slow", status="IN_PROGRESS", conclusion="")]])
    code, said = go(gh, timeout_s=60)
    assert code == 2 and "slow" in said and not any(c[:2] == ["pr", "merge"] for c in gh.calls)


def test_a_refused_merge_is_reported():
    code, said = go(FakeGh([[check_run("tests")]], merge_code=1))
    assert code == 4 and "head moved" in said


def test_an_unknown_method_is_refused():
    code, _ = go(FakeGh([[check_run("tests")]]), method="fast-forward")
    assert code == 2


def test_auto_picks_the_first_method_the_repository_allows():
    gh = FakeGh([[check_run("tests")]], allowed=("squash", "rebase"))
    code, said = go(gh, method="auto")
    assert code == 0 and "(squash)" in said
    assert "--squash" in [c for c in gh.calls if c[:2] == ["pr", "merge"]][0]
    code, said = go(FakeGh([[check_run("tests")]], allowed=()), method="auto")
    assert code == 4 and "no merge method" in said


class StraightHistory(FakeGh):
    """A repository whose settings allow every way, and whose branch refuses the ways in `refused` in GitHub's words."""

    def __init__(self, *a, refused=("Merge commits",), **kw):
        super().__init__(*a, **kw)
        self.refused = {{"Merge commits": "--merge", "Squash merges": "--squash", "Rebase merges": "--rebase"}[w]: w for w in refused}

    def __call__(self, args):
        if args[:2] == ["pr", "merge"] and args[3] in self.refused:
            self.calls.append(args)
            return run(1, err=f"GraphQL: {self.refused[args[3]]} are not allowed on this repository. (mergePullRequest)")
        return super().__call__(args)


def asked(gh):
    return [c[3] for c in gh.calls if c[:2] == ["pr", "merge"]]


def test_auto_takes_the_next_way_when_the_branch_refuses_one():
    gh = StraightHistory([[check_run("tests")]])
    code, said = go(gh, method="auto")
    assert code == 0 and "(squash)" in said and asked(gh) == ["--merge", "--squash"]
    assert all(c[c.index("--match-head-commit") + 1] == HEAD for c in gh.calls if c[:2] == ["pr", "merge"])
    # a way the repository's settings do not allow is not tried
    gh = StraightHistory([[check_run("tests")]], allowed=("merge", "rebase"))
    assert go(gh, method="auto")[0] == 0 and asked(gh) == ["--merge", "--rebase"]


def test_a_refusal_for_another_reason_or_of_every_way_ends_it():
    gh = StraightHistory([[check_run("tests")]], refused=("Merge commits", "Squash merges", "Rebase merges"))
    code, said = go(gh, method="auto")
    assert code == 4 and "Rebase merges are not allowed" in said and asked(gh) == ["--merge", "--squash", "--rebase"]
    gh = FakeGh([[check_run("tests")]], merge_code=1)
    assert go(gh, method="auto")[0] == 4 and asked(gh) == ["--merge"], "a head that moved is no reason to try another way"
    gh = StraightHistory([[check_run("tests")]])
    assert go(gh, method="merge")[0] == 4 and asked(gh) == ["--merge"], "a way the caller named is the only one"


def test_dependency_bump_merges_only_a_bots_update_within_the_level():
    gh = FakeGh([[check_run("tests")]])
    code, said = go(gh, dependency_bump="minor")
    assert code == 0 and gh.calls[0][:3] == ["pr", "view", "7"] and "files" in gh.calls[0][4], \
        "the gate reads the pull request with its title, author and files first"
    code, said = go(FakeGh([[check_run("tests")]]), dependency_bump="patch")
    assert code == 6 and "minor bump: next 16.3.8 to 16.4.1" in said
    person = dict(BOT_PR, author={"login": "someone", "is_bot": False})
    gh = FakeGh([[check_run("tests")]], pr=person)
    code, said = go(gh, dependency_bump="minor")
    assert code == 6 and "not by a bot" in said and not any(c[:2] == ["pr", "merge"] for c in gh.calls)
    sneaky = BOT_DIFF + "diff --git a/web/package-lock.json b/web/package-lock.json\n@@ -1,2 +1,2 @@\n     \"node_modules/left-pad\": {\n-      \"version\": \"1.3.0\",\n+      \"version\": \"2.0.0\",\n"
    gh = FakeGh([[check_run("tests")]], diff=sneaky)
    code, said = go(gh, dependency_bump="minor")
    assert code == 6 and "left-pad" in said and "do not name" in said, "the diff is read, not only the text"
    assert any(c[:2] == ["pr", "diff"] for c in gh.calls)
    app = dict(BOT_PR, author={"login": "app/some-app", "is_bot": True})
    code, said = go(FakeGh([[check_run("tests")]], pr=app), dependency_bump="minor")
    assert code == 6 and "not by a bot" in said, "an App that is not a named updater is not a bot here"
    code, said = go(FakeGh([[check_run("tests")]], pr=app), dependency_bump="minor",
                    dependency_bots=merge.dependency_bump.UPDATERS + ("app/some-app",))
    assert code == 0, "unless the caller names it"
    code_change = dict(BOT_PR, files=BOT_PR["files"] + [{"path": "web/src/app.ts"}])
    code, said = go(FakeGh([[check_run("tests")]], pr=code_change), dependency_bump="minor")
    assert code == 6 and "web/src/app.ts" in said
    gh = FakeGh([[check_run("tests", conclusion="FAILURE")]])
    code, said = go(gh, dependency_bump="minor")
    assert code == 3, "the gate passing never skips the checks"


def test_pull_request_reads_the_gate_fields():
    gh = FakeGh([[check_run("tests")]])
    pr = merge.pull_request("7", "owner/repo", gh=gh)
    assert pr["title"] == BOT_PR["title"] and gh.calls[0][4] == merge.GATE_FIELDS and gh.calls[0][-1] == "owner/repo"
    assert merge.dependency_bump_review(pr, "minor").ok


# --- cascade: merge several, each only when it is clean --------------------

class PR:
    """A pull request gh can look at, merge and update. `status` is its merge-state status; after
    `update-branch` from BEHIND it becomes `update_to`; while BLOCKED it turns CLEAN after
    `blocked_polls` cascade state-reads (checks finishing)."""

    def __init__(self, number, status="CLEAN", *, update_to="CLEAN", blocked_polls=0, oid=None):
        self.n = str(number)
        self.status = status
        self.update_to = update_to
        self.blocked_polls = blocked_polls
        self.oid = oid or ("oid" + str(number))
        self.merged = False
        self.merge_oid = None


class FakeRepo:
    """gh over a set of pull requests. `strict` makes merging one put every other open pull request
    behind its base, the way a branch rule that requires up-to-date does. `checks` and `deployment`
    are what the merge commit's check-runs and its deployment report, for --confirm-prod."""

    def __init__(self, prs, *, strict=False, checks="success", deployment="success"):
        self.prs = {p.n: p for p in prs}
        self.strict, self.checks, self.deployment, self.runs = strict, checks, deployment, []
        self.calls = []
        self.began = {}                        # when the checks of a head began, by head
        self.gained = []                       # (time, sha, message) of the base's commits, the newest first
        self.diffs = {}                        # what a head changes, by head, where it is not the usual change

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "api":
            return self._api(args[1])
        cmd = args[:2]
        if cmd == ["pr", "view"]:
            return self._view(args)
        if cmd == ["pr", "merge"]:
            return self._merge(args)
        if cmd == ["pr", "update-branch"]:
            p = self.prs[args[2]]
            if p.status == "BEHIND":
                p.status, p.oid = p.update_to, p.oid + "u"
            return run(0)
        if cmd == ["repo", "view"]:
            return run(out=json.dumps({"mergeCommitAllowed": True, "squashMergeAllowed": True,
                                       "rebaseMergeAllowed": True, "nameWithOwner": "owner/repo"}))
        return run(1, err="unexpected: " + " ".join(args))

    def _view(self, args):
        p = self.prs[args[2]]
        fields = args[args.index("--json") + 1]
        if p.merged:
            return run(out=json.dumps({"number": int(p.n), "state": "MERGED", "headRefOid": p.oid,
                                       "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                                       "mergeCommit": {"oid": p.merge_oid},
                                       "statusCheckRollup": [check_run("ci")]}))
        if fields == merge.STATE_FIELDS and p.status == "BLOCKED" and p.blocked_polls > 0:
            p.blocked_polls -= 1
            if p.blocked_polls == 0:
                p.status = "CLEAN"
        rollup = [check_run("ci")] if p.status == "CLEAN" else [check_run("ci", status="IN_PROGRESS", conclusion="")]
        return run(out=json.dumps({"number": int(p.n), "state": "OPEN", "headRefOid": p.oid,
                                   "mergeCommit": None, "statusCheckRollup": rollup,
                                   "mergeable": "CONFLICTING" if p.status == "DIRTY" else "MERGEABLE",
                                   "mergeStateStatus": p.status}))

    @staticmethod
    def _commit(c):
        return {"sha": c[1], "commit": {"message": c[2]}}

    def _merge(self, args):
        p = self.prs[args[2]]
        if p.status != "CLEAN":
            return run(1, err="not mergeable")
        if "--match-head-commit" in args and args[args.index("--match-head-commit") + 1] != p.oid:
            return run(1, err="head moved")
        p.merged, p.merge_oid = True, "merged" + p.n
        if self.strict:
            for q in self.prs.values():
                if not q.merged and q.status in ("CLEAN", "BLOCKED"):
                    q.status = "BEHIND"
        return run(0)

    def _api(self, path):
        if "/compare/" in path:
            left, right = path.split("/compare/")[1].split("?")[0].split("...")
            if left == "main":
                return run(out=self.diffs.get(right, "diff --git a/x b/x\nindex 1..2\n@@ -1 +1 @@ def f\n-a\n+b\n"))
            return run(out=json.dumps({"commits": [self._commit(c) for c in reversed(self.gained)]}))
        if "/commits?sha=main" in path:
            since = path.split("since=")[1].split("&")[0]
            return run(out=json.dumps([self._commit(c) for c in self.gained if c[0] >= since]))
        if "/pulls/" in path:                  # the single merge reads the pull request over REST
            p = self.prs[path.rsplit("/", 1)[-1]]
            return run(out=json.dumps(rest_pr(head=p.oid, merged=p.merged, merge_sha=p.merge_oid, state=p.status)))
        if "/commits/" in path and path.rsplit("/", 2)[-2] == "commits":
            sha = path.rsplit("/", 1)[-1]      # update-branch's commit sits on the head it updated
            return run(out=(sha[:-1] if sha.endswith("u") else "") + "\n")
        if "/commits/" in path and path.split("?")[0].endswith("/status"):
            return run(out=json.dumps({"state": "pending", "statuses": [], "total_count": 0}))
        if "check-runs" in path:
            sha = path.split("/commits/", 1)[1].split("/", 1)[0]
            head_of = [p for p in self.prs.values() if p.oid == sha and not p.merged]
            if head_of:                        # a pull request's head: green once it is clean
                done = head_of[0].status == "CLEAN"
                return run(out=json.dumps({"check_runs": [
                    {"id": None, "name": "ci", "status": "completed" if done else "in_progress",
                     "started_at": self.began.get(sha),
                     "conclusion": self.checks if done and sha in self.began else "success" if done else None}]}))
            if self.checks is None:            # the repository runs nothing on a merge commit
                return run(out=json.dumps({"check_runs": []}))
            return run(out=json.dumps({"check_runs": [{"name": "ci", "status": "completed",
                                                       "conclusion": self.checks}]}))
        if "actions/runs" in path:
            return run(out=json.dumps({"workflow_runs": self.runs}))
        if "/statuses" in path:
            return run(out=json.dumps([{"state": self.deployment}]))
        if "deployments" in path:
            return run(out=json.dumps([{"id": 99, "environment": "Production"}]))
        return run(1, err="unexpected api: " + path)


def casc(gh, numbers, *, timeout_s=600, **kw):
    t = [0.0]
    return merge.cascade(numbers, "owner/repo", gh=gh, poll_s=10, settle_s=30, timeout_s=timeout_s,
                         sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], **kw)


def merges_of(gh, n):
    return [c for c in gh.calls if c[:2] == ["pr", "merge"] and c[2] == str(n)]


def test_classify():
    assert merge.classify({"state": "OPEN", "mergeStateStatus": "CLEAN"}) == "clean"
    assert merge.classify({"state": "OPEN", "mergeStateStatus": "BEHIND"}) == "behind"
    assert merge.classify({"state": "OPEN", "mergeStateStatus": "BLOCKED"}) == "waiting"
    assert merge.classify({"state": "OPEN", "mergeStateStatus": "UNSTABLE"}) == "waiting"
    assert merge.classify({"state": "OPEN", "mergeStateStatus": "DIRTY"}) == "dirty"
    assert merge.classify({"state": "OPEN", "mergeable": "CONFLICTING", "mergeStateStatus": "UNKNOWN"}) == "dirty"
    assert merge.classify({"state": "OPEN", "mergeStateStatus": "DRAFT"}) == "draft"
    assert merge.classify({"state": "MERGED"}) == "merged"
    assert merge.classify({"state": "CLOSED"}) == "closed"


def test_cascade_merges_each_clean_pull_request_in_one_step():
    gh = FakeRepo([PR(1), PR(2)])
    code, said = casc(gh, ["1", "2"])
    assert code == 0 and "#1  merged" in said and "#2  merged" in said
    assert gh.prs["1"].merged and gh.prs["2"].merged
    assert len(merges_of(gh, 1)) == 1 and len(merges_of(gh, 2)) == 1


def test_cascade_updates_a_behind_pull_request_then_merges_it():
    gh = FakeRepo([PR(1, status="BEHIND", update_to="CLEAN")])
    code, said = casc(gh, ["1"])
    assert code == 0 and "#1  merged" in said
    assert any(c[:2] == ["pr", "update-branch"] and c[2] == "1" for c in gh.calls)


def test_a_head_that_moves_while_it_waits_is_not_merged():
    """The person who typed the command looked at one head. A push during the wait for the checks
    is a head nobody looked at, so it ends the merge with nothing merged."""
    class Moving(FakeGh):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.looks = 0

        def __call__(self, args):
            out = super().__call__(args)
            if args[0] == "api" and "/pulls/" in args[1] and out.returncode == 0:
                self.looks += 1
                if self.looks >= 2:
                    pr = json.loads(out.stdout)
                    pr["head"]["sha"] = "fff000fff0001"
                    return run(out=json.dumps(pr))
            return out
    running = [check_run("ci", status="IN_PROGRESS", conclusion="")]
    gh = Moving([running, [check_run("ci")]])
    code, said = go(gh)
    assert code == 8 and "abc123def456 to fff000fff000" in said and not gh.merged
    gh = Moving([running, [check_run("ci")]])
    code, said = go(gh, follow_head=True)
    assert code == 0 and gh.merged, "--follow-head merges the head green at the end, as before"
    merge_call = [c for c in gh.calls if c[:2] == ["pr", "merge"]][0]
    assert merge_call[merge_call.index("--match-head-commit") + 1] == "fff000fff0001"


def test_an_expected_head_that_is_not_the_head_is_not_merged():
    gh = FakeGh([[check_run("ci")]])
    code, said = go(gh, expect_head="0123456789ab")
    assert code == 8 and not gh.merged
    gh = FakeGh([[check_run("ci")]])
    assert go(gh, expect_head="abc123def4567")[0] == 0 and gh.merged


def test_cascade_refuses_a_head_pushed_while_it_waits_but_takes_its_own_update():
    """update-branch makes a merge commit on top of the head it found, so that head is the new head's
    first parent and the cascade merges it. Any other new head is a push nobody looked at."""
    gh = FakeRepo([PR(1, status="BEHIND", update_to="CLEAN")])
    code, said = casc(gh, ["1"])
    assert code == 0 and gh.prs["1"].merged
    merged_head = merges_of(gh, 1)[0]
    assert merged_head[merged_head.index("--match-head-commit") + 1] == "oid1u"

    gh = FakeRepo([PR(1, status="BLOCKED", blocked_polls=2), PR(2)])
    looks = {"n": 0}
    view = gh._view

    def pushed(args):
        out = view(args)
        if args[2] == "1":
            looks["n"] += 1
            if looks["n"] == 2:
                gh.prs["1"].oid = "pushed-by-hand"
        return out
    gh._view = pushed
    code, said = casc(gh, ["1", "2"])
    assert code == 3 and "#1  refused: its head moved from oid1 to pushed-by-ha" in said
    assert not gh.prs["1"].merged and not merges_of(gh, 1)
    code, said = casc(FakeRepo([PR(3, status="BEHIND", update_to="CLEAN")]), ["3"], follow_head=True)
    assert code == 0


def test_cascade_waits_while_blocked_and_never_merges_until_clean():
    gh = FakeRepo([PR(1, status="BLOCKED", blocked_polls=2)])
    code, said = casc(gh, ["1"])
    assert code == 0 and "#1  merged" in said
    # it is blocked, not behind: it must not update the branch, and it merges once the checks clear
    assert not any(c[:2] == ["pr", "update-branch"] for c in gh.calls)
    assert len(merges_of(gh, 1)) == 1


def test_cascade_never_merges_a_conflict_but_merges_the_clean_one_first():
    gh = FakeRepo([PR(1, status="DIRTY"), PR(2, status="CLEAN")])
    code, said = casc(gh, ["1", "2"])
    assert gh.prs["2"].merged and not gh.prs["1"].merged
    assert code == 3 and "#1  refused" in said and "conflict" in said
    assert merges_of(gh, 1) == []


def test_cascade_refuses_a_lone_conflict_without_merging():
    gh = FakeRepo([PR(1, status="DIRTY")])
    code, said = casc(gh, ["1"])
    assert code == 3 and "refused" in said and not gh.prs["1"].merged
    assert not any(c[:2] == ["pr", "merge"] for c in gh.calls)


def test_cascade_handles_a_strict_rule_that_puts_the_rest_behind():
    gh = FakeRepo([PR(1), PR(2), PR(3)], strict=True)
    code, said = casc(gh, ["1", "2", "3"])
    assert code == 0 and all(gh.prs[n].merged for n in ("1", "2", "3"))
    updated = [c[2] for c in gh.calls if c[:2] == ["pr", "update-branch"]]
    assert "2" in updated and "3" in updated          # each later one was behind after a merge
    assert all(len(merges_of(gh, n)) == 1 for n in ("1", "2", "3"))


def test_cascade_confirms_production_after_the_last_merge():
    gh = FakeRepo([PR(1)], checks="success", deployment="success")
    code, said = casc(gh, ["1"], confirm_prod=True)
    assert code == 0 and "deployment succeeded" in said
    assert any(c[0] == "api" and "deployments" in c[1] for c in gh.calls)


def test_cascade_reports_a_failed_production_deployment():
    gh = FakeRepo([PR(1)], deployment="failure")
    code, said = casc(gh, ["1"], confirm_prod=True)
    assert gh.prs["1"].merged                          # the merge happened
    assert code == 7 and "failure" in said


def test_cascade_times_out_with_a_pull_request_still_waiting():
    gh = FakeRepo([PR(1, status="BLOCKED", blocked_polls=0)])   # never clears
    code, said = casc(gh, ["1"], timeout_s=50)
    assert code == 2 and "still waiting" in said and not gh.prs["1"].merged


def test_confirm_production_needs_both_checks_and_the_deployment():
    ok, msg = merge.confirm_production("owner/repo", "abc", gh=FakeRepo([], checks="success", deployment="success"),
                                       sleep=lambda s: None, clock=lambda: 0.0)
    assert ok and "passed its checks" in msg
    ok, msg = merge.confirm_production("owner/repo", "abc", gh=FakeRepo([], checks="failure"),
                                       sleep=lambda s: None, clock=lambda: 0.0)
    assert not ok and "did not pass" in msg


def one(gh, number="1", **kw):
    """merge_when_green on a set of pull requests, on a clock that moves only when it sleeps."""
    t = [0.0]
    kw.setdefault("update_behind", True)
    code, said_ = merge.merge_when_green(number, "owner/repo", gh=gh, poll_s=10, settle_s=30, timeout_s=600,
                                         sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], **kw)
    return code, said_, t[0]


def updates(gh):
    return [c for c in gh.calls if c[:2] == ["pr", "update-branch"]]


def test_a_conflict_ends_a_single_merge_before_any_waiting():
    gh = FakeRepo([PR(1, status="DIRTY")])
    code, said_, waited = one(gh)
    assert code == 9 and "conflicts with main" in said_ and not merges_of(gh, "1"), said_
    assert waited == 10, "one more look, since the first may be of a moment before a push"


def test_a_single_pull_request_behind_its_base_is_brought_up_to_date_and_merged():
    gh = FakeRepo([PR(1, status="BEHIND")])
    code, said_, _ = one(gh)
    assert code == 0 and gh.prs["1"].merged and len(updates(gh)) == 1, said_
    assert gh.prs["1"].oid[:12] in said_, "it merges the commit the update made"
    assert "It was asked for oid1, and oid1u is that commit brought up to date" in said_, said_


def test_a_base_that_moves_twice_still_names_the_commit_it_was_asked_for():
    class MovesAgain(FakeRepo):
        def __call__(self, args):
            got = super().__call__(args)
            if args[:2] == ["pr", "update-branch"] and len(updates(self)) == 1:
                self.prs["1"].status = "BEHIND"
            return got
    gh = MovesAgain([PR(1, status="BEHIND")])
    code, said_, _ = one(gh)
    assert code == 0 and len(updates(gh)) == 2, said_
    assert "merged oid1uu" in said_ and "It was asked for oid1, and oid1uu" in said_, said_


def test_a_merge_without_an_update_names_one_commit():
    code, said_, _ = one(FakeRepo([PR(1)]))
    assert code == 0 and "asked for" not in said_, said_


def test_a_caller_that_does_not_ask_for_it_gets_no_write_to_the_branch():
    gh = FakeRepo([PR(1, status="BEHIND")])
    code, said_, _ = one(gh, update_behind=False)
    assert code == 2 and not updates(gh) and not gh.prs["1"].merged, said_


def test_a_push_during_the_update_is_not_merged():
    class Pushed(FakeRepo):
        def __call__(self, args):
            got = super().__call__(args)
            if args[:2] == ["pr", "update-branch"]:
                self.prs["1"].oid = "somebodyelse"
            return got
    gh = Pushed([PR(1, status="BEHIND")])
    code, said_, _ = one(gh)
    assert code == 8 and not gh.prs["1"].merged, said_


def test_an_update_github_refuses_is_said():
    class Refused(FakeRepo):
        def __call__(self, args):
            return run(1, err="no write access") if args[:2] == ["pr", "update-branch"] else super().__call__(args)
    code, said_, _ = one(Refused([PR(1, status="BEHIND")]))
    assert code == 4 and "no write access" in said_, said_


NOON = "2030-05-01T12:00:00Z"
GAINED = [("2030-05-01T12:30:00Z", "feedfacefeedface", "Cap the retries\n\nThe text."), ("2030-05-01T11:00:00Z", "0ld0ld0ld0ld", "Before")]


class Aged(FakeRepo):
    """One green pull request whose checks began at noon, over a base that gained a commit at half past. An update puts
    it on the newest base, where its checks begin at `again` and end as `fresh` says."""

    def __init__(self, *, began=NOON, gained=GAINED, fresh="success", again="2030-05-01T14:02:00Z"):
        super().__init__([PR(1)])
        self.began, self.gained, self.fresh, self.again = {"oid1": began}, list(gained), fresh, again

    def __call__(self, args):
        if args[:2] == ["pr", "update-branch"]:
            self.calls.append(args)
            self.prs["1"].oid += "u"
            self.began[self.prs["1"].oid], self.checks = self.again, self.fresh
            return run(0)
        return super().__call__(args)


def aged(gh, at, **kw):
    """`one` at a time of day, with the two hours."""
    now = merge.dt.datetime.fromisoformat(f"2030-05-01T{at}+00:00").timestamp()
    return one(gh, refresh_after_s=kw.pop("after", 7200), now=lambda: now, **kw)


def test_checks_just_under_two_hours_old_are_merged_and_their_age_is_said():
    gh = Aged()
    code, said_, _ = aged(gh, "13:59:00")
    assert code == 0 and gh.prs["1"].merged and not updates(gh), said_
    assert said_.endswith("its checks began 1 hour 59 minutes earlier, and main gained 1 commit since, "
                          "the newest feedfacefeed (Cap the retries)"), said_


def test_checks_just_over_two_hours_old_are_refreshed_once_and_then_merged():
    gh = Aged()
    code, said_, _ = aged(gh, "14:01:00")
    assert code == 0 and len(updates(gh)) == 1 and "merged oid1u as" in said_, said_
    assert "because its checks began 2 hours 1 minute earlier" in said_ and "After that" not in said_, said_


def test_old_checks_are_enough_while_the_base_has_not_moved():
    gh = Aged(gained=GAINED[1:])
    code, said_, _ = aged(gh, "22:00:00")
    assert code == 0 and not updates(gh) and "gained" not in said_, said_


def test_a_change_that_is_red_on_the_newer_base_is_not_merged():
    """The case the rule is for: green for hours on the base of that morning, and the base gained a commit that breaks it."""
    gh = Aged(fresh="failure")
    code, said_, _ = aged(gh, "17:00:00")
    assert code == 3 and not gh.prs["1"].merged, said_
    assert "ci" in said_ and "feedfacefeed (Cap the retries)" in said_, said_
    gh = Aged(fresh="failure")                 # without the rule it goes in, and the base is red
    assert one(gh)[0] == 0 and gh.prs["1"].merged


def test_a_base_that_moves_again_during_the_new_checks_is_said_and_does_not_start_a_circle():
    gh = Aged(gained=[("2030-05-01T14:05:00Z", "cafebabecafebabe", "Another one"), *GAINED])
    code, said_, _ = aged(gh, "18:30:00")      # the new checks are older than two hours too by then
    assert code == 0 and len(updates(gh)) == 1, said_
    assert "After that, its checks began 4 hours 28 minutes earlier" in said_ and "cafebabecafe (Another one)" in said_, said_


@pytest.mark.parametrize("began", [None, "", "yesterday", "2030-05-01T13:59:59"])
def test_a_time_that_cannot_be_read_counts_as_old(began):
    gh = Aged(began=began)
    code, said_, _ = aged(gh, "14:00:00")
    assert code == 0 and len(updates(gh)) == 1 and "nobody can say when its checks began" in said_, said_
    gh = Aged(began=began, gained=[])          # and with nothing new on the base there is nothing to test again
    assert aged(gh, "14:00:00")[0] == 0 and not updates(gh)


def test_an_update_that_alters_the_change_needs_a_new_approval():
    gh = Aged()
    gh.diffs["oid1u"] = "diff --git a/x b/x\nindex 1..3\n@@ -9 +9 @@ def f\n-a\n+c\n"
    code, said_, _ = aged(gh, "15:00:00")
    assert code == 8 and not gh.prs["1"].merged and "needs a new approval" in said_, said_
    gh = Aged()                                # other line numbers and blob ids are the same change
    gh.diffs["oid1u"] = "diff --git a/x b/x\nindex 7..8\n@@ -90 +90 @@ def g\n-a\n+b\n"
    assert aged(gh, "15:00:00")[0] == 0


def test_an_update_that_cannot_be_made_merges_nothing_and_says_why():
    class Conflict(Aged):
        def __call__(self, args):
            return run(1, err="merge conflict between base and head") if args[:2] == ["pr", "update-branch"] else super().__call__(args)
    code, said_, _ = aged(Conflict(), "15:00:00")
    assert code == 4 and "merge conflict" in said_ and "not merged on its old checks" in said_, said_

    class NoDiff(Aged):
        def _api(self, path):
            return run(1, err="too large (HTTP 406)") if "/compare/main" in path else super()._api(path)
    gh = NoDiff()
    code, said_, _ = aged(gh, "15:00:00")
    assert code == 4 and not updates(gh) and not gh.prs["1"].merged, said_
    assert "--refresh-checks-after" in said_, "a diff GitHub never gives must not close the way for good"
    assert aged(NoDiff(), "15:00:00", after=36000)[0] == 0

    class NoCommits(Aged):
        def _api(self, path):
            return run(1, err="Server Error (HTTP 502)") if "/commits?" in path else super()._api(path)
    gh = NoCommits()
    code, said_, _ = aged(gh, "13:00:00")
    assert code == 4 and not gh.prs["1"].merged and "whether the base moved" in said_, said_
    assert len([c for c in gh.calls if "/commits?" in c[1]]) == 2, "it is asked twice, and no more"


@pytest.mark.parametrize("err, asked, merged", [("Server Error (HTTP 502)", 2, True), ("Not Found (HTTP 404)", 1, False)])
def test_one_failed_read_of_the_base_is_tried_again_and_a_refusal_is_not(err, asked, merged):
    class Once(Aged):
        def _api(self, path):
            first = len([c for c in self.calls if "/commits?" in c[1]]) == 1
            return run(1, err=err) if "/commits?" in path and first else super()._api(path)
    gh = Once()
    code, said_, _ = aged(gh, "13:00:00")
    assert (code == 0) is merged is gh.prs["1"].merged, said_
    assert len([c for c in gh.calls if "/commits?" in c[1]]) == asked


def test_the_age_is_a_setting():
    assert aged(gh := Aged(), "13:00:00", after=1800)[0] == 0 and len(updates(gh)) == 1
    assert aged(gh := Aged(), "17:00:00", after=36000)[0] == 0 and not updates(gh)


def test_the_command_passes_the_age_for_one_pull_request_and_for_several(monkeypatch):
    seen = []
    monkeypatch.setattr(merge, "merge_when_green", lambda *a, **kw: seen.append(kw["refresh_after_s"]) or (0, "merged"))
    monkeypatch.setattr(merge, "cascade", lambda *a, **kw: (kw["merge_one"]("1"), (0, "merged"))[1])
    from claude_ops import cli
    for argv in (["1"], ["1", "2"], ["1", "--refresh-checks-after", "90m"]):
        assert cli.main(["merge", *argv, "--repo", "owner/repo"]) == 0
    assert seen == [7200, 7200, 5400]


def confirm(gh, timeout_s=600):
    t = [0.0]
    ok, msg = merge.confirm_production("owner/repo", "abc", gh=gh, poll_s=10, settle_s=30, timeout_s=timeout_s,
                                       sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0])
    return ok, msg, t[0]


def test_a_good_deployment_of_a_commit_without_checks_is_confirmed():
    ok, msg, waited = confirm(FakeRepo([], checks=None))
    assert ok and "no check runs on that commit" in msg and waited == 30, msg


def test_a_commit_whose_workflow_has_not_made_its_checks_yet_is_waited_for():
    gh = FakeRepo([], checks=None)
    gh.runs = [{"name": "Tests", "status": "queued"}]
    ok, msg, _ = confirm(gh, timeout_s=100)
    assert not ok and "timed out (checks none reported" in msg, msg


def said(name, title, summary=""):
    """A check run as the commit's check-runs API returns it."""
    return {"name": name, "output": {"title": title, "summary": summary}}


def test_failed_names_and_still_running():
    rollup = [check_run("fast", conclusion="NEUTRAL"),
              check_run("slow", status="IN_PROGRESS", conclusion=""),
              check_run("done")]
    assert merge.failed_names(rollup) == ["fast"]
    assert merge.still_running(rollup) == ["slow"]


def test_run_words_reads_what_each_check_said():
    gh = FakeGh([[]], check_runs=[said("scan", "1 secret uncovered!",
                                      "#### 1 secret was uncovered from the scan\n\nPlease look.\n"),
                                  said("other", "ignored, nobody asked for it")])
    words = merge.run_words("owner/repo", "abc123", [{"name": "scan"}, {"name": "silent"}], gh)
    assert words == ["1 secret uncovered!. 1 secret was uncovered from the scan", ""]


def test_run_words_are_empty_when_the_api_cannot_be_read():
    """The words only improve a message, so a failure to read them must not raise."""
    assert merge.run_words("owner/repo", "abc123", [{"name": "scan"}], NoApi([[]])) == [""]
    assert merge.run_words("owner/repo", "abc123", [{"name": "scan"}], FakeGh([[]], check_runs=[])) == [""]
    assert merge.run_words("owner/repo", "abc123", [], NoApi([[]])) == []


def test_a_stop_carries_the_check_own_words_and_names_what_was_still_running():
    """The case this came from: a fast scanner reported neutral while the long check had only just
    started, so the message must say what the scanner found and that the other had not finished."""
    rollup = [check_run("scan", conclusion="NEUTRAL"),
              check_run("tests", status="IN_PROGRESS", conclusion="")]
    gh = FakeGh([rollup], check_runs=[said("scan", "1 secret uncovered!")])
    code, said_back = go(gh)
    assert code == 3
    assert not gh.merged
    assert "scan: neutral" in said_back
    assert "1 secret uncovered!" in said_back
    assert "Still running" in said_back and "tests" in said_back


def test_neutral_stops_the_merge_even_with_nothing_to_read():
    gh = FakeGh([[check_run("scan", conclusion="NEUTRAL")]])
    code, said_back = go(gh)
    assert code == 3
    assert not gh.merged
    assert said_back == "not every check passed: scan: neutral"


def test_a_plain_failure_still_reads_as_before_when_nothing_else_runs():
    gh = FakeGh([[check_run("tests", conclusion="FAILURE")]], check_runs=[])
    code, said_back = go(gh)
    assert code == 3
    assert said_back == "not every check passed: tests: failure"

def workflow_run(name, status="completed"):
    return {"name": name, "status": status}


def test_runs_in_flight_names_unfinished_runs():
    gh = FakeGh([[]], runs=[[workflow_run("Tests", "in_progress"), workflow_run("Lint")]])
    assert merge.runs_in_flight("owner/repo", "abc123", gh) == ["Tests (in_progress)"]


def test_runs_in_flight_is_empty_when_it_cannot_be_read():
    assert merge.runs_in_flight("owner/repo", "abc123", NoApi([[]])) == []


def test_required_checks_is_unknown_without_protection():
    assert merge.required_checks("owner/repo", "main", FakeGh([[]])) is None
    assert merge.required_checks("owner/repo", "main", FakeGh([[]], required=["Tests"])) == ["Tests"]


def test_a_required_check_that_has_not_reported_holds_the_merge():
    rollup = [check_run("Lint")]
    gh = FakeGh([rollup], required=["Lint", "Tests"])
    code, said_back = go(gh, timeout_s=50)
    assert code == 2
    assert not gh.merged
    assert "Tests is required on main and has not reported" in said_back


def test_one_fast_green_check_does_not_merge_while_a_run_is_still_going():
    """The case this came from. A two-second check went green on a new head, the sixteen-minute one
    had been created but had no check yet, and the rollup read as everything passed."""
    rollup = [check_run("Scan")]
    gh = FakeGh([rollup], runs=[[workflow_run("Tests", "in_progress")]])
    code, said_back = go(gh, timeout_s=50)
    assert code == 2
    assert not gh.merged
    assert "Tests (in_progress)" in said_back


def test_a_run_that_appears_after_the_first_read_also_holds_it():
    """A workflow run is created a moment after a push, so one clean reading is not enough."""
    rollup = [check_run("Scan")]
    gh = FakeGh([rollup], runs=[[], [workflow_run("Tests", "queued")]])
    code, said_back = go(gh, timeout_s=50)
    assert code == 2
    assert not gh.merged
    assert "Tests (queued)" in said_back


def test_it_merges_once_nothing_is_in_flight_and_the_picture_holds():
    rollup = [check_run("Scan"), check_run("Tests")]
    gh = FakeGh([rollup], runs=[[workflow_run("Tests", "completed")]], required=["Scan", "Tests"])
    code, said_back = go(gh)
    assert code == 0, said_back
    assert gh.merged
    assert said_back.startswith("merged abc123def456 as fedcba987654 (merge)")


def job(name, run_id, conclusion="SUCCESS"):
    """A rollup entry for a GitHub Actions job, whose details address ends in its check run's id."""
    return {**check_run(name, conclusion=conclusion),
            "detailsUrl": f"https://github.com/owner/repo/actions/runs/9/job/{run_id}"}


def ran(name, run_id, title, completed_at):
    return {"id": run_id, "name": name, "completed_at": completed_at, "output": {"title": title, "summary": ""}}


def test_a_failed_run_is_shown_with_its_own_words_when_its_name_ran_twice():
    """A workflow that also runs when the pull request is edited runs twice on one head, under one
    name. The rollup lists both runs. The failed one must be explained by its own words, never by
    the words of the run that passed beside it, whichever order the API lists them in."""
    rollup = [job("check", 11, conclusion="FAILURE"), job("check", 22)]
    runs = [ran("check", 22, "nothing found", "2026-01-01T10:05:00Z"),
            ran("check", 11, "2 problems found", "2026-01-01T10:00:00Z")]
    message = merge.why_not_merged(rollup, "owner/repo", "abc123", FakeGh([[]], check_runs=runs))
    assert message == "not every check passed: check: failure (2 problems found)", message
    message = merge.why_not_merged(rollup, "owner/repo", "abc123", FakeGh([[]], check_runs=runs[::-1]))
    assert message == "not every check passed: check: failure (2 problems found)", message


def test_by_name_alone_the_newest_run_speaks():
    runs = [ran("scan", 5, "old words", "2026-01-01T09:00:00Z"),
            ran("scan", 6, "new words", "2026-01-01T11:00:00Z"),
            ran("scan", 4, "middle words", "2026-01-01T10:00:00Z")]
    assert merge.run_words("owner/repo", "abc123", [{"name": "scan"}], FakeGh([[]], check_runs=runs)) == ["new words"]


def test_every_page_of_check_runs_is_read():
    """gh api --paginate prints one object a page, back to back."""
    class Paged(FakeGh):
        def __call__(self, args):
            if args[0] == "api" and "check-runs" in args[1]:
                self.calls.append(args)
                pages = [{"check_runs": [ran("a", 1, "first page", "x")]},
                         {"check_runs": [ran("b", 2, "second page", "x")]}]
                return run(out="".join(json.dumps(p) for p in pages))
            return super().__call__(args)
    assert merge.run_words("owner/repo", "abc123", [{"name": "b"}], Paged([[]])) == ["second page"]


def test_an_entry_without_a_run_id_falls_back_to_its_name():
    """Another app's details address is its own page, so the entry is matched by name."""
    rollup = [{**check_run("Scanner", conclusion="NEUTRAL"), "detailsUrl": "https://scanner.example.org"}]
    runs = [ran("Scanner", 7, "1 secret found", "2026-01-01T10:00:00Z")]
    message = merge.why_not_merged(rollup, "owner/repo", "abc123", FakeGh([[]], check_runs=runs))
    assert message == "not every check passed: Scanner: neutral (1 secret found)", message


def test_decision_comment_says_the_outcome_and_the_reason():
    assert merge.decision_comment(
        True, "a bot's patch bump of ws, touching only lockfiles and manifests") == (
        "Auto-merged, a bot's patch bump of ws, touching only lockfiles and manifests.")
    assert merge.decision_comment(
        False, "major move in web/package-lock.json: ws 7.5.13 to 8.23.1 (allowed up to minor)") == (
        "Auto-merge held, major move in web/package-lock.json: ws 7.5.13 to 8.23.1 (allowed up to minor).")


def test_decision_comment_without_a_reason_is_just_the_outcome():
    assert merge.decision_comment(True, "") == "Auto-merged."
    assert merge.decision_comment(False, "   ") == "Auto-merge held."


def test_decision_comment_never_mentions_an_account():
    """GitHub notifies the account named types for a bare @types/node."""
    assert merge.decision_comment(False, "it adds @types/node 24.1.0, and @scope/pkg.js (new)") == (
        "Auto-merge held, it adds `@types/node` 24.1.0, and `@scope/pkg.js` (new).")
    assert merge.decision_comment(True, "@octocat") == "Auto-merged, `@octocat`."
    # near misses: an address, a version after a name, and a name that stands in code already
    for reason in ("sent by bot@example.org", "ws@8.23.1 replaces ws@7.5.13", "run `npm i @types/node` first"):
        assert merge.decision_comment(True, reason) == f"Auto-merged, {reason}."
    assert merge.decision_comment(True, "a sentence about @types/node.") == (
        "Auto-merged, a sentence about `@types/node`.")


def test_leave_decision_posts_one_comment_on_the_pull_request():
    asked = []

    def gh(args):
        asked.append(args)
        return run(out="https://github.com/owner/repo/pull/7#issuecomment-1\n")
    assert merge.leave_decision("7", "owner/repo", False, "a major bump", gh=gh) == (
        True, "https://github.com/owner/repo/pull/7#issuecomment-1")
    assert asked == [["pr", "comment", "7", "--repo", "owner/repo", "--body", "Auto-merge held, a major bump."]]


def test_leave_decision_says_why_it_could_not_post():
    assert merge.leave_decision("7", None, True, "", gh=lambda a: run(code=1, err="HTTP 403: locked")) == (
        False, "HTTP 403: locked")


# --- the pull request and its checks are read over REST ---------------------

RATE_LIMIT = run(1, out='{"message":"API rate limit exceeded for user ID 1.","status":"403"}',
                 err="gh: API rate limit exceeded for user ID 1. (HTTP 403)")
NOT_FOUND = run(1, out='{"message":"Not Found","status":"404"}', err="gh: Not Found (HTTP 404)")


class Refusing(FakeGh):
    """gh whose first `refusals` reads of the pull request answer with `refusal`."""

    def __init__(self, *a, refusals=1, refusal=RATE_LIMIT, **kw):
        super().__init__(*a, **kw)
        self.refusals, self.refusal = refusals, refusal

    def __call__(self, args):
        if args[0] == "api" and "/pulls/" in args[1] and self.refusals > 0:
            self.calls.append(args)
            self.refusals -= 1
            return self.refusal
        return super().__call__(args)


def pull_reads(gh):
    return [c for c in gh.calls if c[0] == "api" and "/pulls/" in c[1]]


def test_merge_reads_the_head_and_its_checks_over_rest():
    gh = FakeGh([[check_run("tests")]])
    code, said_back = go(gh)
    assert code == 0 and gh.merged, said_back
    assert not any(c[:2] == ["pr", "view"] for c in gh.calls), "the rollup is never read through gh pr view"
    check_reads = [c[1] for c in gh.calls if c[0] == "api" and "/commits/" in c[1]]
    assert check_reads and all(f"/commits/{HEAD}/" in p for p in check_reads), check_reads


def test_merge_waits_out_a_rate_limit_instead_of_calling_it_a_failure():
    gh = Refusing([[check_run("tests")]], refusals=2)
    code, said_back = go(gh)
    assert code == 0 and gh.merged, said_back
    assert len(pull_reads(gh)) > 2


def test_merge_ends_with_4_when_the_rate_limit_outlasts_the_timeout():
    gh = Refusing([[check_run("tests")]], refusals=10**6)
    code, said_back = go(gh, timeout_s=60)
    assert code == 4 and "rate limit" in said_back and not gh.merged, said_back


def test_merge_stops_at_once_on_a_refusal_no_later_read_can_change():
    gh = Refusing([[check_run("tests")]], refusals=10**6, refusal=NOT_FOUND)
    code, said_back = go(gh)
    assert code == 4 and said_back.startswith("could not read the pull request") and not gh.merged
    assert len(pull_reads(gh)) == 1


def test_merge_refuses_a_red_check_read_over_rest():
    gh = FakeGh([[check_run("lint"), check_run("tests", conclusion="FAILURE")]])
    code, said_back = go(gh)
    assert code == 3 and "tests: failure" in said_back and not gh.merged
    assert not any(c[:2] == ["pr", "view"] for c in gh.calls)


def test_merge_never_takes_the_checks_of_another_commit():
    """The REST answer for an open pull request also names a merge commit GitHub made to test it, and
    an older head has checks of its own. Only the head this reading returned is judged, so green checks
    on any other commit never merge a head whose own check is still running."""
    class PerCommit(FakeGh):
        def __call__(self, args):
            if args[0] == "api" and "check-runs" in args[1]:
                self.calls.append(args)
                mine = f"/commits/{HEAD}/" in args[1]
                return run(out=json.dumps({"check_runs": [
                    {"id": 5, "name": "tests", "status": "in_progress" if mine else "completed",
                     "conclusion": None if mine else "success"}]}))
            return super().__call__(args)
    gh = PerCommit([[check_run("tests")]])
    code, said_back = go(gh, timeout_s=60)
    assert code == 2 and "tests" in said_back and not gh.merged, said_back


def test_pull_request_commits_and_security_alerts_read_every_page_or_say_why_not():
    calls = []

    def gh(args):
        calls.append(args)
        if "/pulls/7/commits" in args[1]:
            # gh api --paginate prints one JSON list a page, back to back
            return run(out=json.dumps([{"sha": "a" * 40}]) + json.dumps([{"sha": "b" * 40}]))
        if "/dependabot/alerts" in args[1]:
            return run(out=json.dumps([{"number": 3, "state": "open"}]))
        if "/pulls/8/commits" in args[1]:
            return run(1, err="gh: Not Found (HTTP 404)")
        if "/pulls/9/commits" in args[1]:
            return run(out=json.dumps({"message": "something else"}))
        return run(out=json.dumps([{"sha": "c" * 40}] * merge.COMMITS_LISTED))

    got = merge.pull_request_commits("7", "owner/repo", gh=gh)
    assert [c["sha"][0] for c in got] == ["a", "b"], got
    assert calls[0] == ["api", "repos/owner/repo/pulls/7/commits?per_page=100", "--paginate"], calls[0]
    assert merge.security_alerts("owner/repo", gh=gh) == [{"number": 3, "state": "open"}]
    assert calls[1][1] == "repos/owner/repo/dependabot/alerts?state=open&per_page=100", calls[1]
    gone = merge.pull_request_commits("8", "owner/repo", gh=gh)
    assert isinstance(gone, merge.Unreadable) and not gone.retry and "commits of pull request 8" in gone.reason, gone
    odd = merge.pull_request_commits("9", "owner/repo", gh=gh)
    assert isinstance(odd, merge.Unreadable) and "was not a list" in odd.reason, odd
    # GitHub lists a pull request's first commits only, so a full list may be missing some
    full = merge.pull_request_commits("10", "owner/repo", gh=gh)
    assert isinstance(full, merge.Unreadable) and not full.retry and "only the first 250" in full.reason, full


def test_the_wider_reading_of_an_update_is_asked_for_by_the_caller(monkeypatch):
    asked = []
    real = merge.dependency_bump.review

    def review(*a, **kw):
        asked.append(kw["follow"])
        return real(*a, **kw)

    monkeypatch.setattr(merge.dependency_bump, "review", review)
    for kw in ({}, {"dependency_follow": True}):
        code, said = go(FakeGh([[check_run("tests")]], pr=BOT_PR), dependency_bump="minor", **kw)
        assert code == 0, said
    assert merge.dependency_bump_review(BOT_PR, "minor", "", follow=True).ok
    assert asked == [False, True, True]


# ---------------------------------------------------------------------------
# the approval of the head, where the merge gate's settings ask for one
# ---------------------------------------------------------------------------

#: the exit of a head that is not approved, and the variable that names a settings file, as the documentation gives them
NOT_APPROVED, SETTINGS_ENV = 11, "CLAUDE_OPS_MERGE_GATE_CONFIG"


class NamedGh(FakeGh):
    """gh that also says what GitHub calls the repository, as `repos/<name>` answers for an old name of it too."""
    name = "owner/repo"

    def __call__(self, args):
        if args[0] == "api" and args[1] in ("repos/owner/repo", "repos/owner/old-name", "repos/{owner}/{repo}"):
            self.calls.append(args)
            return run(0 if self.name else 1, out=self.name + "\n", err="" if self.name else "HTTP 502")
        return super().__call__(args)


@pytest.fixture()
def gate(tmp_path):
    """Writes the settings at their default path: a list with owner/repo and a command that notes what it was asked
    and then runs `answer`. Returns the file of the notes."""
    from claude_ops.hooks import merge_gate
    notes = tmp_path / "asked"

    def write(answer="exit 0", repos=("Owner/Repo",), path=None, **more):
        program = tmp_path / "approved.sh"
        program.write_text(f'#!/bin/sh\necho "$@" >> {notes}\n{answer}\n')
        program.chmod(0o755)
        where = Path(path or merge_gate.DEFAULT_CONFIG)
        where.write_text(json.dumps({"approval": {"repositories": list(repos), "command": [str(program)], **more}}))
        return notes
    return write


def merged(gh):
    return any(c[:2] == ["pr", "merge"] for c in gh.calls)


def test_without_settings_nothing_is_asked_and_it_merges_as_before():
    gh = NamedGh([[check_run("a")]])
    code, said = go(gh)
    assert code == 0 and merged(gh), said
    assert ["api", "repos/owner/repo", "--jq", ".full_name"] not in gh.calls


def test_an_approved_head_merges_and_the_command_was_asked_for_exactly_that_head(gate):
    notes, gh = gate(), NamedGh([[check_run("a")]])
    code, said = go(gh)
    assert code == 0 and merged(gh), said
    assert notes.read_text().split() == ["owner/repo", "7", HEAD]


@pytest.mark.parametrize("answer, words", [
    ("echo 'ask the reviewer first' >&2; exit 2", "ask the reviewer first"),
    ("exit 3", "exited 3"),
    ("exec sleep 30", "did not answer within"),
])
def test_a_command_that_says_no_fails_or_is_silent_refuses(gate, answer, words):
    gate(answer, timeout=0.3, message="Ask for an approval.")
    gh = NamedGh([[check_run("a")]])
    code, said = go(gh)
    assert code == NOT_APPROVED and words in said and "Ask for an approval." in said
    assert not merged(gh)


def test_a_command_that_is_missing_or_not_set_refuses(gate):
    for command in (["/no/such/program"], []):
        gate(command=command)
        gh = NamedGh([[check_run("a")]])
        assert go(gh)[0] == NOT_APPROVED and not merged(gh)


def test_a_repository_that_is_not_listed_merges_without_an_approval(gate):
    notes, gh = gate("exit 2", repos=("owner/other",)), NamedGh([[check_run("a")]])
    code, said = go(gh)
    assert code == 0 and merged(gh) and not notes.exists(), said


@pytest.mark.parametrize("text", ["{", "[]", '{"approval": []}', '{"approval": {"repositories": "owner/repo"}}',
                                  '{"approval": {"command": ["true"]}}', '{"approval": {"repositories": [7]}}'])
def test_settings_that_are_there_and_cannot_be_read_refuse_every_merge(text):
    from claude_ops.hooks import merge_gate
    Path(merge_gate.DEFAULT_CONFIG).write_text(text)
    gh = NamedGh([[check_run("a")]])
    code, said = go(gh)
    assert code == NOT_APPROVED and "cannot" in said and not merged(gh)


def test_a_link_that_leads_nowhere_and_a_named_file_that_is_missing_refuse(monkeypatch, tmp_path):
    from claude_ops.hooks import merge_gate
    link = Path(merge_gate.DEFAULT_CONFIG)
    link.symlink_to(tmp_path / "gone.json")
    assert go(NamedGh([[check_run("a")]]))[0] == NOT_APPROVED
    link.unlink()
    assert go(NamedGh([[check_run("a")]]))[0] == 0
    monkeypatch.setenv(SETTINGS_ENV, str(tmp_path / "gone.json"))
    code, said = go(NamedGh([[check_run("a")]]))
    assert code == NOT_APPROVED and "is not there" in said


def test_settings_with_a_list_for_the_ship_script_alone_ask_nothing():
    from claude_ops.hooks import merge_gate
    Path(merge_gate.DEFAULT_CONFIG).write_text('{"repositories": ["owner/repo"]}')
    assert go(NamedGh([[check_run("a")]]))[0] == 0


def test_the_variable_adds_a_file_and_never_hides_the_one_at_the_default_path(gate, monkeypatch, tmp_path):
    from claude_ops.hooks import merge_gate
    gate("exit 2")
    (tmp_path / "other.json").write_text("{}")
    monkeypatch.setenv(SETTINGS_ENV, str(tmp_path / "other.json"))
    assert go(NamedGh([[check_run("a")]]))[0] == NOT_APPROVED
    Path(merge_gate.DEFAULT_CONFIG).unlink()
    gate("exit 2", path=tmp_path / "other.json")
    assert go(NamedGh([[check_run("a")]]))[0] == NOT_APPROVED
    monkeypatch.delenv(SETTINGS_ENV)
    env = {**os.environ, SETTINGS_ENV: str(tmp_path / "other.json")}
    assert go(NamedGh([[check_run("a")]]), env=env)[0] == NOT_APPROVED


def test_another_home_does_not_hide_the_settings_of_the_account(monkeypatch, tmp_path):
    from claude_ops.hooks import merge_gate
    monkeypatch.setattr(merge_gate, "DEFAULT_CONFIG", "~/.config/claude-ops/merge-gate.json")
    monkeypatch.setattr(merge_gate.pwd, "getpwuid", lambda uid: type("Account", (), {"pw_dir": "/account"}))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert merge_gate.settings_files() == [f"{tmp_path}/.config/claude-ops/merge-gate.json", "/account/.config/claude-ops/merge-gate.json"]


def test_an_old_name_and_no_name_are_judged_by_the_name_github_gives(gate):
    gate("exit 2")
    for repo in ("owner/old-name", None):
        gh = NamedGh([[check_run("a")]])
        code, said = merge.merge_when_green("7", repo, gh=gh, poll_s=0, settle_s=0, sleep=lambda s: None)
        assert code == NOT_APPROVED and not merged(gh), said
    gh = NamedGh([[check_run("a")]])
    gh.name = ""
    code, said = go(gh)
    assert code == NOT_APPROVED and "which repository" in said and not merged(gh)


def test_a_cascade_asks_for_each_and_stops_at_the_one_that_is_not_approved(gate):
    gate("exit 2")
    gh = NamedGh([[check_run("a")]])
    assert merge.not_approved("7", "owner/repo", HEAD, gh) != ""
    asked = []

    def one(n, repo, **kw):
        asked.append(n)
        return NOT_APPROVED, "not merged: not approved"
    states = lambda args: run(out=json.dumps({"number": 1, "state": "OPEN", "mergeable": "MERGEABLE",   # noqa: E731
                                              "mergeStateStatus": "CLEAN", "headRefOid": HEAD}))
    code, said = merge.cascade(["1", "2"], "owner/repo", gh=states, merge_one=one, sleep=lambda s: None)
    assert code == 3 and asked == ["1"] and "not approved" in said


def test_a_merge_that_a_script_runs_is_asked_too(gate, tmp_path):
    """The hook judges the calls of a session and never sees what a script starts, so this runs one: a shell script, a
    python and a gh of its own, with the settings where a machine keeps them."""
    home = tmp_path / "home"
    (home / ".config" / "claude-ops").mkdir(parents=True)
    settings = home / ".config" / "claude-ops" / "merge-gate.json"
    log = tmp_path / "gh.log"
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    checks = json.dumps({"check_runs": [{"id": 1, "name": "a", "status": "completed", "conclusion": "success"}]})
    gh.write_text(f"""#!/bin/sh
echo "$*" >> {log}
case "$*" in
  *"pr merge"*) touch {tmp_path}/done ;;
  *"--jq .full_name"*) echo owner/repo ;;
  *pulls/7*) if [ -e {tmp_path}/done ]; then echo '{json.dumps(rest_pr(merged=True))}'; else echo '{json.dumps(rest_pr())}'; fi ;;
  *check-runs*) echo '{checks}' ;;
  *actions/runs*) echo '{{"workflow_runs": []}}' ;;
  *status*) echo '{{"statuses": [], "total_count": 0}}' ;;
  *) exit 1 ;;
esac
""")
    gh.chmod(0o755)
    script = tmp_path / "release.sh"
    script.write_text(f"""#!/bin/sh
{sys.executable} -c "
import pwd, sys, types
pwd.getpwuid = lambda uid: types.SimpleNamespace(pw_dir='{home}')
from claude_ops import merge
code, said = merge.merge_when_green('7', 'owner/repo', poll_s=0, settle_s=0)
print(said)
sys.exit(code)"
""")

    def release():
        return subprocess.run(["sh", str(script)], capture_output=True, text=True, timeout=60,
                              env={"PATH": f"{gh.parent}:/usr/bin:/bin", "HOME": str(tmp_path / "elsewhere"),
                                   "PYTHONPATH": str(Path(merge.__file__).parents[1])})
    gate("echo no >&2; exit 2", path=settings)
    r = release()
    assert r.returncode == 11 and "not approved (no)" in r.stdout, r
    assert "pr merge" not in log.read_text()
    gate("exit 0", path=settings)
    r = release()
    assert r.returncode == 0 and "merged" in r.stdout and "pr merge" in log.read_text(), r


def test_a_home_of_the_account_that_this_program_may_not_look_into_is_passed_over(gate, monkeypatch, tmp_path):
    """A sandbox with a HOME of its own gets a permission error there, and that alone is no reason to refuse every merge."""
    from claude_ops.hooks import merge_gate
    closed = "/account/.config/claude-ops/merge-gate.json"
    monkeypatch.setattr(merge_gate, "DEFAULT_CONFIG", "~/.config/claude-ops/merge-gate.json")
    monkeypatch.setattr(merge_gate.pwd, "getpwuid", lambda uid: type("Account", (), {"pw_dir": "/account"}))
    monkeypatch.setenv("HOME", str(tmp_path))
    real = os.lstat

    def lstat(path, *a, **k):
        if str(path) == closed:
            raise PermissionError(13, "Permission denied", closed)
        return real(path, *a, **k)
    monkeypatch.setattr(merge_gate.os, "lstat", lstat)
    gh = NamedGh([[check_run("a")]])
    assert go(gh)[0] == 0 and merged(gh)
    mine = tmp_path / ".config" / "claude-ops" / "merge-gate.json"
    mine.parent.mkdir(parents=True)
    gate("exit 2", path=mine)
    assert go(NamedGh([[check_run("a")]]))[0] == NOT_APPROVED        # the settings of this HOME still count
    mine.unlink()
    monkeypatch.setenv(SETTINGS_ENV, closed)
    assert go(NamedGh([[check_run("a")]]))[0] == NOT_APPROVED        # and a file that is named has to be read
    monkeypatch.delenv(SETTINGS_ENV)
    monkeypatch.setenv("HOME", "/account")
    assert go(NamedGh([[check_run("a")]]))[0] == NOT_APPROVED        # as has the one under HOME


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_file_in_the_home_of_the_account_that_is_there_and_closed_still_refuses(gate, monkeypatch, tmp_path):
    from claude_ops.hooks import merge_gate
    monkeypatch.setattr(merge_gate, "DEFAULT_CONFIG", "~/.config/claude-ops/merge-gate.json")
    monkeypatch.setattr(merge_gate.pwd, "getpwuid", lambda uid: type("Account", (), {"pw_dir": str(tmp_path / "account")}))
    monkeypatch.setenv("HOME", str(tmp_path / "other"))
    there = tmp_path / "account" / ".config" / "claude-ops" / "merge-gate.json"
    there.parent.mkdir(parents=True)
    gate("exit 0", path=there)
    there.chmod(0)
    code, said = go(NamedGh([[check_run("a")]]))
    assert code == NOT_APPROVED and "cannot be read" in said
