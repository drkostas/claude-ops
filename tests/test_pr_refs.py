import datetime as dt
import json
import re
import subprocess
import types

from claude_ops import pr_refs


def _gh(answers, calls=None, rc=0, raise_=None):
    """A stand-in for gh: answers {(owner/name, number): node}, recording each query it was given."""
    def run(argv, input=None, **kw):
        if raise_:
            raise raise_
        q = json.loads(input)["query"]
        if calls is not None:
            calls.append(q)
        data = {}
        heads = list(re.finditer(r'(r\d+): repository\(owner: "([^"]+)", name: "([^"]+)"\)', q))
        for k, h in enumerate(heads):
            body = q[h.end():heads[k + 1].start() if k + 1 < len(heads) else len(q)]
            got = {}
            for n in re.findall(r"i(\d+): issueOrPullRequest", body):
                node = answers.get((f"{h.group(2)}/{h.group(3)}", int(n)))
                if node is not None:
                    got[f"i{n}"] = node
            data[h.group(1)] = got
        return types.SimpleNamespace(returncode=rc, stdout=json.dumps({"data": data}), stderr="")
    return run


MERGED = {"__typename": "PullRequest", "state": "MERGED", "mergedAt": "2026-10-28T09:00:00Z", "closedAt": None}
OPEN = {"__typename": "PullRequest", "state": "OPEN", "mergedAt": None, "closedAt": None}
DROPPED = {"__typename": "PullRequest", "state": "CLOSED", "mergedAt": None, "closedAt": "2026-11-02T10:00:00Z"}
ISSUE = {"__typename": "Issue", "state": "CLOSED", "closedAt": "2026-11-03T10:00:00Z"}


def test_refs_finds_bare_and_qualified_once_each_in_order():
    text = "After #12 merges, rebase #14 onto #12, and other/thing#7 too."
    assert pr_refs.refs(text, "owner/project") == [("owner/project", 12), ("owner/project", 14), ("other/thing", 7)]


def test_refs_skips_near_misses():
    # a hexadecimal id, a path with an anchor, a word with a number, a doubled hash, a markdown heading
    text = "item #3d6a, kernel/core/env.py#12, PR#5, ##9, see docs#4 and &#38; # 6"
    assert pr_refs.refs(text, "owner/project") == []


def test_bare_refs_need_a_repository():
    assert pr_refs.refs("#12 and other/thing#7") == [("other/thing", 7)]
    assert pr_refs.annotate("only #12", lookup=lambda w: {}) == "only #12"


def test_annotate_writes_each_state_after_the_first_mention():
    run = _gh({("owner/project", 12): MERGED, ("owner/project", 14): OPEN,
               ("owner/project", 15): DROPPED, ("owner/project", 16): ISSUE})
    out = pr_refs.annotate("After #12 merges, rebase #14 onto #12. #15 and #16 are done.", "owner/project",
                           lookup=lambda w: pr_refs.states(w, run=run))
    assert out == ("After #12 (merged on 28 Oct 2026) merges, rebase #14 (open) onto #12. "
                   "#15 (closed without merging on 2 Nov 2026) and #16 (closed on 3 Nov 2026) are done.")


def test_one_request_for_many_references_and_a_missing_one_is_unknown():
    calls = []
    run = _gh({("owner/project", n): OPEN for n in range(1, 21)}, calls)
    text = " ".join(f"#{n}" for n in range(1, 22))
    out = pr_refs.annotate(text, "owner/project", lookup=lambda w: pr_refs.states(w, run=run))
    assert len(calls) == 1
    assert out.count("(open)") == 20 and out.endswith("#21 (state unknown)")


def test_requests_are_split_past_the_limit():
    calls = []
    run = _gh({}, calls)
    pr_refs.states([("owner/project", n) for n in range(1, pr_refs.PER_REQUEST + 2)], run=run)
    assert len(calls) == 2


def test_gh_failing_writes_unknown_never_a_guess():
    for run in (_gh({}, raise_=subprocess.TimeoutExpired("gh", 20)), _gh({}, raise_=OSError("no gh"))):
        out = pr_refs.annotate("#12", "owner/project", lookup=lambda w, run=run: pr_refs.states(w, run=run))
        assert out == "#12 (state unknown)"

    def boom(w):
        raise RuntimeError("broken")
    assert pr_refs.annotate("#12", "owner/project", lookup=boom) == "#12 (state unknown)"


def test_a_second_run_changes_nothing():
    run = _gh({("owner/project", 12): MERGED})
    once = pr_refs.annotate("after #12", "owner/project", lookup=lambda w: pr_refs.states(w, run=run))
    assert pr_refs.annotate(once, "owner/project", lookup=lambda w: pr_refs.states(w, run=run)) == once


def test_repositories_are_matched_without_case():
    run = _gh({("Owner/Project", 12): OPEN})
    out = pr_refs.annotate("Owner/Project#12 and #12", "owner/project",
                           lookup=lambda w: {(r, n): v for (r, n), v in pr_refs.states(
                               [("Owner/Project", 12)], run=run).items()})
    assert out == "Owner/Project#12 (open) and #12"


def test_describe_dates_and_states():
    assert pr_refs.describe(None) == "state unknown"
    assert pr_refs.describe({"kind": "pr", "state": "open", "on": None}) == "open"
    assert pr_refs.describe({"kind": "pr", "state": "merged", "on": dt.date(2026, 10, 28)}) == "merged on 28 Oct 2026"


def test_annotate_many_asks_once_for_every_text():
    calls = []
    run = _gh({("owner/project", 12): MERGED, ("owner/project", 14): OPEN}, calls)
    out = pr_refs.annotate_many(["after #12", "no reference here", "rebase #14 onto #12"], "owner/project",
                                lookup=lambda w: pr_refs.states(w, run=run))
    assert len(calls) == 1
    assert out == ["after #12 (merged on 28 Oct 2026)", "no reference here", "rebase #14 (open) onto #12 (merged on 28 Oct 2026)"]
    assert pr_refs.annotate_many(["nothing", "here"], "owner/project", lookup=lambda w: 1 / 0) == ["nothing", "here"]


def test_env_reaches_gh(monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append(kw.get("env"))
        return types.SimpleNamespace(returncode=0, stdout='{"data": {}}', stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(pr_refs.states, "__kwdefaults__", {**pr_refs.states.__kwdefaults__, "run": run})
    pr_refs.annotate("#1", "owner/project", env={"A": "1"})
    pr_refs.annotate_many(["#2"], "owner/project", env={"B": "2"})
    assert seen == [{"A": "1"}, {"B": "2"}]


def test_clip_never_splits_a_reference():
    assert pr_refs.clip("after #3002 merges", 9) == "after"
    assert pr_refs.clip("after #3002 merges", 11) == "after #3002"
    assert pr_refs.clip("short", 200) == "short"
    assert pr_refs.clip("owner/project#12 is next", 15) == ""
    assert pr_refs.clip("plain words only here", 8) == "plain wo"


def test_mentions_read_every_spelling_once_and_in_order():
    text = ("See https://github.com/owner/project/pull/7 and tool pull request 12, then tool#13, "
            "other/thing#4, PR 15 and #16. Not a mention: #3d6a or page#2.")
    got = pr_refs.mentions(text, "owner/project", {"tool": "owner/tool"})
    assert [(m.repo, m.number) for m in got] == [
        ("owner/project", 7), ("owner/tool", 12), ("owner/tool", 13), ("other/thing", 4),
        ("owner/project", 15), ("owner/project", 16)]
    assert all(text[m.start:m.end].rstrip().endswith(str(m.number)) for m in got)
    bare = pr_refs.mentions("#16 and pull request 9 and other/thing#4")
    assert [(m.repo, m.number) for m in bare] == [("other/thing", 4)]


def test_claimed_live_needs_the_sentence_to_say_so_about_that_number():
    def claims(text):
        return [m.number for m in pr_refs.mentions(text, "owner/project", {"tool": "owner/tool"})
                if pr_refs.claimed_live(text, m)]

    assert claims("#12 is live.") == [12]
    assert claims("#12 (merge abc1234) is now live, and #13 is replaced.") == [12]
    assert claims("Live since 3 Nov in tool pull request 14.") == [14]
    assert claims("The repair is live through #15 and #16 shipped.") == [15, 16]
    assert claims("#12 is not live yet.") == []
    assert claims("It closes when #12 is live.") == []
    assert claims("#12 was closed without a merge. What it asked for is live.") == []
    assert claims("Two fixes are live. See pull request 17.") == []
    assert claims("Check whether #12 is live") == []
    assert claims("Do you know that #12 is live?") == []
    assert claims("#12 is live once the deploy ends.") == []
    assert claims("It goes live in #12 when the release runs.") == []
    assert claims("#12 is live and runs once per pass.") == [12]
    assert claims("#12 is live? #13 is live.") == [13]


def test_a_count_or_a_date_after_the_word_is_no_mention():
    def numbers(text):
        return [m.number for m in pr_refs.mentions(text, "owner/project", {"tool": "owner/tool"})]

    assert numbers("a pull request 3 days old and the PR 2026-12-23") == []
    assert numbers("tool PR 2 files long") == []
    assert numbers("PR #3 days ago, PR 4 is open, pull request 5.") == [3, 4, 5]
