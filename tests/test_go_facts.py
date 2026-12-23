"""go-facts reads the facts about a tested commit and a rebased one from git. Each fact has a planted fault."""
import json
import os
import subprocess

import pytest

from claude_ops import go_facts as gf


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()


def write(repo, name, text):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"write {name}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    write(r, "a.txt", "a\n")
    write(r, "list.txt", "".join(f"{i}\n" for i in range(1, 7)))
    return r


def topic(repo, name="topic", start="main"):
    git(repo, "checkout", "-q", "-b", name, start)


def rebase(repo, branch="topic", onto="main"):
    git(repo, "checkout", "-q", branch)
    git(repo, "rebase", "-q", onto)
    return git(repo, "rev-parse", "HEAD")


def test_a_clean_rebase_agrees_on_every_fact(repo):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    git(repo, "checkout", "-q", "main")
    write(repo, "c.txt", "elsewhere\n")
    rebased = rebase(repo)
    f = gf.facts(repo, tested, rebased, ["main"])
    assert f["change_ids_agree"] is True and f["files_agree"] is True and f["between_is_base_move"] is True
    assert [row["path"] for row in f["files"]] == ["b.txt"]
    assert f["between"]["changed_between_the_commits"] == ["c.txt"] == f["between"]["changed_by_the_base"]
    assert gf.status(f) == 0


def test_an_edit_made_during_the_rebase_changes_the_id_the_hash_and_the_file_lists(repo):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    git(repo, "checkout", "-q", "main")
    write(repo, "c.txt", "elsewhere\n")
    rebased = rebase(repo)
    rebased = write(repo, "b.txt", "b edited\n")
    write(repo, "extra.txt", "x\n")
    rebased = git(repo, "rev-parse", "HEAD")
    f = gf.facts(repo, tested, rebased, ["main"])
    assert f["change_ids_agree"] is False and f["files_agree"] is False
    assert f["files_differ"] == ["b.txt", "extra.txt"]
    assert f["between_is_base_move"] is False and f["between"]["only_between_the_commits"] == ["b.txt", "extra.txt"]
    assert gf.status(f) == 1


def test_two_bases_with_different_change_ids_disagree(repo):
    # the branch sits on a lower branch, so its own change differs against the lower branch and against main
    topic(repo, "low")
    write(repo, "low.txt", "low\n")
    topic(repo, "high", "low")
    head = write(repo, "high.txt", "high\n")
    f = gf.facts(repo, head, head, ["low", "main"])
    ids = {row["base"]: row["tested_id"] for row in f["bases"]}
    assert ids["low"] != ids["main"]
    # one commit read against two bases agrees with itself on each base, so the fault is the pair of bases
    assert [row["agree"] for row in f["bases"]] == [True, True]
    other = write(repo, "high2.txt", "more\n")
    g = gf.facts(repo, head, other, ["low", "main"])
    assert g["change_ids_agree"] is False


def test_a_missing_commit_and_a_missing_base_are_unknown_never_a_number(repo):
    topic(repo)
    head = write(repo, "b.txt", "b\n")
    f = gf.facts(repo, "0" * 40, head, ["main"])
    assert f["tested"] == "unknown" and f["files"] == "unknown" and f["between"] == "unknown"
    assert f["bases"][0]["tested_id"] == "unknown" and f["change_ids_agree"] is None
    assert gf.status(f) == 3
    g = gf.facts(repo, head, head, ["no-such-base"])
    assert g["bases"][0]["sha"] == "unknown" and g["files_agree"] is None and gf.status(g) == 3


def test_an_empty_change_is_unknown(repo):
    f = gf.facts(repo, "main", "main", ["main"])
    assert f["bases"][0]["tested_id"] == "unknown" and f["change_ids_agree"] is None


def _shared(repo):
    write(repo, "shared.txt", "".join(f"{c}\n" for c in "abcdefgh"))


def _branch_and_base(repo, base_line_edit):
    _shared(repo)
    topic(repo)
    (repo / "shared.txt").write_text("".join(f"{'B' if c == 'b' else c}\n" for c in "abcdefgh"))
    git(repo, "add", "shared.txt")
    git(repo, "commit", "-qm", "branch edits b")
    tested = write(repo, "own.txt", "own\n")
    git(repo, "checkout", "-q", "main")
    lines = base_line_edit.upper()
    write(repo, "shared.txt", "".join(f"{lines if c == base_line_edit else c}\n" for c in "abcdefgh"))
    return tested


def test_a_clean_rebase_over_a_file_the_base_also_changed_agrees(repo):
    tested = _branch_and_base(repo, "g")
    rebased = rebase(repo)
    f = gf.facts(repo, tested, rebased, ["main"])
    row = {r["path"]: r for r in f["files"]}["shared.txt"]
    assert row["tested"] != row["rebased"]                      # the whole file differs, legitimately
    assert row["same_change"] is True and f["files_agree"] is True and f["change_ids_agree"] is True
    assert gf.status(f) == 0


def test_a_hand_edit_to_the_shared_file_during_that_rebase_disagrees(repo):
    tested = _branch_and_base(repo, "g")
    rebase(repo)
    (repo / "shared.txt").write_text((repo / "shared.txt").read_text().replace("d\n", "D by hand\n"))
    git(repo, "add", "shared.txt")
    git(repo, "commit", "-qm", "edit during the rebase")
    rebased = git(repo, "rev-parse", "HEAD")
    f = gf.facts(repo, tested, rebased, ["main"])
    assert f["files_agree"] is False and f["files_differ"] == ["shared.txt"] and gf.status(f) == 1


def test_a_base_edit_two_lines_from_the_branch_edit_still_agrees(repo):
    tested = _branch_and_base(repo, "d")                        # d is two lines below b, inside git's usual context
    rebased = rebase(repo)
    f = gf.facts(repo, tested, rebased, ["main"])
    assert f["change_ids_agree"] is True and f["files_agree"] is True and gf.status(f) == 0


def test_a_branch_that_changes_no_file_has_no_file_comparison(repo):
    f = gf.facts(repo, "main", "main", ["main"])
    assert f["files"] == "unknown" and f["files_agree"] is None and gf.status(f) == 3


def test_a_file_deleted_in_one_commit_is_marked_deleted(repo):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    git(repo, "rm", "-q", "b.txt")
    git(repo, "commit", "-qm", "drop b")
    gone = git(repo, "rev-parse", "HEAD")
    f = gf.facts(repo, tested, gone, ["main"])
    row = {r["path"]: r for r in f["files"]}["b.txt"]
    assert row["rebased"] == "deleted" and row["tested"] != "deleted" and f["files_agree"] is False


def test_a_path_with_a_space_and_a_non_ascii_name_is_read(repo):
    topic(repo)
    tested = write(repo, "dir/a name é.txt", "x\n")
    f = gf.facts(repo, tested, tested, ["main"])
    assert [r["path"] for r in f["files"]] == ["dir/a name é.txt"] and f["files_agree"] is True


def test_a_base_move_the_rebased_commit_does_not_carry_is_named(repo):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    git(repo, "checkout", "-q", "main")
    new_main = write(repo, "c.txt", "elsewhere\n")
    # a commit on the new base that keeps the old tree, so it lacks the file the base added
    tree = git(repo, "rev-parse", f"{tested}^{{tree}}")
    rebased = git(repo, "commit-tree", tree, "-p", new_main, "-m", "same tree on the new base")
    f = gf.facts(repo, tested, rebased, ["main"])
    assert f["between"]["changed_between_the_commits"] == []
    assert f["between"]["only_by_the_base"] == ["c.txt"] and f["between_is_base_move"] is False
    assert gf.status(f) == 1


def test_the_command_prints_text_and_json_and_sets_the_exit_status(repo, capsys):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    assert gf.main([tested, tested, "--base", "main", "--repo", str(repo)]) == 0
    text = capsys.readouterr().out
    assert "Same change on every base given? yes" in text and "b.txt" in text
    assert gf.main([tested, "0" * 40, "--base", "main", "--repo", str(repo), "--json"]) == 3
    data = json.loads(capsys.readouterr().out)
    assert data["rebased"] == "unknown"


def test_a_clean_rebase_adds_no_line_and_a_hand_added_line_is_named(repo):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    git(repo, "checkout", "-q", "main")
    write(repo, "c.txt", "elsewhere\n")
    rebased = rebase(repo)
    f = gf.facts(repo, tested, rebased, ["main"])
    assert f["new_lines"] == [] and f["adds_nothing_new"] is True
    (repo / "b.txt").write_text("b\nsneaked in\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "an added line during the rebase")
    edited = git(repo, "rev-parse", "HEAD")
    g = gf.facts(repo, tested, edited, ["main"])
    assert g["new_lines"] == [{"path": "b.txt", "line": "sneaked in"}] and g["adds_nothing_new"] is False
    assert gf.status(g) == 1


def test_a_line_added_twice_is_counted_for_each_copy(repo):
    topic(repo)
    tested = write(repo, "b.txt", "same\n")
    (repo / "b.txt").write_text("same\nsame\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "a second copy")
    two = git(repo, "rev-parse", "HEAD")
    f = gf.facts(repo, tested, two, ["main"])
    assert f["new_lines"] == [{"path": "b.txt", "line": "same"}]


def test_a_branch_that_merged_the_base_is_named_and_a_rebased_one_is_not(repo):
    topic(repo)
    tested = write(repo, "b.txt", "b\n")
    git(repo, "checkout", "-q", "main")
    write(repo, "c.txt", "elsewhere\n")
    git(repo, "checkout", "-q", "topic")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge main in", "main")
    merged = git(repo, "rev-parse", "HEAD")
    f = gf.facts(repo, tested, merged, ["main"])
    assert f["base_merges"] == {"tested": [], "rebased": [merged]}
    git(repo, "checkout", "-q", "-B", "again", tested)
    rebased = rebase(repo, "again")
    assert gf.facts(repo, tested, rebased, ["main"])["base_merges"] == {"tested": [], "rebased": []}


def test_an_unreadable_commit_gives_unknown_lines_and_merges(repo):
    topic(repo)
    head = write(repo, "b.txt", "b\n")
    f = gf.facts(repo, head, "0" * 40, ["main"])
    assert f["new_lines"] == "unknown" and f["base_merges"] == "unknown" and f["adds_nothing_new"] is None


def _write_many(repo, name, text, msg="edit"):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


OLD_TESTS = '''import pytest


def fixture_one():
    return 1


def test_alpha():
    assert fixture_one() == 1


def test_beta():
    x = fixture_one()
    assert x == 1
'''


def test_a_change_that_only_reframes_old_tests_adds_none(repo):
    _write_many(repo, "tests/test_thing.py", OLD_TESTS, "tests")
    topic(repo)
    head = _write_many(repo, "tests/test_thing.py", OLD_TESTS.replace("x = fixture_one()", "x = fixture_one() + 0"), "reframe")
    f = gf.facts(repo, head, head, ["main"])
    one = f["tests"]["rebased"]
    assert one["added"] == [] and one["changed"] == [{"path": "tests/test_thing.py", "name": "test_beta"}]
    assert one["removed"] == [] and one["unread"] == []


def test_new_test_functions_are_named_as_added_and_a_removed_one_is_named(repo):
    _write_many(repo, "tests/test_thing.py", OLD_TESTS, "tests")
    topic(repo)
    new = OLD_TESTS.replace("def test_alpha():\n    assert fixture_one() == 1\n\n\n", "") + "\n\ndef test_gamma():\n    assert True\n\n\nasync def test_delta():\n    assert True\n"
    head = _write_many(repo, "tests/test_thing.py", new, "more")
    one = gf.facts(repo, head, head, ["main"])["tests"]["tested"]
    assert [r["name"] for r in one["added"]] == ["test_delta", "test_gamma"]
    assert [r["name"] for r in one["removed"]] == ["test_alpha"]
    assert one["changed"] == []


def test_a_new_test_file_adds_all_its_functions_and_a_non_python_test_file_is_not_read(repo):
    topic(repo)
    _write_many(repo, "pkg/widget_test.py", "def test_one():\n    pass\n\ndef helper():\n    pass\n", "py")
    head = _write_many(repo, "tests/widget.spec.js", "it('works', () => {});\n", "js")
    one = gf.facts(repo, head, head, ["main"])["tests"]["rebased"]
    assert one["added"] == [{"path": "pkg/widget_test.py", "name": "test_one"}]
    assert one["unread"] == ["tests/widget.spec.js"]


def test_a_branch_with_no_test_file_reports_empty_lists_and_an_unreadable_commit_is_unknown(repo):
    topic(repo)
    head = write(repo, "b.txt", "b\n")
    one = gf.facts(repo, head, head, ["main"])["tests"]["tested"]
    assert one == {"added": [], "changed": [], "removed": [], "unread": []}
    assert gf.facts(repo, head, "0" * 40, ["main"])["tests"] == "unknown"


def _dated(repo, name, text, when):
    """Write and commit a file with a commit date of its own."""
    (repo / name).write_text(text)
    git(repo, "add", name)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", f"write {name}"],
                   check=True, capture_output=True, env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
    return git(repo, "rev-parse", "HEAD")


def test_a_branch_that_sets_a_file_back_to_the_bases_older_version_is_named_with_the_commit_it_undoes(repo):
    write(repo, "f.txt", "one\n")
    newer = write(repo, "f.txt", "two\n")
    write(repo, "g.txt", "untouched\n")
    topic(repo)
    write(repo, "own.txt", "the branch's own work\n")
    head = write(repo, "f.txt", "one\n")                     # the older version, as a copy from an old tree carries it
    assert gf.taken_back(repo, head, "main") == [("f.txt", "older version", newer)]


def test_a_branchs_own_change_and_a_branch_that_is_only_behind_take_nothing_back(repo):
    start = write(repo, "f.txt", "one\n")
    topic(repo)
    own = write(repo, "f.txt", "one, and the branch's own line\n")       # a new content the base never held
    assert gf.taken_back(repo, own, "main") == []
    topic(repo, "behind", start)
    behind = write(repo, "b.txt", "b\n")
    git(repo, "checkout", "-q", "main")
    write(repo, "f.txt", "two\n")                              # the base moves on, and the branch never changes f.txt
    assert gf.taken_back(repo, behind, "main") == []


def test_what_a_merge_brought_into_the_base_counts_as_the_bases_own_work(repo):
    write(repo, "f.txt", "one\n")
    topic(repo, "side")
    write(repo, "f.txt", "two\n")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "side", "-m", "merge side")
    merge = git(repo, "rev-parse", "HEAD")
    topic(repo)
    head = write(repo, "f.txt", "one\n")
    assert gf.taken_back(repo, head, "main") == [("f.txt", "older version", merge)]


def test_deleting_a_file_the_base_just_added_is_named_and_deleting_an_old_one_is_not(repo):
    _dated(repo, "old name.txt", "long here\n", "2020-01-01T12:00:00+00:00")
    added = write(repo, "new.txt", "just added\n")
    topic(repo)
    git(repo, "rm", "-q", "new.txt", "old name.txt")
    git(repo, "commit", "-qm", "delete both")
    head = git(repo, "rev-parse", "HEAD")
    assert gf.taken_back(repo, head, "main") == [("new.txt", "deleted", added)]


def _aged(tmp_path):
    r = tmp_path / "aged"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    return r


def test_a_copy_older_than_the_window_is_named_when_the_base_changed_the_file_inside_it(tmp_path):
    r = _aged(tmp_path)
    _dated(r, "f.txt", "one\n", "2020-01-01T12:00:00+00:00")
    undone = _dated(r, "f.txt", "two\n", "2020-01-02T12:00:00+00:00")
    newest = write(r, "f.txt", "three\n")                      # the base's work inside the window
    topic(r)
    head = write(r, "f.txt", "one\n")                         # and a copy from long before the window
    assert gf.taken_back(r, head, "main") == [("f.txt", "older version", undone)]
    topic(r, "nearer", newest)
    assert gf.taken_back(r, write(r, "f.txt", "two\n"), "main") == [("f.txt", "older version", newest)]


def test_a_file_the_base_left_alone_inside_the_window_may_be_put_back(tmp_path):
    r = _aged(tmp_path)
    _dated(r, "f.txt", "one\n", "2020-01-01T12:00:00+00:00")
    undone = _dated(r, "f.txt", "two\n", "2020-01-02T12:00:00+00:00")
    write(r, "g.txt", "the base's work inside the window\n")
    topic(r)
    head = write(r, "f.txt", "one\n")
    assert gf.taken_back(r, head, "main") == []
    assert gf.taken_back(r, head, "main", since="2019-12-31") == [("f.txt", "older version", undone)]


def test_bringing_back_a_file_the_base_just_deleted_is_named_and_a_new_file_of_that_name_is_not(tmp_path):
    r = _aged(tmp_path)
    _dated(r, "dead.txt", "old code\n", "2020-01-01T12:00:00+00:00")
    git(r, "rm", "-q", "dead.txt")
    git(r, "commit", "-qm", "remove dead.txt")
    removed = git(r, "rev-parse", "HEAD")
    topic(r)
    assert gf.taken_back(r, write(r, "dead.txt", "old code\n"), "main") == [("dead.txt", "older version", removed)]
    topic(r, "other", removed)
    assert gf.taken_back(r, write(r, "dead.txt", "something else\n"), "main") == []


def test_a_change_of_mode_alone_takes_nothing_back(repo):
    for text in ("one\n", "two\n", "one\n"):                  # the base held this content before, and holds it now
        write(repo, "tool.sh", text)
    topic(repo)
    git(repo, "update-index", "--chmod=+x", "tool.sh")
    git(repo, "commit", "-qm", "make it runnable")
    assert gf.taken_back(repo, git(repo, "rev-parse", "HEAD"), "main") == []


def test_a_mode_the_base_changed_inside_the_window_is_no_recent_work(tmp_path):
    r = _aged(tmp_path)
    _dated(r, "tool.sh", "one\n", "2020-01-01T12:00:00+00:00")
    undone = _dated(r, "tool.sh", "two\n", "2020-01-02T12:00:00+00:00")
    git(r, "update-index", "--chmod=+x", "tool.sh")
    git(r, "commit", "-qm", "make it runnable")
    topic(r)
    head = write(r, "tool.sh", "one\n")
    assert gf.taken_back(r, head, "main") == []
    assert gf.taken_back(r, head, "main", since="2019-12-31") == [("tool.sh", "older version", undone)]


def test_a_commit_git_cannot_read_is_unknown_and_never_an_empty_list(repo):
    assert gf.taken_back(repo, "no-such-commit", "main") is None
    assert gf.taken_back(repo, "main", "no-such-base") is None
