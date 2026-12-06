"""go-facts reads the facts about a tested commit and a rebased one from git. Each fact has a planted fault."""
import json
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
