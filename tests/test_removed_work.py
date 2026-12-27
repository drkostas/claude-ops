"""removed-work names recent commits a change would mostly take away. Each rule has a case on each side of it."""
import json
import os
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from claude_ops import cli
from claude_ops import removed_work as rw

#: the day the base is committed. It is years in the past on purpose, so a reading that counted its days
#: back from the day the test runs would call every commit here old code
DAY0 = datetime(2020, 6, 1, 10, 0, tzinfo=timezone.utc)

OLD = "".join(f"def old_{i}():\n    return {i}\n\n" for i in range(10))
FIX = ("def read_with_limit(source, seconds):\n"
       + "".join(f"    part_{i} = source.read({i}, seconds)\n" for i in range(10))
       + "    return part_9\n")
TEST_OLD = "".join(f"def test_old_{i}():\n    assert old_{i}() == {i}\n\n" for i in range(5))
TEST_FIX = ("def test_the_read_stops_at_its_limit():\n"
            + "".join(f"    assert read_with_limit(slow, {i}) is None\n" for i in range(9)))
NEW = "def new_feature():\n    return 'new'\n"
SUBJECT = "give the read a time limit"


def git(repo, *a, day=None):
    env = dict(os.environ)
    if day is not None:
        env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = (DAY0 + timedelta(days=day)).isoformat()
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.org", "-c", "user.name=t", *a],
                          check=True, capture_output=True, text=True, env=env).stdout.strip()


def commit(repo, files, subject, day):
    """Write `files` ({name: text, or None to delete}) and commit them on that day."""
    gone = [name for name, text in files.items() if text is None]
    kept = [name for name in files if name not in gone]
    for name in kept:
        (repo / name).write_text(files[name])
    if gone:
        git(repo, "rm", "-q", "--", *gone)
    if kept:
        git(repo, "add", "--", *kept)
    git(repo, "commit", "-qm", subject, day=day)


def sha(repo, ref="HEAD"):
    return git(repo, "rev-parse", ref)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """main holds old code (60 days before the base), a fix with its test (6 days before) and the base."""
    r = tmp_path_factory.mktemp("removed-work") / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, {"work.py": OLD, "test_work.py": TEST_OLD}, "the first version", -60)
    commit(r, {"work.py": OLD + FIX, "test_work.py": TEST_OLD + TEST_FIX}, SUBJECT, -6)
    commit(r, {"notes.txt": "a note\n"}, "an unrelated change", 0)
    return r, sha(r, "HEAD~1")


@pytest.fixture
def repo(template, tmp_path):
    r = tmp_path / "repo"
    shutil.copytree(template[0], r)
    return r


@pytest.fixture
def fix(template):
    return template[1]


def topic(repo, files, day=1, name="topic"):
    """A branch from main with one commit, the change under review."""
    git(repo, "checkout", "-q", "-b", name, "main")
    commit(repo, files, "the change under review", day)


def found(r):
    return [(f.commit, [(x["file"], x["removed"], x["alive"]) for x in f.files]) for f in r.found]


# ---------------------------------------------------------------------------------------------------------
# the case it exists for, and the cases that must stay quiet


def test_an_old_copy_pasted_over_a_newer_fix_and_its_test_is_named(repo, fix):
    topic(repo, {"work.py": OLD + NEW, "test_work.py": TEST_OLD + "def test_new_feature():\n    assert new_feature()\n"})
    r = rw.removed_work("main", "topic", repo=repo)
    assert found(r) == [(fix, [("test_work.py", 10, 10), ("work.py", 12, 12)])]
    assert (r.unknown, r.files_changed, r.files_read, r.readable) == ([], 2, 2, True)
    one = r.found[0]
    assert (one.subject, one.age_days, one.removed, one.alive) == (SUBJECT, 6.0, 22, 22)
    assert rw.said(r) == (f"This change removes 10 of the 10 lines that {fix[:9]} ({SUBJECT}, committed 6 days before "
                          "the base) still had in test_work.py, and 12 of its 12 in work.py.")


def test_a_rewrite_of_old_code_is_not_named(repo):
    rewritten = "".join(f"def old_{i}():\n    return {i} * 1\n\n" for i in range(10))
    topic(repo, {"work.py": rewritten + FIX})
    r = rw.removed_work("main", "topic", repo=repo)
    assert (found(r), r.unknown, r.files_read) == ([], [], 1)     # the file was read, and ten old lines went
    assert rw.said(r) == ("No commit of the 14 days before the base loses most of its lines to this change "
                          "(1 file changed, 1 with 8 lines or more removed).")


def test_lines_that_are_moved_or_indented_again_are_not_named(repo):
    topic(repo, {"work.py": FIX + "\n" + OLD})
    r = rw.removed_work("main", "topic", repo=repo)
    assert (found(r), r.files_read) == ([], 1)
    inside = "class Reader:\n" + "".join("    " + line + "\n" for line in FIX.splitlines())
    topic(repo, {"work.py": OLD + inside}, name="indented")
    r = rw.removed_work("main", "indented", repo=repo)
    assert (found(r), r.files_read) == ([], 1)


def test_fewer_lines_than_the_least_are_not_named(repo, fix):
    # seven of the fix's twelve lines go, with nine old ones, so the file is read and the fix loses too few
    kept = "".join(FIX.splitlines(keepends=True)[:5])
    old = "".join(OLD.splitlines(keepends=True)[:-9])
    topic(repo, {"work.py": old + kept})
    r = rw.removed_work("main", "topic", repo=repo)
    assert (found(r), r.files_read) == ([], 1)
    assert found(rw.removed_work("main", "topic", repo=repo, min_lines=7)) == [(fix, [("work.py", 7, 12)])]


def test_a_smaller_share_than_the_least_is_not_named(repo):
    big = "".join(f"line_{i} = {i}\n" for i in range(30))
    commit(repo, {"big.py": big}, "add a long table", 1)
    added = sha(repo)
    topic(repo, {"big.py": "".join(big.splitlines(keepends=True)[9:])}, day=2)
    assert found(rw.removed_work("main", "topic", repo=repo)) == []           # nine of thirty
    assert found(rw.removed_work("main", "topic", repo=repo, min_share=0.25)) == [(added, [("big.py", 9, 30)])]


def test_a_commit_older_than_the_window_is_not_named_and_the_window_is_counted_from_the_base(repo, fix):
    topic(repo, {"work.py": OLD})
    assert found(rw.removed_work("main", "topic", repo=repo, days=5)) == []
    assert found(rw.removed_work("main", "topic", repo=repo, days=6)) == [(fix, [("work.py", 12, 12)])]


def test_a_file_deleted_whole_is_named(repo):
    commit(repo, {"helper.py": "".join(f"def help_{i}(): return {i}\n" for i in range(10))}, "add a helper", 1)
    helper = sha(repo)
    topic(repo, {"helper.py": None}, day=2)
    assert found(rw.removed_work("main", "topic", repo=repo)) == [(helper, [("helper.py", 10, 10)])]


def test_a_file_that_is_only_renamed_is_not_named_and_one_renamed_without_the_fix_is(repo, fix):
    git(repo, "checkout", "-q", "-b", "topic", "main")
    git(repo, "mv", "work.py", "core.py")
    git(repo, "commit", "-qm", "rename the module", day=1)
    r = rw.removed_work("main", "topic", repo=repo)
    assert (found(r), r.unknown, r.files_changed) == ([], [], 1)
    commit(repo, {"core.py": OLD + NEW}, "and paste an old copy into it", 2)
    assert found(rw.removed_work("main", "topic", repo=repo)) == [(fix, [("work.py", 12, 12)])]


def test_a_branch_that_is_only_behind_the_base_is_not_named(repo):
    # the branch leaves main before a later fix, and never had it: merging it keeps the fix, so nothing is lost
    topic(repo, {"work.py": OLD + FIX + NEW}, day=1)
    git(repo, "checkout", "-q", "main")
    commit(repo, {"later.py": "".join(f"later_{i} = {i}\n" for i in range(12))}, "a later fix", 2)
    r = rw.removed_work("main", "topic", repo=repo)
    assert (found(r), r.unknown, r.readable) == ([], [], True)
    assert r.base == sha(repo, "main") and r.merge_base == sha(repo, "main~1") and r.head == sha(repo, "topic")


def test_the_first_commit_of_a_repository_counts_when_it_is_recent(tmp_path):
    r = tmp_path / "young"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, {"a.py": "".join(f"value_{i} = {i}\n" for i in range(10))}, "the first commit", -2)
    first = sha(r)
    commit(r, {"b.txt": "b\n"}, "the base", 0)
    topic(r, {"a.py": "value_0 = 0\n"})
    assert found(rw.removed_work("main", "topic", repo=r)) == [(first, [("a.py", 9, 10)])]


def test_paths_limit_what_is_read(repo, fix):
    topic(repo, {"work.py": OLD, "test_work.py": TEST_OLD})
    r = rw.removed_work("main", "topic", repo=repo, paths=["test_work.py"])
    assert (found(r), r.files_changed, r.files_read) == ([(fix, [("test_work.py", 10, 10)])], 1, 1)


def test_a_head_that_is_the_base_changes_nothing(repo):
    r = rw.removed_work("main", "main", repo=repo)
    assert (r.found, r.unknown, r.files_changed, r.readable) == ([], [], 0, True)
    assert r.base == r.head == r.merge_base == sha(repo, "main")
    assert rw.said(r) == ("No commit of the 14 days before the base loses most of its lines to this change "
                          "(0 files changed, none with 8 lines or more removed).")


def test_a_name_that_git_could_read_as_a_pattern_is_the_file_of_that_name(tmp_path):
    r = tmp_path / "repo"
    for folder in ("[ab]", "a"):
        (r / folder).mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    old = "".join(f"old_{i} = {i}\n" for i in range(12))
    commit(r, {"[ab]/f.py": old, "a/f.py": old}, "the first version", -60)
    ten = "".join(f"new_{i} = {i}\n" for i in range(10))
    commit(r, {"[ab]/f.py": ten + old}, "ten lines at the top", -2)
    commit(r, {"note.txt": "a note\n"}, "the base", 0)
    # the ten new lines stay, and ten old ones go. In a/f.py ten lines go that stand where the new ones stand
    topic(r, {"[ab]/f.py": ten + "".join(old.splitlines(keepends=True)[10:]), "a/f.py": "".join(old.splitlines(keepends=True)[10:])})
    got = rw.removed_work("main", "topic", repo=r)
    assert (found(got), got.unknown, got.files_read) == ([], [], 2)
    assert rw.removed_work("main", "topic", repo=r, paths=["[ab]/*"]).files_changed == 2      # --path stays a pattern


@pytest.mark.parametrize("days", [20_000, 100_000, 999_999, 10 ** 12])
def test_a_window_longer_than_the_calendar_takes_every_commit(repo, fix, days):
    topic(repo, {"work.py": NEW, "test_work.py": TEST_OLD})
    first = sha(repo, "main~2")
    r = rw.removed_work("main", "topic", repo=repo, days=days)
    assert sorted(found(r)) == sorted([(first, [("work.py", 20, 20)]), (fix, [("test_work.py", 10, 10), ("work.py", 12, 12)])])


# ---------------------------------------------------------------------------------------------------------
# what cannot be read is unknown, never nothing


def shallow(repo, tmp_path, depth):
    """A clone with the last `depth` commits of each branch, and the commits where its history is cut."""
    r = tmp_path / f"shallow-{depth}"
    subprocess.run(["git", "clone", "-q", "--depth", str(depth), "--no-single-branch", f"file://{repo}", str(r)],
                   check=True, capture_output=True)
    return r, (r / ".git" / "shallow").read_text().split()


def test_a_loss_behind_the_cut_of_a_shallow_clone_is_unknown(repo, fix, tmp_path):
    topic(repo, {"work.py": OLD})
    assert found(rw.removed_work("main", "topic", repo=repo)) == [(fix, [("work.py", 12, 12)])]
    r, _ = shallow(repo, tmp_path, 1)
    got = rw.removed_work("origin/main", "origin/topic", repo=r)
    assert not got.readable and "whose older history is not here" in got.unknown[0]    # the two tips alone
    r, cut = shallow(repo, tmp_path, 2)
    assert cut == [fix]                                       # the fix is the cut itself: its lines may be older ones
    got = rw.removed_work("origin/main", "origin/topic", repo=r)
    assert found(got) == [] and got.unknown == [
        f"work.py was read in part, because the history here is cut at {fix[:9]} and 12 of the lines it loses were written there or before"]
    said = rw.said(got).splitlines()
    assert said[1] == "1 file could not be read whole, so there the answer is unknown and not nothing."


def test_old_code_rewritten_in_a_shallow_clone_names_nobody(repo, tmp_path):
    git(repo, "checkout", "-q", "main")
    commit(repo, {"other.txt": "another file\n"}, "never touched the code", 1)
    commit(repo, {"last.txt": "the base\n"}, "the base", 2)
    topic(repo, {"work.py": FIX}, day=3)
    assert found(rw.removed_work("main", "topic", repo=repo)) == []
    r, cut = shallow(repo, tmp_path, 2)
    got = rw.removed_work("origin/main", "origin/topic", repo=r)
    assert cut == [sha(repo, "main~1")] and found(got) == []
    assert len(got.unknown) == 1 and f"cut at {cut[0][:9]} and 20 of the lines" in got.unknown[0]


def test_a_cut_outside_the_days_or_with_too_few_lines_leaves_nothing_unknown(repo, fix, tmp_path):
    commit(repo, {"z.txt": "z\n"}, "the base", 1)
    git(repo, "checkout", "-q", "-b", "topic", "main")
    commit(repo, {"work.py": "".join(OLD.splitlines(keepends=True)[9:])}, "the change under review", 2)   # six old lines and the fix go
    r, cut = shallow(repo, tmp_path, 3)
    assert cut == [fix]
    got = rw.removed_work("origin/main", "origin/topic", repo=r, days=5)       # the cut is seven days old
    assert (found(got), got.unknown, got.files_read) == ([], [], 1)
    got = rw.removed_work("origin/main", "origin/topic", repo=r, days=7, min_lines=19)
    assert (found(got), got.unknown, got.files_changed) == ([], [], 1)


def test_a_cut_that_cannot_be_read_leaves_the_file_unknown(repo, monkeypatch):
    topic(repo, {"work.py": OLD})
    monkeypatch.setattr(rw, "_cut", lambda *a, **k: (None, "no answer"))
    r = rw.removed_work("main", "topic", repo=repo)
    assert found(r) == [] and r.files_read == 0 and "could not be told whether the history is cut (no answer)" in r.unknown[0]


def test_a_base_or_head_git_cannot_read_and_a_folder_that_is_no_repository_are_unknown(repo, tmp_path):
    for base, head, word in (("no-such-branch", "HEAD", "the commit no-such-branch"), ("main", "no-such-head", "the commit no-such-head"),
                             ("--output=x", "HEAD", "'--output=x' is not the name of a commit")):
        r = rw.removed_work(base, head, repo=repo)
        assert (r.readable, r.found, r.files_read) == (False, [], 0)
        assert word in r.unknown[0] and rw.said(r).startswith("unknown: ")
        assert "No commit" not in rw.said(r)
    plain = tmp_path / "plain"
    plain.mkdir()
    for folder, word in ((plain, "is not a git repository"), (tmp_path / "missing", "is not a folder")):
        r = rw.removed_work("main", repo=folder)
        assert not r.readable and word in r.unknown[0]
    assert not list(repo.glob("x*"))                          # the name that looks like an option reached no git


def test_two_commits_with_no_shared_history_are_unknown(repo):
    git(repo, "checkout", "-q", "--orphan", "island")
    git(repo, "commit", "-qm", "another beginning", day=1)
    r = rw.removed_work("main", "island", repo=repo)
    assert not r.readable and "share no history" in r.unknown[0]


def test_a_blame_that_does_not_answer_leaves_its_file_unknown(repo, monkeypatch):
    topic(repo, {"work.py": OLD, "test_work.py": TEST_OLD})
    real = subprocess.run

    def slow_blame(cmd, **kw):
        if "blame" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return real(cmd, **kw)
    monkeypatch.setattr(rw.subprocess, "run", slow_blame)
    r = rw.removed_work("main", "topic", repo=repo)
    assert (r.found, r.files_changed, r.files_read, r.readable) == ([], 2, 0, True)
    assert [u.split(" ")[0] for u in r.unknown] == ["test_work.py", "work.py"]
    assert all("git blame did not answer within 10 s" in u for u in r.unknown)
    assert rw.said(r).splitlines()[:2] == [
        "In the 0 files read, no commit of the 14 days before the base loses most of its lines to this change.",
        "2 files could not be read whole, so there the answer is unknown and not nothing."]
    assert rw.said(r).count("unknown: ") == 2


@pytest.mark.parametrize("spent_by, read, left_out", [("--numstat", [], ["test_work.py", "work.py"]),
                                                      ("blame", ["test_work.py"], ["work.py"])])
def test_files_left_when_the_time_is_used_are_unknown(repo, fix, monkeypatch, spent_by, read, left_out):
    topic(repo, {"work.py": OLD, "test_work.py": TEST_OLD})
    now = [0.0]
    real = subprocess.run

    def run(cmd, **kw):
        done = real(cmd, **kw)
        if spent_by in cmd:
            now[0] = 30.0                          # this call used all the time there was
        return done
    monkeypatch.setattr(rw.subprocess, "run", run)
    r = rw.removed_work("main", "topic", repo=repo, budget_s=20, clock=lambda: now[0])
    assert [x["file"] for f in r.found for x in f.files] == read and r.files_read == len(read)
    assert [u.split(" ")[0] for u in r.unknown] == left_out
    assert all("the 20 s this reading may take had passed" in u for u in r.unknown)


# ---------------------------------------------------------------------------------------------------------
# the parts that need no git


def test_a_removed_line_that_looks_like_a_header_is_read_as_a_line():
    diff = "\n".join([
        "diff --git a/q.sql b/q.sql", "index 1111111..2222222 100644", "--- a/q.sql", "+++ b/q.sql",
        "@@ -3,2 +3 @@ CREATE TABLE t (",
        "--- a comment that goes", "-@@ -1 +1 @@ not a header",
        "+++ a comment that comes",
        "@@ -9 +7,0 @@", "-last", "\\ No newline at end of file",
        "@@ -20,0 +19,2 @@", "+one more", "+one more", ""])
    removed, added = rw.removed_lines(diff)
    assert removed == [3, 4, 9]
    assert added == Counter({"++ a comment that comes": 1, "one more": 2})


def test_a_porcelain_blame_is_read_by_line():
    a, b = "a" * 40, "b" * 40
    text = "\n".join([
        f"{a} 1 1 2", "author someone", "committer-time 100", "summary old code", "boundary", "filename f.py",
        "\tone", f"{a} 2 2", "\t  two  ",
        f"{b} 7 3 1", "committer-time 900", "summary a fix", f"previous {a} f.py", "filename f.py", "\t", ""])
    got = rw.blamed(text)
    assert got.who == {1: a, 2: a, 3: b} and got.text == {1: "one", 2: "two", 3: ""}
    assert got.when == {a: 100, b: 900} and got.subject == {a: "old code", b: "a fix"} and got.boundary == {a}


def test_the_judgement_at_its_edges():
    fix = "f" * 40
    blame = rw.Blame(who={i: fix for i in range(1, 17)}, text={i: f"line {i}" for i in range(1, 17)},
                     when={fix: 1000}, subject={fix: "a fix"})
    eight = list(range(1, 9))
    assert rw.judge(eight, Counter(), blame, since=500) == [(fix, 8, 16)]            # eight lines, exactly half
    assert rw.judge(eight[:7], Counter(), blame, since=500) == []                    # one line fewer
    assert rw.judge(eight, Counter(), blame, since=500, min_share=0.51) == []        # a little under the share
    assert rw.judge(eight, Counter(), blame, since=1000) == [(fix, 8, 16)]           # as old as the window allows
    assert rw.judge(eight, Counter(), blame, since=1001) == []                       # one second older
    assert rw.judge(eight, Counter({"line 1": 1}), blame, since=500) == []           # one of them comes back
    blame.boundary.add(fix)
    assert rw.judge(eight, Counter(), blame, since=500) == []                        # the blame stopped there
    blame.boundary.clear()
    blame.text[8] = ""
    assert rw.judge(eight, Counter(), blame, since=500, min_lines=7, min_share=0.4) == [(fix, 7, 15)]   # an empty line is no work


def test_the_file_list_keeps_a_rename_as_one_entry_and_a_binary_file_without_lines():
    listed = rw.changed_files("3\t12\twork.py\0-\t-\tpicture.png\0" + "0\t0\t\0old name.py\0new\tname.py\0")
    assert listed == [("work.py", "work.py", 12), ("picture.png", "picture.png", None), ("old name.py", "new\tname.py", 0)]
    with pytest.raises((ValueError, IndexError)):
        rw.changed_files("not a numstat line\0")


# ---------------------------------------------------------------------------------------------------------
# the command


def test_the_command_reports_with_exit_0_whatever_it_finds(repo, fix, capsys):
    assert cli.TOOLS["removed-work"][0] == "removed_work"
    topic(repo, {"work.py": OLD})
    assert cli.main(["removed-work", "main", "topic", "--repo", str(repo)]) == 0
    assert capsys.readouterr().out.startswith("This change removes 12 of the 12 lines that " + fix[:9])
    assert cli.main(["removed-work", "main", "topic", "--repo", str(repo), "--days", "5"]) == 0
    assert capsys.readouterr().out == ("No commit of the 5 days before the base loses most of its lines to this change "
                                       "(1 file changed, 1 with 8 lines or more removed).\n")
    assert cli.main(["removed-work", "no-such-branch", "--repo", str(repo)]) == 0
    assert capsys.readouterr().out.startswith("unknown: git cannot read the commit no-such-branch")


def test_the_command_prints_the_reading_as_json(repo, fix, capsys):
    topic(repo, {"work.py": OLD})
    assert rw.main(["main", "topic", "--repo", str(repo), "--json", "--path", "work.py"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert set(got) == {"base", "merge_base", "head", "days", "min_lines", "min_share", "found", "unknown",
                        "files_changed", "files_read", "readable"}
    assert (got["days"], got["min_lines"], got["min_share"], got["unknown"]) == (14, 8, 0.5, [])
    assert (got["files_changed"], got["files_read"], got["readable"]) == (1, 1, True)
    assert got["base"] == got["merge_base"] == sha(repo, "main") and got["head"] == sha(repo, "topic")
    assert got["found"] == [{"commit": fix, "subject": SUBJECT,
                             "committed_at": int((DAY0 - timedelta(days=6)).timestamp()), "age_days": 6.0,
                             "removed": 12, "alive": 12,
                             "files": [{"file": "work.py", "removed": 12, "alive": 12}]}]


@pytest.mark.parametrize("argv", [[], ["main", "--min-share", "2"], ["main", "--days", "0"], ["main", "--min-lines", "0"],
                                  ["main", "--budget", "0"], ["main", "topic", "one-too-many"]])
def test_wrong_usage_is_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        rw.main(argv)
    assert stop.value.code == 2
    capsys.readouterr()
