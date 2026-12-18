"""pr_list reads every pull request gh lists, and never returns part of the list as all of it."""
from __future__ import annotations

import json
import subprocess

from claude_ops import cli, pr_changes, pr_list, rescan


class FakeGh:
    """`gh pr list` over `count` open pull requests, newest first, honouring --limit as gh does."""

    def __init__(self, count: int, code: int = 0, out: str | None = None, err: str = ""):
        self.count, self.code, self.out, self.err = count, code, out, err
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        assert argv[:3] == ["gh", "pr", "list"], argv
        limit = int(argv[argv.index("--limit") + 1])
        fields = argv[argv.index("--json") + 1].split(",")
        rows = [{f: (n if f == "number" else f"{f}-{n}") for f in fields}
                for n in range(self.count, 0, -1)][:limit]
        out = json.dumps(rows) if self.out is None else self.out
        return subprocess.CompletedProcess(argv, self.code, out, self.err)

    def limits(self) -> list[int]:
        return [int(a[a.index("--limit") + 1]) for a, _kw in self.calls]


def test_more_than_one_page_is_read_whole():
    gh = FakeGh(1200)
    rows, why = pr_list.read("number,headRefName", "owner/repo", run=gh)
    assert why is None
    assert [r["number"] for r in rows] == list(range(1200, 0, -1)), "every one, newest first, none dropped"
    assert gh.limits() == [1000, 5000], "the first answer filled its limit, so it asked again with a larger one"
    gh = FakeGh(450)
    rows, why = pr_list.read("number", run=gh, first=200)
    assert why is None and len(rows) == 450 and gh.limits() == [200, 1000]


def test_an_answer_shorter_than_its_limit_is_complete_in_one_call():
    for count in (0, 5, 450, 999):
        gh = FakeGh(count)
        rows, why = pr_list.read(["number"], run=gh)
        assert why is None and len(rows) == count and gh.limits() == [1000], count


def test_an_answer_exactly_the_limit_is_asked_again():
    gh = FakeGh(1000)
    rows, why = pr_list.read("number", run=gh)
    assert why is None and len(rows) == 1000
    assert gh.limits() == [1000, 5000], "1000 rows for a limit of 1000 may hide a 1001st, so it is asked again"


def test_filling_the_ceiling_returns_no_rows_and_says_why():
    gh = FakeGh(5000)
    rows, why = pr_list.read("number", run=gh, first=100, ceiling=1000)
    assert rows == [], "part of the list is never returned as if it were all of it"
    assert "1000" in why and "missing" in why, why
    assert gh.limits() == [100, 500, 1000]


def test_a_failure_returns_no_rows_and_names_it():
    rows, why = pr_list.read("number", run=FakeGh(3, code=1, err="gh: To get started, run gh auth login\nmore"))
    assert rows == [] and why == "gh exited 1: gh: To get started, run gh auth login"
    rows, why = pr_list.read("number", run=FakeGh(3, out="{}"))
    assert rows == [] and why == "gh answered something that is not a listing"
    rows, why = pr_list.read("number", run=FakeGh(3, out="not json"))
    assert rows == [] and why == "gh answered something that is not a listing"

    def broken(argv, **kw):
        raise OSError("no gh")
    rows, why = pr_list.read("number", run=broken)
    assert rows == [] and why == "gh could not run: no gh"


def test_filters_reach_gh_and_cwd_and_env_only_when_given():
    gh = FakeGh(2)
    pr_list.read("number", "owner/repo", state="closed", base="main", head="topic", run=gh)
    argv, kw = gh.calls[0]
    assert argv[argv.index("--state") + 1] == "closed"
    assert argv[argv.index("--repo") + 1] == "owner/repo"
    assert argv[argv.index("--base") + 1] == "main" and argv[argv.index("--head") + 1] == "topic"
    assert "cwd" not in kw and "env" not in kw, "a stand-in for run needs neither unless the caller gives one"
    gh = FakeGh(2)
    pr_list.read("number", cwd="/somewhere", env={"PATH": "/bin"}, run=gh)
    _argv, kw = gh.calls[0]
    assert kw["cwd"] == "/somewhere" and kw["env"] == {"PATH": "/bin"}
    assert "--repo" not in gh.calls[0][0], "without a repository gh lists the one of cwd"


def test_the_command_prints_every_row_or_a_reason(monkeypatch, capsys):
    gh = FakeGh(1250)
    monkeypatch.setattr(pr_list.subprocess, "run", gh)
    assert cli.main(["pr-list", "--json", "number,headRefName", "--lines"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1250 and lines[0] == "1250 headRefName-1250" and lines[-1] == "1 headRefName-1"
    assert cli.main(["pr-list", "--json", "number"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1250
    monkeypatch.setattr(pr_list.subprocess, "run", FakeGh(1, code=1, err="no network"))
    assert cli.main(["pr-list", "--json", "number"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "pr-list: gh exited 1: no network" in captured.err


def test_pr_changes_lists_every_open_pull_request():
    gh = FakeGh(1200)
    prs, why = pr_changes.list_prs("owner/repo", run=gh)
    assert why is None and len(prs) == 1200, "pr-changes used to stop at the newest 200"
    assert prs[-1] == {"number": 1, "branch": "headRefName-1", "base": "baseRefName-1",
                       "title": "title-1", "head": "headRefOid-1", "created": "createdAt-1"}


def test_rescan_reads_every_pull_request_based_on_a_branch():
    population = FakeGh(1200)

    def gh(args):
        return population(["gh", *args])
    assert rescan.based_on("topic", "owner/repo", gh) == list(range(1, 1201)), "gh's default stopped at 30"
    argv = population.calls[0][0]
    assert argv[argv.index("--base") + 1] == "topic"
    failing = FakeGh(1, code=1)
    assert rescan.based_on("topic", "owner/repo", lambda args: failing(["gh", *args])) is None
