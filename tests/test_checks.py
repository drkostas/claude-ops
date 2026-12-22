"""claude-ops checks: wait for a pull request's checks over REST, and say in the exit status how they ended."""
import json
import subprocess

import pytest

from claude_ops import checks, cli, merge

HEAD = "1234567890abcdef"


def run(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


# what gh api prints for each refusal: the message on stderr, the answer's body on stdout
RATE_LIMIT = run(1, out='{"message":"API rate limit exceeded for user ID 1.","status":"403"}',
                 err="gh: API rate limit exceeded for user ID 1. (HTTP 403)")
NOT_FOUND = run(1, out='{"message":"Not Found","status":"404"}', err="gh: Not Found (HTTP 404)")
NO_ACCESS = run(1, out='{"message":"Resource not accessible by integration","status":"403"}',
                err="gh: Resource not accessible by integration (HTTP 403)")


def ran(name, status="completed", conclusion="success", run_id=None, title=""):
    """A check run as the REST API lists it."""
    return {"id": run_id, "name": name, "status": status, "conclusion": conclusion,
            "output": {"title": title, "summary": ""}}


class Rest:
    """gh over the REST API for one pull request. Each read of the pull request takes the next entry of
    `looks` (the last one stays): the head's check runs, or a CompletedProcess the read answers with
    instead. An entry (sha, runs) is a look at which GitHub still named another commit as the head.
    `statuses` are the head's commit statuses and `in_flight` its unfinished workflow runs. A
    read of the checks of any commit but the head fails the test."""

    def __init__(self, looks, statuses=(), in_flight=()):
        self.looks, self.statuses, self.in_flight = list(looks), list(statuses), list(in_flight)
        self.now, self.head, self.calls = [], HEAD, []

    def __call__(self, args):
        self.calls.append(args)
        path = args[1] if args[0] == "api" else ""
        if "/pulls/" in path:
            look = self.looks.pop(0) if len(self.looks) > 1 else self.looks[0]
            if isinstance(look, subprocess.CompletedProcess):
                return look
            self.head, self.now = look if isinstance(look, tuple) else (HEAD, look)
            return run(out=json.dumps({"state": "open", "merged": False, "head": {"sha": self.head},
                                       "base": {"ref": "main"}, "merge_commit_sha": "feedface0000"}))
        if "check-runs" in path:
            assert f"/commits/{self.head}/" in path, path
            return run(out=json.dumps({"check_runs": self.now}))
        if path.split("?")[0].endswith("/status"):
            assert f"/commits/{self.head}/" in path, path
            return run(out=json.dumps({"state": "pending", "statuses": self.statuses,
                                       "total_count": len(self.statuses)}))
        if "actions/runs" in path:
            return run(out=json.dumps({"workflow_runs": self.in_flight}))
        if "required_status_checks" in path:
            return run(1, out='{"message":"Branch not protected","status":"404"}',
                       err="gh: Branch not protected (HTTP 404)")
        raise AssertionError(f"unexpected gh call {args}")


def judge(gh, **kw):
    """(code, line, the sleeps it took) on a clock that moves only when it sleeps."""
    t, sleeps = [0.0], []

    def sleep(s):
        sleeps.append(s)
        t[0] += s
    kw.setdefault("wait", True)
    code, said = checks.judge("7", "owner/repo", gh=gh, sleep=sleep, clock=lambda: t[0], **kw)
    return code, said, sleeps


def test_all_green_gives_0():
    code, said, _ = judge(Rest([[ran("lint"), ran("tests")]]))
    assert code == 0 and HEAD[:12] in said and "2 checks" in said, said


def test_one_failed_gives_3_and_names_it_with_its_own_words():
    gh = Rest([[ran("lint"), ran("tests", conclusion="failure", run_id=9, title="2 tests failed")]])
    code, said, _ = judge(gh)
    assert code == 3 and "tests: failure (2 tests failed)" in said and "lint" not in said, said


def test_a_failure_of_the_commit_before_a_push_is_not_the_new_ones():
    """GitHub can name the previous commit as the head for a few seconds after a push."""
    before = ("0" * 40, [ran("tests", conclusion="failure", title="2 tests failed")])
    code, said, sleeps = judge(Rest([before, [], [ran("tests", status="queued", conclusion=None)], [ran("tests")]]))
    assert code == 0 and HEAD[:12] in said, said
    code, said, _ = judge(Rest([before, [ran("lint", conclusion="failure", title="1 error")]]))
    assert code == 3 and "lint: failure (1 error)" in said and "tests" not in said, said


def test_a_failure_is_read_twice_before_it_ends_the_wait():
    failed = [ran("tests", conclusion="failure")]
    code, _, sleeps = judge(Rest([failed]))
    assert code == 3 and sleeps == [checks.INTERVAL_S], "one interval more, and no longer"
    code, said, sleeps = judge(Rest([failed, [ran("tests", status="in_progress", conclusion=None)], [ran("tests")]]))
    assert code == 0, f"a check run again after it failed is waited for: {said}"
    code, _, sleeps = judge(Rest([failed]), timeout_s=0)
    assert code == 3 and sleeps == [], "with no time left the first look decides"
    code, _, sleeps = judge(Rest([failed]), wait=False)
    assert code == 3 and sleeps == [], "without --wait there is one look"


def test_a_rate_limit_then_green_gives_0():
    code, said, sleeps = judge(Rest([RATE_LIMIT, RATE_LIMIT, [ran("tests")]]))
    assert code == 0, said
    assert sleeps[:2] == [checks.INTERVAL_S] * 2, "each refusal waits one interval and reads again"


def test_refusals_until_the_timeout_give_4():
    code, said, sleeps = judge(Rest([RATE_LIMIT]), timeout_s=300)
    assert code == 4 and "rate limit" in said and "until the timeout" in said, said
    assert sum(sleeps) >= 300


def test_pending_at_the_timeout_gives_2():
    code, said, _ = judge(Rest([[ran("tests", status="in_progress", conclusion=None)]]), timeout_s=300)
    assert code == 2 and "still running" in said and "tests" in said, said


def test_a_refusal_no_later_read_can_change_ends_at_once():
    for refusal in (NOT_FOUND, NO_ACCESS):
        code, said, sleeps = judge(Rest([refusal]))
        assert code == 4 and sleeps == [], said


def test_a_rate_limit_is_told_from_a_refusal_by_its_words():
    """A near miss. Both answer HTTP 403, and only the rate limit's words make a second read worth it."""
    limited, denied = merge._refused(RATE_LIMIT, "x"), merge._refused(NO_ACCESS, "x")
    assert limited.retry and limited.rate_limited
    assert not denied.retry and not denied.rate_limited
    assert merge._refused(run(1, err="gh: You have exceeded a secondary rate limit (HTTP 403)"), "x").rate_limited
    assert merge._refused(run(1, out="HTTP/2.0 403 Forbidden\nX-Ratelimit-Remaining: 0\n"), "x").rate_limited
    assert not merge._refused(run(1, out="HTTP/2.0 502\nX-Ratelimit-Remaining: 4535\n"), "x").rate_limited
    assert merge._refused(run(1, err="gh: Server Error (HTTP 502)"), "x").retry
    assert merge._refused(run(1, err="error connecting to api.github.com"), "x").retry


def test_a_combined_status_with_no_statuses_is_not_pending():
    """GitHub's combined status says "pending" for a commit with no status at all. Only the statuses
    themselves count, or a pull request whose checks are all check runs would wait for ever."""
    code, said, _ = judge(Rest([[ran("tests")]], statuses=[]))
    assert code == 0, said


def test_a_failed_commit_status_gives_3():
    code, said, _ = judge(Rest([[ran("tests")]], statuses=[{"context": "ci/legacy", "state": "failure"}]))
    assert code == 3 and "ci/legacy: failure" in said, said


def test_a_green_check_waits_for_a_run_still_going():
    gh = Rest([[ran("scan")]], in_flight=[{"name": "Tests", "status": "in_progress"}])
    code, said, _ = judge(gh, timeout_s=120)
    assert code == 2 and "Tests (in_progress)" in said, said


def test_green_counts_only_once_it_has_held():
    code, said, sleeps = judge(Rest([[ran("tests")]]), settle_s=60)
    assert code == 0 and sum(sleeps) >= 60, said


def test_no_checks_yet_keeps_waiting():
    """A wait can start before any check exists, so no checks is not an answer until the timeout."""
    code, said, _ = judge(Rest([[], [], [ran("tests")]]))
    assert code == 0, said
    code, said, _ = judge(Rest([[]]), timeout_s=120)
    assert code == 2 and "no checks" in said, said


def test_without_wait_it_reads_once():
    code, said, sleeps = judge(Rest([[ran("tests", status="queued", conclusion=None)]]), wait=False)
    assert code == 2 and sleeps == [] and "timeout" not in said, said
    code, said, sleeps = judge(Rest([[ran("tests")]]), wait=False)
    assert code == 0 and sleeps == [], said
    code, said, sleeps = judge(Rest([RATE_LIMIT]), wait=False)
    assert code == 4 and sleeps == [] and "rate limit" in said and "timeout" not in said, said


def test_every_page_of_check_runs_is_read():
    class Paged(Rest):
        def __call__(self, args):
            if args[0] == "api" and "check-runs" in args[1]:
                self.calls.append(args)
                pages = [{"check_runs": [ran("a")]}, {"check_runs": [ran("b", conclusion="failure")]}]
                return run(out="".join(json.dumps(p) for p in pages))
            return super().__call__(args)
    code, said, _ = judge(Paged([[]]))
    assert code == 3 and "b: failure" in said, said


def test_the_rollup_has_the_shape_the_decision_reads():
    rollup = merge.rollup_of([ran("tests", run_id=11)],
                             [{"context": "ci/x", "state": "pending", "target_url": "https://ci.example.org"}])
    assert (rollup[0]["status"], rollup[0]["conclusion"], rollup[0]["databaseId"]) == ("COMPLETED", "SUCCESS", 11)
    assert merge._run_id(rollup[0]) == 11
    assert merge.verdict(rollup) == ("waiting", ["ci/x"])


def test_the_command_is_wired_with_its_help(capsys):
    assert "checks" in cli.TOOLS
    with pytest.raises(SystemExit) as e:
        cli.main(["checks", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "--wait" in out and "--timeout" in out and "--interval" in out


def test_wrong_arguments_end_with_1_never_2(capsys):
    """2 means still running, so a usage error must not end with it."""
    with pytest.raises(SystemExit) as e:
        checks.main([])
    assert e.value.code == 1
    with pytest.raises(SystemExit) as e:
        checks.main(["7", "--interval", "-5"])
    assert e.value.code == 1


def test_the_command_prints_the_line_and_returns_the_code(monkeypatch, capsys):
    monkeypatch.setattr(checks, "judge", lambda *a, **k: (3, "not every check passed: tests: failure"))
    assert checks.main(["7", "--repo", "owner/repo", "--wait"]) == 3
    assert "tests: failure" in capsys.readouterr().err
