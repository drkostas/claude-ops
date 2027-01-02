"""pr_changes: what open pull requests change, by file and function, matched against a text. The
repository, its branches and the pull requests are invented in a temporary folder; gh is stood in
for by a listing."""
import json
import os
import subprocess

import pytest

from claude_ops import cli
from claude_ops import pr_changes as pc

PY = '''import os


def spawn_helpers(conn):
    return 1


def kept_by_owner(conn, owner, it):
    return None


class Dispatcher:
    def move(self, it):
        return it

    def keep(self, it):
        return None
'''
SQL = '''BEGIN;
CREATE OR REPLACE VIEW unanswered_comments AS
  SELECT 1;
CREATE OR REPLACE FUNCTION task_owner(uuid) RETURNS text AS $$
  SELECT 'x';
$$ LANGUAGE sql;
INSERT INTO t VALUES (1);
COMMIT;
'''
SH = '''#!/bin/bash
tell() {
  echo "$1"
}
settle_taken() {
  echo taken
}
echo done
'''
TS = '''export function routeFor(page) {
  return page;
}
const helper = (x) => x;
export class Board {
  render() {}
}
'''


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "src").mkdir()
    (r / "src" / "dispatch.py").write_text(PY)
    (r / "views.sql").write_text(SQL)
    (r / "chain.sh").write_text(SH)
    (r / "app.ts").write_text(TS)
    (r / "NOTES.md").write_text("notes\n")
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "first")
    # a branch that changes kept_by_owner, the SQL function, the shell function and the notes
    git(r, "checkout", "-q", "-b", "fix/keep")
    (r / "src" / "dispatch.py").write_text(PY.replace("    return None\n\n\nclass", "    return 'kept'\n\n\nclass"))
    (r / "views.sql").write_text(SQL.replace("SELECT 'x';", "SELECT 'y';"))
    (r / "chain.sh").write_text(SH.replace("echo taken", "echo taken twice"))
    (r / "NOTES.md").write_text("notes\nmore\n")
    git(r, "commit", "-q", "-am", "keep")
    # a branch that changes a method and the TypeScript class, and adds a module-level line
    git(r, "checkout", "-q", "main")
    git(r, "checkout", "-q", "-b", "feat/board")
    (r / "src" / "dispatch.py").write_text(PY.replace("        return it\n", "        return [it]\n") + "LIMIT = 3\n")
    (r / "app.ts").write_text(TS.replace("  render() {}", "  render() { return 1; }"))
    git(r, "commit", "-q", "-am", "board")
    git(r, "checkout", "-q", "main")
    return r


PRS = [{"number": 12, "branch": "fix/keep", "base": "main", "title": "Keep open questions"},
       {"number": 13, "branch": "feat/board", "base": "main", "title": "The board renders"}]


def test_diff_ranges_reads_the_new_side_and_a_pure_deletion():
    diff = ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -3,0 +4,2 @@ def f():\n+a\n+b\n"
            "@@ -10 +12,0 @@ def g():\n-c\n@@ -20,2 +21 @@\n-d\n-e\n+f\n")
    assert pc.diff_ranges(diff) == {"x.py": [(4, 5), (12, 12), (21, 21)]}


def test_definitions_by_language():
    assert pc.definitions("a.py", PY) == [("spawn_helpers", 4, 5), ("kept_by_owner", 8, 9), ("Dispatcher", 12, 17),
                                          ("move", 13, 14), ("keep", 16, 17)]
    assert pc.definitions("a.py", "def broken(:\n") == []
    assert pc.definitions("v.sql", SQL) == [("unanswered_comments", 2, 3), ("task_owner", 4, 6)]
    assert pc.definitions("c.sh", SH) == [("tell", 2, 4), ("settle_taken", 5, 7)]
    assert pc.definitions("a.ts", TS) == [("routeFor", 1, 3), ("helper", 4, 4), ("Board", 5, 7)]
    assert pc.definitions("notes.md", "# x\n") == []


def test_functions_in_names_each_definition_a_change_touches_once():
    defs = pc.definitions("a.py", PY)
    assert pc.functions_in(defs, [(9, 9)]) == ["kept_by_owner"]
    assert pc.functions_in(defs, [(14, 14), (14, 14)]) == ["Dispatcher", "move"]
    assert pc.functions_in(defs, [(1, 1)]) == []


def test_changes_reads_each_open_pull_request_from_its_branch(repo):
    rows = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")
    by = {r["number"]: r["files"] for r in rows}
    assert by[12] == {"src/dispatch.py": ["kept_by_owner"], "views.sql": ["task_owner"],
                      "chain.sh": ["settle_taken"], "NOTES.md": []}
    assert by[13] == {"src/dispatch.py": ["Dispatcher", "move"], "app.ts": ["Board"]}
    assert rows[0]["title"] == "Keep open questions" and rows[0]["branch"] == "fix/keep"


def test_a_branch_git_cannot_read_is_unread_with_the_reason_never_empty(repo, tmp_path, capsys):
    gone = {"number": 9, "branch": "gone", "base": "main", "title": "Not fetched"}
    rows = pc.changes(None, str(repo), prs=[gone], cache=None, ref_prefix="")
    assert rows == [{**gone, "files": {}, "unread": f"gone is not in {repo}"}]
    assert pc.read_files(str(repo), "main", "gone", ref_prefix="origin/") == ({}, f"origin/gone is not in {repo} (git fetch origin gone)")
    assert pc.read_files(str(repo), "nowhere", "fix/keep", ref_prefix="") == ({}, f"nowhere is not in {repo}")
    assert pc.pr_files(str(repo), "main", "gone", ref_prefix="") == {}
    # the warning lines say so, after the overlaps, and the command exits 2 when nothing was found
    listing = pc.changes(None, str(repo), prs=PRS + [gone], cache=None, ref_prefix="")
    lines = pc.warnings("fix kept_by_owner", listing=listing)
    assert lines == ["open pull request #12 (Keep open questions) already changes kept_by_owner in src/dispatch.py",
                     f"open pull request #9 (Not fetched) could not be read: gone is not in {repo}"]
    assert pc.warnings("fix kept_by_owner", listing=listing, with_unread=False) == lines[:1]
    assert pc.unread_lines(listing) == lines[1:] and pc.unread_lines(listing[:2]) == []
    prs = tmp_path / "prs.json"
    prs.write_text(json.dumps(PRS + [gone]))
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--text", "nothing named"])
    out = capsys.readouterr()
    assert rc == 2 and out.out.strip() == lines[1]
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--text", "kept_by_owner"])
    assert rc == 1 and capsys.readouterr().out.splitlines() == lines
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--text", "nothing", "--json"])
    out = capsys.readouterr()
    assert rc == 2 and json.loads(out.out) == [] and out.err.strip() == lines[1], "the JSON stays JSON; the unread line goes to stderr"
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs)])
    out = capsys.readouterr().out
    assert rc == 2 and f"#9 gone: Not fetched\n   could not be read: gone is not in {repo}" in out
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert rc == 2 and rows[2]["unread"] == f"gone is not in {repo}" and "unread" not in rows[0]


def test_a_bare_clone_and_a_git_folder_read_the_same_as_the_working_tree(repo, tmp_path):
    # every read is of refs and objects, so a bare clone (a server's or a cache's) and a .git folder
    # answer the same files and functions as the working tree, and neither is refused as unread
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(bare)], check=True, capture_output=True)
    tree = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")
    assert all(r["files"] and "unread" not in r for r in tree)
    for folder in (bare, repo / ".git"):
        rows = pc.changes(None, str(folder), prs=PRS, cache=None, ref_prefix="")
        assert [r.get("unread") for r in rows] == [None, None], folder
        assert [r["files"] for r in rows] == [r["files"] for r in tree], folder
        top, common, why = pc.folder_of(str(folder))
        assert (top, why) == (str(folder.resolve()), "") and common == str(folder.resolve())


def test_a_folder_that_is_no_repository_reads_nothing_and_says_so(repo, tmp_path, capsys):
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    rows = pc.changes(None, str(nowhere), prs=PRS, cache=None, ref_prefix="")
    assert [r["files"] for r in rows] == [{}, {}]
    assert all(r["unread"].startswith(f"{nowhere} is not a git repository (fatal: not a git repository") for r in rows)
    assert pc.unread_lines(rows) == [f"open pull request #12 (Keep open questions) could not be read: {rows[0]['unread']}",
                                     f"open pull request #13 (The board renders) could not be read: {rows[1]['unread']}"]
    # more than three unread: one line naming the first few and the first reason
    many = pc.changes(None, str(nowhere), prs=[{"number": n, "branch": f"b{n}", "base": "main", "title": ""} for n in range(1, 8)],
                      cache=None, ref_prefix="")
    assert pc.unread_lines(many) == [f"7 of 7 open pull requests could not be read (#1, #2, #3, #4, #5, ...): {many[0]['unread']}"]
    # the command says so and exits 2, in the listing and with --text
    prs = tmp_path / "prs.json"
    prs.write_text(json.dumps(PRS))
    rc = cli.main(["pr-changes", "--git-dir", str(nowhere), "--ref-prefix", "", "--prs-file", str(prs), "--text", "fix kept_by_owner"])
    out = capsys.readouterr().out
    assert rc == 2 and "already changes" not in out and "#12 (Keep open questions) could not be read: " in out


def test_the_cache_is_per_repository_folder_and_reads_an_unread_pull_request_again(repo, tmp_path):
    cache = tmp_path / "cache.json"
    listing = [{"number": 12, "headRefName": "fix/keep", "baseRefName": "main", "title": "Keep open questions"},
               {"number": 14, "headRefName": "feat/late", "baseRefName": "main", "title": "Late"}]
    calls = []

    def run(argv, **kw):
        calls.append(argv[:3])
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(listing), stderr="")
        return subprocess.run(argv, **kw)

    gh = lambda: len([c for c in calls if c[0] == "gh"])  # noqa: E731
    first = pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0, ref_prefix="")
    assert first[0]["files"]["src/dispatch.py"] == ["kept_by_owner"]
    assert first[1]["files"] == {} and first[1]["unread"] == f"feat/late is not in {repo}"
    assert list(json.loads(cache.read_text())["entries"]) == [f"o/r@{repo / '.git'}"]
    # the same repository name read from another clone is another cache entry
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(repo), str(other))
    n = gh()
    pc.changes("o/r", str(other), run=run, cache=cache, now=lambda: 1001.0, ref_prefix="")
    assert gh() == n + 1
    # a folder that is no working tree never writes the cache, so it cannot poison the next reader
    before = cache.read_text()
    bad = pc.changes("o/r", str(tmp_path / "nowhere-yet"), run=run, cache=cache, now=lambda: 1002.0, ref_prefix="")
    assert bad and all("unread" in r for r in bad) and cache.read_text() == before
    # from a subfolder of the first repository the cache answers: same common .git
    n = gh()
    again = pc.changes("o/r", str(repo / "src"), run=run, cache=cache, now=lambda: 1003.0, ref_prefix="")
    assert gh() == n and again[1]["unread"], "the listing is from the cache, and the unread pull request is read again"
    # once the branch exists, the next call within the cache's age reads it, without gh
    git(repo, "checkout", "-q", "-b", "feat/late")
    (repo / "chain.sh").write_text(SH.replace('echo "$1"', 'echo "$2"'))
    git(repo, "commit", "-q", "-am", "late")
    git(repo, "checkout", "-q", "main")
    healed = pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1004.0, ref_prefix="")
    assert gh() == n and healed[1]["files"] == {"chain.sh": ["tell"]} and "unread" not in healed[1]
    entries = json.loads(cache.read_text())["entries"]
    assert "unread" not in entries[f"o/r@{repo / '.git'}"]["changes"][1]
    assert f"o/r@{other / '.git'}" in entries, "the other clone's entry stays beside it"
    # an older cache file that held one listing is read as empty, never as an answer
    cache.write_text(json.dumps({"repo": "o/r", "at": 1004.0, "changes": [{"number": 1, "branch": "x", "base": "main", "title": "", "files": {}}]}))
    n = gh()
    assert [r["number"] for r in pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1005.0, ref_prefix="")] == [12, 14]
    assert gh() == n + 1


def test_gh_failing_is_said_and_not_cached(repo, tmp_path):
    cache = tmp_path / "cache.json"

    def failing(argv, **kw):
        if argv[:1] == ["gh"]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="gh: To get started with GitHub CLI, please run: gh auth login")
        return subprocess.run(argv, **kw)

    problems = []
    assert pc.changes("o/r", str(repo), run=failing, cache=cache, unread=problems) == []
    assert problems == ["the open pull requests could not be read: gh exited 1: gh: To get started with GitHub CLI, please run: gh auth login"]
    assert not cache.exists()
    assert pc.warnings("fix kept_by_owner", repo="o/r", git_dir=str(repo), run=failing, cache=cache) == problems
    assert pc.list_prs("o/r", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="{}", stderr=""))[1] \
        == "gh answered something that is not a listing"


def test_fetch_brings_a_branch_the_checkout_lacks(repo, tmp_path):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    git(repo, "checkout", "-q", "-b", "feat/late")
    (repo / "chain.sh").write_text(SH.replace('echo "$1"', 'echo "$2"'))
    git(repo, "commit", "-q", "-am", "late")
    git(repo, "checkout", "-q", "main")
    late = [{"number": 14, "branch": "feat/late", "base": "main", "title": "Late"}]
    rows = pc.changes(None, str(clone), prs=late, cache=None)
    assert rows[0]["unread"] == f"origin/feat/late is not in {clone} (git fetch origin feat/late)"
    rows = pc.changes(None, str(clone), prs=late, cache=None, fetch=True)
    assert rows[0]["files"] == {"chain.sh": ["tell"]} and "unread" not in rows[0]
    assert "origin/feat/late" in pc.refs_in(str(clone))


def test_the_cache_answers_while_young_and_for_the_same_repository(repo, tmp_path):
    cache = tmp_path / "cache.json"
    calls = []

    def run(argv, **kw):
        calls.append(argv[:3])
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
                [{"number": 12, "headRefName": "fix/keep", "baseRefName": "main", "title": "Keep open questions"}]), stderr="")
        return subprocess.run(argv, **kw)

    first = pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0, ref_prefix="")
    assert [r["number"] for r in first] == [12] and first[0]["files"]["src/dispatch.py"] == ["kept_by_owner"]
    gh_calls = len([c for c in calls if c[0] == "gh"])
    second = pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1100.0, ref_prefix="")
    assert second == first and len([c for c in calls if c[0] == "gh"]) == gh_calls
    pc.changes("o/other", str(repo), run=run, cache=cache, now=lambda: 1100.0, ref_prefix="")
    assert len([c for c in calls if c[0] == "gh"]) == gh_calls + 1
    pc.changes("o/other", str(repo), run=run, cache=cache, now=lambda: 1100.0 + pc.CACHE_S + 1, ref_prefix="")
    assert len([c for c in calls if c[0] == "gh"]) == gh_calls + 2


# three open pull requests (the third reads the same branch as the second) for the deadline tests
LISTING = [{"number": 12, "headRefName": "fix/keep", "baseRefName": "main", "title": "Keep open questions"},
           {"number": 13, "headRefName": "feat/board", "baseRefName": "main", "title": "The board renders"},
           {"number": 15, "headRefName": "feat/board", "baseRefName": "main", "title": "The board again"}]


class Timed:
    """A `run` whose every call costs `cost` seconds of a fake clock. It records the clock at the
    start of each call and the timeout the call was given, answers gh from LISTING and runs git for real."""

    def __init__(self, cost=1.0):
        self.t, self.cost, self.calls = 0.0, cost, []

    def clock(self):
        return self.t

    def run(self, argv, **kw):
        self.calls.append((argv[0], self.t, kw.get("timeout")))
        self.t += self.cost
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(LISTING), stderr="")
        return subprocess.run(argv, **{k: v for k, v in kw.items() if k != "timeout"})


def test_within_limits_each_call_to_what_is_left_and_starts_none_after_the_deadline():
    t = Timed(cost=2.0)
    run, left = pc.within(t.run, 5.0, clock=t.clock)
    run(["git", "--version"], capture_output=True)
    assert [c[2] for c in t.calls] == [5.0] and left() == 3.0, "a call with no limit of its own gets what is left"
    run(["git", "--version"], capture_output=True, timeout=pc.TIMEOUT_S)
    assert t.calls[-1][2] == 3.0 and left() == 1.0, "the limit of one call never passes what is left of the whole"
    run(["git", "--version"], capture_output=True, timeout=0.5)
    assert t.calls[-1][2] == 0.5, "a call's own shorter limit stays"
    with pytest.raises(pc.OutOfTime, match="the 5 s allowed for the whole read ran out"):
        run(["git", "--version"], capture_output=True)
    assert len(t.calls) == 3, "no call is started after the deadline"
    assert issubclass(pc.OutOfTime, subprocess.SubprocessError), "so every caller that treats a failed call as unread does"


def test_a_deadline_ends_the_read_says_what_it_did_not_reach_and_the_next_call_reads_only_those(repo, tmp_path, monkeypatch):
    # one pull request a batch, so each costs its calls (rev-list, diff-tree, and cat-file for the files' ids and for
    # the texts not read before) and the deadline lands between them
    monkeypatch.setattr(pc, "BATCH", 1)
    cache, t = tmp_path / "cache.json", Timed()
    # four calls before the first pull request (folder, listing, refs ...), then four for #12, and #13 is stopped inside its own
    first = pc.changes("o/r", str(repo), run=t.run, cache=cache, now=lambda: 1000.0, ref_prefix="", deadline_s=8.5, clock=t.clock)
    by = {r["number"]: r for r in first}
    assert by[12]["files"]["src/dispatch.py"] == ["kept_by_owner"] and "unread" not in by[12], "read in time"
    assert by[13]["unread"] == "not finished, the 8.5 s allowed for the whole read ran out" and by[13]["files"] == {}, \
        "the time ran out inside it, so what git answered is not kept as if it were all of it"
    assert by[15]["unread"] == "not reached, the 8.5 s allowed for the whole read ran out" and by[15]["files"] == {}
    assert all(timeout <= 8.5 - start + 1e-9 for _, start, timeout in t.calls), "no call was allowed past the deadline"
    assert all(start < 8.5 for _, start, _ in t.calls), "none started after it"
    # the answer stays in the cache with its marks, so the next call reads only the two it lacks
    n = len(t.calls)
    second = pc.changes("o/r", str(repo), run=t.run, cache=cache, now=lambda: 1001.0, ref_prefix="", deadline_s=100.0, clock=t.clock)
    ran = t.calls[n:]
    assert not [c for c in ran if c[0] == "gh"], "the listing is from the cache"
    assert len(ran) == 2 + 1 + 4 + 3, ("folder (2), refs (1), then the two pull requests that were not read (4 calls, and 3 "
                                       "for the second, whose files the first already read)")
    assert all("unread" not in r for r in second)
    assert {r["number"]: r["files"] for r in second}[13] == {"src/dispatch.py": ["Dispatcher", "move"], "app.ts": ["Board"]}
    assert {r["number"]: r["files"] for r in second}[12] == by[12]["files"], "the one read in time is not read again"


def test_warnings_with_a_deadline_carry_the_unread_lines_so_a_stopped_read_is_never_an_empty_answer(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "BATCH", 1)
    t = Timed()
    lines = pc.warnings("fix kept_by_owner", repo="o/r", git_dir=str(repo), run=t.run, cache=tmp_path / "c.json",
                        now=lambda: 1000.0, ref_prefix="", deadline_s=8.5, clock=t.clock)
    assert lines == ["open pull request #12 (Keep open questions) already changes kept_by_owner in src/dispatch.py",
                     "open pull request #13 (The board renders) could not be read: not finished, the 8.5 s allowed for the whole read ran out",
                     "open pull request #15 (The board again) could not be read: not reached, the 8.5 s allowed for the whole read ran out"]


def test_a_text_that_names_no_file_and_no_function_reads_no_pull_request(monkeypatch):
    calls = []

    def counted(*a, **k):
        calls.append(k.get("deadline_s"))
        return [{"number": 14, "title": "Unreadable", "files": {}, "unread": "its branch is not in the folder"}]

    monkeypatch.setattr(pc, "changes", counted)
    assert pc.names_in("busy job 0") == {"files": set(), "functions": set()}
    assert pc.warnings("busy job 0", repo="o/r", git_dir=".", deadline_s=20) == []
    assert calls == [], "a text that names nothing starts no read, since no reading could name an overlap"
    lines = pc.warnings("fix kept_by_owner", repo="o/r", git_dir=".", deadline_s=20)
    assert calls == [20] and lines == ["open pull request #14 (Unreadable) could not be read: its branch is not in the folder"], \
        "and a text that names a function still reads, and still says what it could not read"
    assert pc.warnings("busy job 0", listing=counted()) == \
        ["open pull request #14 (Unreadable) could not be read: its branch is not in the folder"], \
        "a listing already in hand still gives its unread lines"


def test_without_a_deadline_each_call_keeps_the_limit_it_always_had(repo, tmp_path):
    t = Timed()
    rows = pc.changes("o/r", str(repo), run=t.run, cache=tmp_path / "c.json", now=lambda: 1000.0, ref_prefix="")
    assert all("unread" not in r for r in rows)
    assert {c[2] for c in t.calls} == {pc.TIMEOUT_S}, "git and gh are each limited by TIMEOUT_S and nothing else"


def test_the_command_takes_a_deadline(repo, tmp_path, capsys):
    prs = tmp_path / "prs.json"
    prs.write_text(json.dumps(PRS))
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--deadline", "100", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert rc == 0 and [r["number"] for r in rows] == [12, 13] and all("unread" not in r for r in rows)


def test_open_prs_is_empty_when_gh_fails_or_answers_nonsense():
    def failing(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no auth")
    assert pc.open_prs("o/r", run=failing) == []

    def nonsense(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout="not json", stderr="")
    assert pc.open_prs("o/r", run=nonsense) == []

    def raising(argv, **kw):
        raise OSError("no gh")
    assert pc.open_prs("o/r", run=raising) == []


def test_names_in_finds_paths_and_function_names_and_leaves_everyday_words():
    named = pc.names_in("Fix kept_by_owner() in src/dispatch.py and `settle_taken`; dispatch.spawn_helpers "
                        "reads it. Run the tests, check the main page, and open docs/notes.md.")
    assert named["files"] == {"src/dispatch.py"}
    assert pc.names_in("touch chain.sh and Dispatcher.move")["files"] == {"chain.sh"}
    assert pc.names_in("touch chain.sh and Dispatcher.move")["functions"] == {"Dispatcher", "move"}
    assert named["functions"] == {"kept_by_owner", "settle_taken", "spawn_helpers"}
    assert pc.names_in("")["functions"] == set()
    assert pc.names_in("chain.sh _settle_taken, _settle and __init__ or _word_")["functions"] == {"_settle_taken", "_settle"}, \
        "a private function is a name too, and an emphasised word is not"


def test_overlaps_and_warnings_name_the_pull_request_function_and_file(repo):
    rows = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")
    found = pc.overlaps(rows, "Move the critical items first in spawn_helpers and kept_by_owner.")
    assert found == [{"number": 12, "title": "Keep open questions", "path": "src/dispatch.py", "function": "kept_by_owner"}]
    lines = pc.warnings("make Dispatcher.move return a list; touch chain.sh too", listing=rows)
    assert lines == ["open pull request #12 (Keep open questions) already changes chain.sh",
                     "open pull request #13 (The board renders) already changes Dispatcher in src/dispatch.py",
                     "open pull request #13 (The board renders) already changes move in src/dispatch.py"]
    assert pc.overlaps(rows, "a brief about the board", exclude=[13]) == []
    assert pc.overlaps(rows, "render the Board", exclude=["feat/board"]) == []
    assert pc.overlaps(rows, "the NOTES.md file") == [], "a file that is not code is not matched by path"
    assert pc.warnings("nothing named here", listing=rows) == []


def test_a_text_that_names_a_file_and_its_function_is_answered_for_the_function(repo, tmp_path, capsys):
    git(repo, "checkout", "-q", "-b", "fix/gone")                       # a branch that removes spawn_helpers
    (repo / "src" / "dispatch.py").write_text(PY.replace("def spawn_helpers(conn):\n    return 1\n\n\n", ""))
    git(repo, "commit", "-q", "-am", "gone")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "fix/broken")                     # and one whose file no parser reads
    (repo / "src" / "dispatch.py").write_text(PY + "def half(:\n")
    git(repo, "commit", "-q", "-am", "broken")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "feat/limit")                     # and one that changes no function
    (repo / "src" / "dispatch.py").write_text(PY + "LIMIT = 3\n")
    git(repo, "commit", "-q", "-am", "limit")
    git(repo, "checkout", "-q", "main")
    prs = PRS + [{"number": 14, "branch": "fix/gone", "base": "main", "title": "Gone"},
                 {"number": 15, "branch": "fix/broken", "base": "main", "title": "Broken"},
                 {"number": 16, "branch": "feat/limit", "base": "main", "title": "A limit"}]
    listing = tmp_path / "prs.json"
    listing.write_text(json.dumps(prs))

    def asked(text, *more):
        rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(listing), "--text", text, *more])
        return rc, capsys.readouterr().out

    rc, out = asked("src/dispatch.py kept_by_owner")
    assert (rc, out.splitlines()) == (1, [
        "open pull request #12 (Keep open questions) already changes kept_by_owner in src/dispatch.py",
        "open pull request #15 (Broken) already changes src/dispatch.py",
        "3 open pull requests change src/dispatch.py but not kept_by_owner: #13 (Dispatcher, move), #14 (no function), #16 (no function)",
    ]), "the function first, once, and a file nobody can parse is never said to leave the function alone"
    rc, out = asked("src/dispatch.py spawn_helpers", "--exclude", "15")
    assert rc == 1 and out.splitlines() == [
        "open pull request #14 (Gone) already changes src/dispatch.py, and its branch has no spawn_helpers there",
        "3 open pull requests change src/dispatch.py but not spawn_helpers: #12 (kept_by_owner), #13 (Dispatcher, move), #16 (no function)"]
    rc, out = asked("chain.sh tell()")
    assert (rc, out) == (0, "1 open pull request changes chain.sh but not tell: #12 (settle_taken)\n"), \
        "nobody changes the function, so the command exits 0, and the change of the same file is still named"
    rc, out = asked("chain.sh tell()", "--json")
    assert rc == 0 and json.loads(out) == [{"number": 12, "title": "Keep open questions", "path": "chain.sh", "function": "",
                                            "not": ["tell"], "changes": ["settle_taken"]}]


def test_a_name_that_is_no_function_of_the_file_is_answered_for_the_file_and_says_so(repo):
    rows = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")

    def asked(text):
        held = pc.functions_held(rows, text, git_dir=str(repo), ref_prefix="")
        return pc.overlap_lines(pc.overlaps(rows, text, held=held), text, held)

    by_file = "open pull request #12 (Keep open questions) already changes chain.sh"
    assert asked("chain.sh settle_takn") == [
        by_file, "this answers for the whole of chain.sh, because settle_takn could not be found among its functions"]
    assert asked("chain.sh tell() settle_takn") == [
        "1 open pull request changes chain.sh but not tell: #12 (settle_taken)",
        "nothing is said about settle_takn, which could not be found among the functions of chain.sh"]
    assert asked("chain.sh") == [by_file], "a text that names the file alone is answered as before"
    assert asked("chain.sh and views.sql, some_word") == [by_file, "open pull request #12 (Keep open questions) already changes views.sql"], \
        "with two files nobody can say whose function a word is"


def test_functions_held_reads_nothing_without_a_file_and_a_function_and_says_when_git_did_not_answer(repo):
    rows = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")
    calls = []

    def run(argv, **kw):
        calls.append(kw.get("timeout"))
        return subprocess.CompletedProcess(argv, 128, stdout="", stderr="gone")

    assert pc.functions_held(rows, "chain.sh", run=run) == {} == pc.functions_held(rows, "settle_taken", run=run)
    assert pc.functions_held(rows, "other.sh settle_taken", run=run) == {} and calls == [], "a file no pull request changes"
    text = "chain.sh tell()"
    held = pc.functions_held(rows, text, git_dir=str(repo), run=run, ref_prefix="")
    assert held is None and calls and all(0 < s <= pc.HELD_S for s in calls)
    assert pc.overlap_lines(pc.overlaps(rows, text, held=held), text, held) == [
        "open pull request #12 (Keep open questions) already changes chain.sh",
        "the functions of chain.sh could not be read, so for each pull request named by the file alone nothing is said about its functions"]
    both = "chain.sh tell() settle_taken()"                 # one pull request changes a named function, which hid the silence
    more = rows + [{**rows[0], "number": 21, "title": "Other", "files": {"chain.sh": []}}]
    assert pc.overlap_lines(pc.overlaps(more, both, held=None), both, None)[-1].startswith("the functions of chain.sh could not be read")
    assert pc.overlap_lines(pc.overlaps(rows, "chain.sh", held={}), "chain.sh", {}) == [
        "open pull request #12 (Keep open questions) already changes chain.sh"], "a text with no function misses nothing"


def test_a_branch_older_than_the_function_did_not_remove_it(repo):
    git(repo, "checkout", "-q", "-b", "feat/older")
    (repo / "src" / "dispatch.py").write_text(PY + "LIMIT = 3\n")
    git(repo, "commit", "-q", "-am", "older")
    git(repo, "checkout", "-q", "main")
    (repo / "src" / "dispatch.py").write_text(PY + "\n\ndef brand_new():\n    return 4\n")
    git(repo, "commit", "-q", "-am", "main goes on")
    git(repo, "checkout", "-q", "-b", "fix/removes")
    (repo / "src" / "dispatch.py").write_text(PY)
    git(repo, "commit", "-q", "-am", "removes it")
    git(repo, "checkout", "-q", "main")
    prs = [{"number": 31, "branch": "feat/older", "base": "main", "title": "Older"},
           {"number": 32, "branch": "fix/removes", "base": "main", "title": "Removes"}]
    rows = pc.changes(None, str(repo), prs=prs, cache=None, ref_prefix="")
    text = "src/dispatch.py brand_new"
    held = pc.functions_held(rows, text, git_dir=str(repo), ref_prefix="")
    assert pc.overlap_lines(pc.overlaps(rows, text, held=held), text, held) == [
        "open pull request #32 (Removes) already changes src/dispatch.py, and its branch has no brand_new there",
        "1 open pull request changes src/dispatch.py but not brand_new: #31 (no function)"]


def test_warnings_read_the_named_files_too_when_they_read_the_pull_requests(repo, monkeypatch):
    rows = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")
    monkeypatch.setattr(pc, "changes", lambda *a, **k: rows)
    said = ["1 open pull request changes chain.sh but not tell: #12 (settle_taken)"]
    assert pc.warnings("chain.sh tell()", git_dir=str(repo), ref_prefix="", env=dict(os.environ)) == said
    assert pc.warnings("chain.sh tell()", listing=rows) == ["open pull request #12 (Keep open questions) already changes chain.sh"], \
        "a listing in hand with no reading of the files is answered by the file, as before"
    held = pc.functions_held(rows, "chain.sh tell()", git_dir=str(repo), ref_prefix="")
    assert pc.warnings("chain.sh tell()", listing=rows, held=held) == said


def test_the_line_about_the_rest_of_a_file_is_short(repo):
    found = [{"number": n, "title": "", "path": "a.sh", "function": "", "not": ["tell"], "changes": ["one", "two", "three", "four"]}
             for n in range(1, 13)]
    line = pc.overlap_lines(found, "a.sh tell()", {("main", "a.sh"): frozenset({"tell"})})
    assert len(line) == 1 and line[0].startswith("12 open pull requests change a.sh but not tell: #1 (one, two, three and 1 more), ")
    assert line[0].endswith("#10 (one, two, three and 1 more) and 2 more")


def test_the_command_prints_overlaps_and_exits_1_when_there_are_any(repo, tmp_path, capsys):
    prs = tmp_path / "prs.json"
    prs.write_text(json.dumps(PRS))
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--text", "fix kept_by_owner"])
    out = capsys.readouterr().out
    assert rc == 1 and "open pull request #12 (Keep open questions) already changes kept_by_owner in src/dispatch.py" in out
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--text", "nothing"])
    assert rc == 0 and capsys.readouterr().out == ""
    rc = cli.main(["pr-changes", "--git-dir", str(repo), "--ref-prefix", "", "--prs-file", str(prs), "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert rc == 0 and [r["number"] for r in rows] == [12, 13]


def diffed(calls, heads):
    """The branches whose diff a run asked of git, from its (argv, input) calls: a `git diff` of one, or a line of a
    batched `git diff-tree --stdin`, named by `heads` ({branch: commit})."""
    by_sha = {sha: name for name, sha in heads.items()}
    out = []
    for argv, given in calls:
        if "diff-tree" in argv:
            out += [by_sha.get(line.split()[0], line.split()[0]) for line in (given or "").splitlines() if line.strip()]
        elif "diff" in argv:
            out.append(argv[-1].split("...")[-1])
    return sorted(out)


def test_an_old_reading_keeps_the_files_of_each_pull_request_whose_head_did_not_move(repo, tmp_path):
    """After the cache's age, the listing is asked again, and a pull request whose head commit and base are
    the ones the last reading saw keeps that reading's files without a git call. Only a moved head is
    read again, so a cold call costs the pull requests that changed, not all of them."""
    cache = tmp_path / "cache.json"
    calls = []
    heads = {"fix/keep": git(repo, "rev-parse", "fix/keep").stdout.strip(),
             "feat/board": git(repo, "rev-parse", "feat/board").stdout.strip()}

    def run(argv, **kw):
        calls.append((list(argv), kw.get("input")))
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
                [{"number": 12, "headRefName": "fix/keep", "baseRefName": "main", "title": "Keep open questions",
                  "headRefOid": heads["fix/keep"]},
                 {"number": 13, "headRefName": "feat/board", "baseRefName": "main", "title": "The board renders",
                  "headRefOid": heads["feat/board"]}]), stderr="")
        return subprocess.run(argv, **kw)

    def diffs():
        return diffed(calls, heads)

    first = {r["number"]: r["files"] for r in pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0,
                                                          ref_prefix="")}
    assert diffs() == ["feat/board", "fix/keep"]
    git(repo, "checkout", "-q", "feat/board")
    (repo / "chain.sh").write_text(SH.replace("echo taken", "echo taken again"))
    git(repo, "commit", "-q", "-am", "board moves")
    git(repo, "checkout", "-q", "main")
    heads["feat/board"] = git(repo, "rev-parse", "feat/board").stdout.strip()
    calls.clear()
    later = pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0 + pc.CACHE_S + 1, ref_prefix="")
    by = {r["number"]: r["files"] for r in later}
    assert diffs() == ["feat/board"], "only the pull request whose head moved is read again"
    assert by[12] == first[12], "the unmoved one keeps the files it had"
    assert by[13]["chain.sh"] == ["settle_taken"] and by[13]["app.ts"] == ["Board"], "the moved one is read as it is now"
    assert [r.get("head") for r in later] == [heads["fix/keep"], heads["feat/board"]]


def test_a_pull_request_listed_without_its_head_is_always_read_again(repo, tmp_path):
    """A listing that carries no head commit (a caller's own `prs`, or an older gh) can never prove a head
    did not move, so its pull requests are read on every fresh reading, as before."""
    cache = tmp_path / "cache.json"
    calls = []
    heads = {"fix/keep": git(repo, "rev-parse", "fix/keep").stdout.strip()}

    def run(argv, **kw):
        calls.append((list(argv), kw.get("input")))
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
                [{"number": 12, "headRefName": "fix/keep", "baseRefName": "main", "title": "Keep open questions"}]),
                stderr="")
        return subprocess.run(argv, **kw)

    pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0, ref_prefix="")
    calls.clear()
    pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0 + pc.CACHE_S + 1, ref_prefix="")
    assert diffed(calls, heads) == ["fix/keep"]


def test_list_prs_lists_the_repository_of_the_folder_it_is_given(tmp_path):
    """With no repo, the listing is of git_dir's origin, never of the process's working folder."""
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "-C", str(other), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin", "git@github.com:example-owner/other.git"],
                   check=True)
    asked = []

    def run(argv, **kw):
        if argv[0] == "git":
            return subprocess.run(argv, **kw)
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    assert pc.list_prs(None, git_dir=str(other), run=run) == ([], None)
    assert asked and asked[0][asked[0].index("--repo") + 1] == "example-owner/other"
    assert pc.open_prs(None, git_dir=str(other), run=run) == []
    # a repository named outright is listed as named, and git is not asked
    asked.clear()
    pc.list_prs("example-owner/named", git_dir=str(other), run=run)
    assert asked[0][asked[0].index("--repo") + 1] == "example-owner/named"


def test_list_prs_says_why_when_the_folder_names_no_repository(tmp_path):
    loose = tmp_path / "loose"
    loose.mkdir()
    subprocess.run(["git", "-C", str(loose), "init", "-q"], check=True)
    asked = []

    def run(argv, **kw):
        if argv[0] == "git":
            return subprocess.run(argv, **kw)
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    rows, why = pc.list_prs(None, git_dir=str(loose), run=run)
    assert rows == [] and "remote origin" in why and not asked
    problems = []
    assert pc.changes(None, str(loose), run=run, cache=None, unread=problems) == []
    assert not asked and problems and "remote origin" in problems[0]


def test_the_batched_read_answers_what_the_read_of_each_pull_request_answers(repo):
    """read_batch reads every pull request with one rev-list for each base, one diff-tree and one cat-file, and must
    give each the files and functions read_files gives it alone, on the branches where a merge base is not the base's
    tip: a base that moved on, a branch stacked on another, a branch that merged its base back in (two boundary
    commits, so git merge-base decides), a branch the base already holds, a renamed file, and one head listed
    against two bases."""
    def branch(name, start, edit, msg):
        git(repo, "checkout", "-q", "-b", name, start)
        edit()
        git(repo, "commit", "-q", "-am", msg)
        git(repo, "checkout", "-q", "main")

    def write(path, text):
        return lambda: (repo / path).write_text(text)

    # main moves on after fix/keep and feat/board started, so their merge base is no longer main's tip
    (repo / "NOTES.md").write_text("notes\nmain moved\n")
    git(repo, "commit", "-q", "-am", "main moves")
    branch("stacked", "fix/keep", write("chain.sh", SH.replace('echo "$1"', 'echo "$1$1"')), "stacked on fix/keep")
    git(repo, "checkout", "-q", "-b", "merged-back", "feat/board")
    (repo / "chain.sh").write_text(SH.replace("echo done", "echo finished"))
    git(repo, "commit", "-q", "-am", "before merging main")
    git(repo, "merge", "-q", "--no-edit", "main")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "held", "HEAD~1")
    git(repo, "checkout", "-q", "-b", "renamed")
    git(repo, "mv", "src/dispatch.py", "src/routing.py")
    (repo / "src" / "routing.py").write_text(PY.replace("    return None\n\n\nclass", "    return 0\n\n\nclass"))
    git(repo, "commit", "-q", "-am", "rename")
    git(repo, "checkout", "-q", "main")
    rows = [{"number": n, "branch": b, "base": base} for n, b, base in (
        (12, "fix/keep", "main"), (13, "feat/board", "main"), (14, "stacked", "fix/keep"), (15, "merged-back", "main"),
        (16, "held", "main"), (17, "renamed", "main"), (18, "stacked", "main"))]
    calls = []

    def run(argv, **kw):
        calls.append(argv[3] if argv[0] == "git" else argv[0])
        return subprocess.run(argv, check=False, **kw)

    got = pc.read_batch(str(repo), rows, run=run, ref_prefix="")
    alone = {i: pc.read_files(str(repo), r["base"], r["branch"], ref_prefix="") for i, r in enumerate(rows)}
    assert all(why is None for _, why in alone.values())
    assert sorted(got) == [0, 1, 3, 4, 5, 6], "only the head listed against a second base is left to read alone"
    assert all(got[i] == alone[i][0] for i in got), "every other pull request reads as it reads alone"
    assert "NOTES.md" not in got[3] and got[3]["src/dispatch.py"] == ["Dispatcher", "move"], \
        "the branch that merged main back in shows its own changes, not main's"
    assert got[4] == {} and got[5] == {"src/routing.py": ["kept_by_owner"]}, \
        "a branch main already holds changes nothing, and a renamed file is read under its new name"
    assert got[6]["chain.sh"] == ["tell"] and alone[2][0] == {"chain.sh": ["tell", "settle_taken"]}, \
        "one head reads differently over its two bases, which is why the second is read alone"
    assert sorted(calls) == ["cat-file", "cat-file", "diff-tree", "for-each-ref", "merge-base", "rev-list", "rev-list"], \
        "one rev-list for each of the two bases, one merge-base for the branch that merged main back in, and cat-file for ids then texts"


def test_same_work_puts_the_rarest_shared_file_first_and_leaves_out_a_file_most_of_them_change():
    """A pull request that shares a file few others change, or a function, is more alike than one that shares only the
    changelog every pull request changes, and one that changes everything matches only a little."""
    mine = {"src/pkg/dispatch.py": ["spawn_helpers"], "CHANGELOG.md": []}
    listing = [{"number": 1, "title": "Mine", "branch": "mine", "files": mine}]
    listing += [{"number": n, "title": f"Other {n}", "branch": f"b{n}", "files": {"CHANGELOG.md": [], f"src/x{n}.py": []}}
                for n in range(10, 20)]
    listing += [{"number": 30, "title": "Same file", "branch": "s", "files": {"src/pkg/dispatch.py": ["other"], "CHANGELOG.md": []}},
                {"number": 31, "title": "Same function", "branch": "f", "files": {"src/pkg/dispatch.py": ["spawn_helpers"]}},
                {"number": 32, "title": "Everything", "branch": "e",
                 "files": {"src/pkg/dispatch.py": [], **{f"src/y{i}.py": [] for i in range(40)}}},
                {"number": 33, "title": "Nothing alike", "branch": "n", "files": {"src/z.py": ["spawn_helpers"]}}]
    found = pc.same_work(listing, mine, exclude=[1])
    nums = [r["number"] for r in found["prs"]]
    assert nums[:3] == [31, 30, 32], f"the shared function first, then the rare file, then the one that changes everything: {nums}"
    assert nums == [31, 30, 32], "a pull request that shares only the changelog most of them change is no match"
    assert found["prs"][0]["functions"] == ["spawn_helpers in src/pkg/dispatch.py"] and found["prs"][1]["functions"] == []
    assert 33 not in [r["number"] for r in pc.same_work(listing, mine, exclude=[1], limit=50)["prs"]], \
        "a function of the same name in another file is not the same function"
    assert found["sharing"] == 3 and found["open"] == 14 and found["complete"] and found["unread"] == []
    assert pc.same_work_lines(found)[0] == "open pull request #31 (Same function) also changes src/pkg/dispatch.py (spawn_helpers in src/pkg/dispatch.py)"


def test_same_work_leaves_a_file_out_only_when_more_than_half_of_the_others_change_it():
    def listing(sharing, others, fns=()):
        return ([{"number": n, "files": {"NOTES.md": list(fns)}} for n in range(sharing)]
                + [{"number": 100 + n, "files": {f"x{n}.py": []}} for n in range(others)])

    mine = {"NOTES.md": ["heading"]}
    assert pc.same_work(listing(3, 2), mine)["prs"] == [], "3 of 5 change it"
    assert [r["number"] for r in pc.same_work(listing(2, 2), mine)["prs"]] == [0, 1], "exactly half is not most"
    assert pc.same_work(listing(3, 2, ["heading"]), mine)["sharing"] == 3, "the same function in it is still the same work"
    assert pc.same_work(listing(1, 0), mine)["sharing"] == 1, "with one other pull request nothing says the file is common"
    both = listing(3, 3) + [{"number": 7, "files": {"NOTES.md": [], "src/a.py": []}}]
    assert [r["number"] for r in pc.same_work(both, {**mine, "src/a.py": []})["prs"]] == [7], "one rare file beside it is a match"


def test_same_work_says_its_list_is_incomplete_when_a_pull_request_could_not_be_read():
    mine = {"src/a.py": ["f"]}
    listing = [{"number": 2, "title": "Alike", "files": {"src/a.py": ["f"]}},
               {"number": 3, "title": "Unknown", "files": {}, "unread": "origin/x is not in /repo"}]
    found = pc.same_work(listing, mine)
    assert [r["number"] for r in found["prs"]] == [2] and not found["complete"] and found["unread"] == [3]
    assert pc.same_work_lines(found)[-1] == "this list is incomplete: 1 of 2 open pull requests could not be read (#3)"
    whole = pc.same_work(listing[:1], mine)
    assert whole["complete"] and not any("incomplete" in line for line in pc.same_work_lines(whole)), \
        "a list with nothing unread says nothing of the kind"


def test_another_repositorys_reading_is_kept_past_the_listings_age_for_its_unmoved_pull_requests(repo, tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"entries": {"x/old@/elsewhere/.git": {"at": 1000.0, "changes": []}}}))
    pc.changes("o/r", str(repo), prs=PRS, cache=None, now=lambda: 1000.0, ref_prefix="")
    def run(argv, **kw):
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(LISTING), stderr="")
        return subprocess.run(argv, check=False, **kw)
    pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0 + pc.CACHE_S + 1, ref_prefix="")
    assert "x/old@/elsewhere/.git" in json.loads(cache.read_text())["entries"], "older than the listing's age, still kept"
    pc.changes("o/r", str(repo), run=run, cache=cache, now=lambda: 1000.0 + pc.KEEP_S + 1, ref_prefix="")
    assert "x/old@/elsewhere/.git" not in json.loads(cache.read_text())["entries"], "past KEEP_S it goes"


def test_the_listing_carries_when_each_pull_request_was_opened():
    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stderr="", stdout=json.dumps(
            [{"number": 5, "headRefName": "b", "baseRefName": "main", "title": "T", "createdAt": "2026-01-02T03:04:05Z"}]))
    assert pc.list_prs("o/r", run=run)[0] == [{"number": 5, "branch": "b", "base": "main", "title": "T",
                                               "created": "2026-01-02T03:04:05Z"}]


def test_the_command_lists_the_pull_requests_alike_to_one(repo, tmp_path, capsys):
    prs = tmp_path / "prs.json"
    prs.write_text(json.dumps([*PRS, {"number": 15, "branch": "feat/board", "base": "main", "title": "The board again"}]))
    code = pc.main(["--repo", "o/r", "--git-dir", str(repo), "--prs-file", str(prs), "--ref-prefix", "", "--same-as", "13"])
    out = capsys.readouterr().out.splitlines()
    assert code == 1 and out[0].startswith("open pull request #15 (The board again) also changes "), out
    assert pc.main(["--repo", "o/r", "--git-dir", str(repo), "--prs-file", str(prs), "--ref-prefix", "", "--same-as", "99"]) == 2


class Envs(Timed):
    """A `run` that records the environment each call was given (None when it named none)."""

    def __init__(self):
        super().__init__(cost=0.0)
        self.envs = []

    def run(self, argv, **kw):
        self.envs.append((argv[0], kw.get("env")))
        return super().run(argv, **kw)


def test_env_reaches_every_git_and_gh_process_the_read_starts(repo, tmp_path):
    e = Envs()
    env = {**os.environ, "CLAUDE_OPS_TEST_ENV": "1"}
    rows = pc.changes("o/r", str(repo), run=e.run, cache=None, ref_prefix="", env=env)
    assert rows and all("unread" not in r for r in rows), rows
    assert {name for name, _ in e.envs} == {"git", "gh"}, "the listing and the reads are both counted"
    assert all(got is env for _, got in e.envs), [n for n, got in e.envs if got is not env]


def test_without_env_no_call_is_given_one(repo, tmp_path):
    e = Envs()
    pc.changes("o/r", str(repo), run=e.run, cache=None, ref_prefix="")
    assert e.envs and all(got is None for _, got in e.envs), "None inherits, as it always did"


def test_env_reaches_the_reads_under_a_deadline_and_through_warnings(repo, tmp_path):
    e = Envs()
    env = {**os.environ, "CLAUDE_OPS_TEST_ENV": "2"}
    lines = pc.warnings("fix kept_by_owner in src/dispatch.py", repo="o/r", git_dir=str(repo), run=e.run,
                        cache=None, ref_prefix="", deadline_s=60.0, clock=e.clock, env=env)
    assert any("#12" in line for line in lines), lines
    assert e.envs and all(got is env for _, got in e.envs)


def test_a_call_that_names_its_own_env_keeps_it():
    seen = []
    run = pc.with_env(lambda argv, **kw: seen.append(kw.get("env")), {"A": "1"})
    run(["git"], env={"B": "2"})
    run(["git"])
    run(["git"], env=None)
    assert seen == [{"B": "2"}, {"A": "1"}, {"A": "1"}]
    assert pc.with_env(print, None) is print


def _land(repo, branch, subject):
    """Bring `branch` to main the way the forge does, as a merge with `subject`, and answer the commit."""
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", subject, branch)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def test_landed_names_the_merges_after_a_commit_that_changed_one_of_the_files(repo):
    start = git(repo, "rev-parse", "main").stdout.strip()
    merge = _land(repo, "fix/keep", "Merge pull request #12 from x/fix/keep")
    (repo / "NOTES.md").write_text("notes\nmore\nand more\n")
    git(repo, "commit", "-q", "-am", "Write more notes (#14)")
    squash = git(repo, "rev-parse", "HEAD").stdout.strip()
    rows, why = pc.landed(str(repo), ["NOTES.md", "chain.sh", "app.ts"], start, main="main")
    assert why == "" and [(r["number"], r["commit"], r["files"]) for r in rows] == [
        (14, squash, ["NOTES.md"]), (12, merge, ["NOTES.md", "chain.sh"])]
    # the merge itself is not after itself, and a file nobody changed since is no match
    assert [r["number"] for r in pc.landed(str(repo), ["NOTES.md"], merge, main="main")[0]] == [14]
    assert pc.landed(str(repo), ["app.ts"], start, main="main") == ([], "")
    # a name with a pattern sign is that one file and never a pattern
    assert pc.landed(str(repo), ["*.md"], start, main="main") == ([], "")


def test_landed_says_why_when_git_cannot_answer(repo):
    rows, why = pc.landed(str(repo), ["NOTES.md"], "0" * 40, main="main")
    assert rows == [] and why


def test_touching_lists_the_open_ones_and_what_landed_and_leaves_out_the_callers_own(repo):
    start = git(repo, "rev-parse", "main").stdout.strip()
    listing = pc.changes(None, str(repo), prs=PRS, cache=None, ref_prefix="")
    _land(repo, "fix/keep", "Merge pull request #12 from x/fix/keep")
    got = pc.touching(None, ["src/dispatch.py", "views.sql"], str(repo), since=start, main="main", exclude=[12],
                      listing=listing)
    assert [(r["number"], r["files"]) for r in got["open"]] == [(13, ["src/dispatch.py"])]
    assert got["live"] == [] and got["unread"] == []
    other = pc.touching(None, ["src/dispatch.py", "views.sql"], str(repo), since=start, main="main", exclude=[13],
                        listing=listing)
    assert [(r["number"], r["files"]) for r in other["live"]] == [(12, ["src/dispatch.py", "views.sql"])]
    # near miss: a file of the same name in another folder is another file
    assert pc.touching(None, ["dispatch.py"], str(repo), listing=listing) == {"open": [], "live": [], "unread": []}


def test_touching_never_answers_nobody_for_what_it_could_not_read(repo):
    listing = [{"number": 15, "branch": "gone", "base": "main", "title": "Gone", "files": {}, "unread": "it is not here"}]
    got = pc.touching(None, ["NOTES.md"], str(repo), since="0" * 40, main="main", listing=listing)
    assert got["open"] == [] and got["live"] == [] and len(got["unread"]) == 2
    assert all(pc.UNREAD in line for line in got["unread"]) and "#15" in got["unread"][1]

    def no_gh(argv, *a, **kw):
        if argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
        return subprocess.run(argv, *a, **kw)
    failed = pc.touching("owner/name", ["NOTES.md"], str(repo), run=no_gh, cache=None)
    assert failed["open"] == [] and len(failed["unread"]) == 1 and pc.UNREAD in failed["unread"][0]


def test_touching_spends_one_clock_on_both_reads_and_the_clone_goes_first(repo):
    start = git(repo, "rev-parse", "main").stdout.strip()
    _land(repo, "fix/keep", "Merge pull request #12 from x/fix/keep")
    now = [0.0]

    def slow(argv, *a, **kw):
        now[0] += 6
        return subprocess.run(argv, *a, **kw)
    got = pc.touching("owner/name", ["NOTES.md"], str(repo), since=start, main="main", run=slow, clock=lambda: now[0],
                      deadline_s=5, cache=None)
    assert [r["number"] for r in got["live"]] == [12]
    assert got["open"] == [] and got["unread"] and all(pc.UNREAD in line for line in got["unread"])


def fork_head(repo, number, path, text):
    """A commit on top of main that no branch of `repo` holds, offered as refs/pull/<number>/head; its id."""
    git(repo, "checkout", "-q", "--detach", "main")
    (repo / path).write_text(text)
    git(repo, "commit", "-q", "-am", f"fork {number}")
    git(repo, "update-ref", f"refs/pull/{number}/head", "HEAD")
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    return sha


def cloned(repo, tmp_path):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    return clone


def listed(number, branch, head, fork):
    return {"number": number, "headRefName": branch, "baseRefName": "main", "title": f"Number {number}",
            "headRefOid": head, "isCrossRepository": fork}


def answering(listing):
    def run(argv, **kw):
        if argv[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(listing), stderr="")
        return subprocess.run(argv, **kw)
    return run


def test_a_pull_request_from_a_fork_is_read_by_its_own_commit(repo, tmp_path):
    clone = cloned(repo, tmp_path)
    own = git(repo, "rev-parse", "fix/keep").stdout.strip()
    sha = fork_head(repo, 30, "chain.sh", SH.replace('echo "$1"', 'echo "$2"'))
    board = fork_head(repo, 31, "app.ts", TS.replace("  render() {}", "  render() { return 2; }"))
    notes = fork_head(repo, 32, "NOTES.md", "notes\nfrom a fork\n")
    listing = [listed(12, "fix/keep", own, False), listed(30, "main", sha, True),
               listed(31, "fix/keep", board, True), listed(32, "fix/keep", notes, True)]

    def read(**kw):
        rows = pc.changes("o/r", str(clone), run=answering(listing), cache=None, **kw)
        return {r["number"]: r for r in rows}

    refs = git(clone, "for-each-ref").stdout
    reason = read()[30].get("unread")
    assert reason == f"{sha} is not in {clone} (git fetch origin refs/pull/30/head)"
    git(clone, *reason[reason.index("(") + 1:-1].split()[1:])
    by = read()
    assert by[30]["files"] == {"chain.sh": ["tell"]} and by[30].get("unread") is None
    assert by[31].get("unread")
    by = read(fetch=True)
    assert [by[n].get("unread") for n in (12, 30, 31, 32)] == [None] * 4
    assert by[12]["files"]["chain.sh"] == ["settle_taken"]
    assert [by[n]["files"] for n in (30, 31, 32)] == [{"chain.sh": ["tell"]}, {"app.ts": ["Board"]}, {"NOTES.md": []}]
    assert git(clone, "for-each-ref").stdout == refs
    moved = fork_head(repo, 30, "chain.sh", SH.replace("echo taken", "echo moved"))
    listing[1] = listed(30, "main", moved, True)
    assert read()[30].get("unread") == f"{moved} is not in {clone} (git fetch origin refs/pull/30/head)"
    assert read(fetch=True)[30]["files"] == {"chain.sh": ["settle_taken"]}


def test_a_fork_origin_cannot_give_does_not_cost_the_other_branches(repo, tmp_path):
    clone = cloned(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "feat/late")
    (repo / "chain.sh").write_text(SH.replace('echo "$1"', 'echo "$2"'))
    git(repo, "commit", "-q", "-am", "late")
    late = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    listing = [listed(40, "fix/outside", "1" * 40, True), listed(14, "feat/late", late, False)]
    rows = pc.changes("o/r", str(clone), run=answering(listing), cache=None, fetch=True)
    assert [bool(r.get("unread")) for r in rows] == [True, False]
    assert rows[1]["files"] == {"chain.sh": ["tell"]}


def test_a_forks_functions_are_its_own(repo, tmp_path):
    clone = cloned(repo, tmp_path)
    own = git(repo, "rev-parse", "fix/keep").stdout.strip()
    gone = fork_head(repo, 31, "chain.sh", SH.replace('tell() {\n  echo "$1"\n}\n', ""))
    listing = [listed(12, "fix/keep", own, False), listed(31, "fix/keep", gone, True)]
    lines = pc.warnings("chain.sh tell()", repo="o/r", git_dir=str(clone), run=answering(listing), cache=None, fetch=True)
    assert "open pull request #31 (Number 31) already changes chain.sh, and its branch has no tell there" in lines
    assert [line for line in lines if "but not tell" in line and "#12" in line and "#31" not in line]
    absent = [{"number": 40, "branch": "main", "base": "main", "title": "", "head": "1" * 40, "fork": True,
               "files": {"chain.sh": ["settle_taken"]}}]
    held = pc.functions_held(absent, "chain.sh tell()", git_dir=str(clone))
    assert pc.overlaps(absent, "chain.sh tell()", held=held) == [{"number": 40, "title": "", "path": "chain.sh", "function": ""}]


def test_a_reading_kept_before_forks_were_told_apart_is_read_again(repo, tmp_path):
    clone = cloned(repo, tmp_path)
    cache = tmp_path / "cache.json"
    sha = fork_head(repo, 30, "chain.sh", SH.replace('echo "$1"', 'echo "$2"'))
    old = listed(30, "main", sha, True)
    del old["isCrossRepository"]
    first = pc.changes("o/r", str(clone), run=answering([old]), cache=cache, now=lambda: 1000.0)
    assert first[0]["files"] == {} and not first[0].get("unread"), "read as origin's main"
    later = pc.changes("o/r", str(clone), run=answering([listed(30, "main", sha, True)]), cache=cache,
                       now=lambda: 1000.0 + pc.CACHE_S + 1, fetch=True)
    assert later[0]["files"] == {"chain.sh": ["tell"]}


def test_only_a_commit_the_clone_holds_stands_for_a_forks_head(repo, tmp_path):
    """A head that is no commit here (absent, a file's id, a branch name, a shortened id) adds nothing, a row that is
    not from a fork adds nothing, and a fork listed without its head is unread rather than read as origin's branch."""
    clone = cloned(repo, tmp_path)
    own = git(repo, "rev-parse", "fix/keep").stdout.strip()
    blob = git(repo, "rev-parse", "main:NOTES.md").stdout.strip()
    rows = [{"number": n, "branch": "main", "head": head, "fork": True}
            for n, head in enumerate((own, "1" * 40, blob, "main", own[:12]), 1)]
    refs = pc.ref_oids(str(clone))
    assert pc._oids_for(str(clone), rows) == {**refs, own: own}
    asked = []

    def run(argv, **kw):
        asked.append(argv[3])
        return subprocess.run(argv, **kw)

    assert pc._oids_for(str(clone), [{"number": 9, "branch": "x", "head": own}], run=run) == refs
    assert asked == ["for-each-ref"]

    def broken(argv, **kw):
        if argv[3] == "cat-file":
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.run(argv, **kw)

    assert pc._oids_for(str(clone), rows, run=broken) == refs
    headless = {"number": 7, "branch": "main", "base": "main", "title": "", "fork": True}
    got = pc.changes(None, str(clone), prs=[headless], cache=None, fetch=True)
    assert got[0]["files"] == {} and got[0]["unread"].startswith("refs/pull/7/head is not in ")
