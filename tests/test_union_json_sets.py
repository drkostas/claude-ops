"""union merges the lists of a JSON file named with --set as sets, and refuses everything else.

The shape that made it needed: a JSON index that maps each area to a list of file patterns, where every
pull request that adds a file appends one pattern to its area's list. Two pull requests that append to the
same list both change the line of the old last entry (it gains a comma), so the second one conflicts when
it is rebased, although the order inside the list means nothing. Without --set such a list is still
refused, which the near misses below hold."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from claude_ops import union

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.org", "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
       "GIT_EDITOR": "true", "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1"}


def dumps(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def owners(*patterns: str, other: list | None = None) -> str:
    return dumps({"areas": {"core": {"owner": "alice", "patterns": list(patterns)},
                            "docs": {"owner": "bob", "patterns": other if other is not None else ["docs/*"]}}})


def merged_patterns(base: str, ours: str, theirs: str) -> list:
    return json.loads(union.settle_json(base, ours, theirs, lists_as_sets=True))["areas"]["core"]["patterns"]


# ---- the pure rules -------------------------------------------------------------------------------

def test_two_branches_that_each_append_to_one_list_both_land_upstream_first():
    base = owners("src/a.py", "src/b.py")
    assert merged_patterns(base, owners("src/a.py", "src/b.py", "src/c.py"),
                           owners("src/a.py", "src/b.py", "src/d.py")) == ["src/a.py", "src/b.py", "src/c.py", "src/d.py"]


def test_an_entry_the_commit_added_goes_in_after_the_entry_before_it():
    base = owners("src/a.py", "src/z.py")
    assert merged_patterns(base, owners("src/a.py", "src/z.py", "src/y.py"),
                           owners("src/a.py", "src/m.py", "src/z.py")) == ["src/a.py", "src/m.py", "src/z.py", "src/y.py"]


def test_an_entry_either_side_removed_is_dropped_and_the_others_addition_kept():
    base = owners("src/a.py", "src/b.py")
    assert merged_patterns(base, owners("src/a.py", "src/c.py"), owners("src/a.py", "src/b.py", "src/d.py")) \
        == ["src/a.py", "src/c.py", "src/d.py"]
    assert merged_patterns(base, owners("src/a.py", "src/b.py", "src/c.py"), owners("src/b.py", "src/d.py")) \
        == ["src/b.py", "src/c.py", "src/d.py"]


def test_an_entry_both_sides_added_appears_once():
    base = owners("src/a.py")
    assert merged_patterns(base, owners("src/a.py", "src/c.py", "src/b.py"),
                           owners("src/a.py", "src/b.py")) == ["src/a.py", "src/c.py", "src/b.py"]


def test_a_change_to_another_key_on_the_other_side_is_kept_beside_the_merged_list():
    base = owners("src/a.py")
    ours = owners("src/a.py", "src/c.py")
    theirs = json.loads(owners("src/a.py", "src/d.py"))
    theirs["areas"]["docs"]["owner"] = "carol"
    out = json.loads(union.settle_json(base, ours, dumps(theirs), lists_as_sets=True))
    assert out["areas"]["core"]["patterns"] == ["src/a.py", "src/c.py", "src/d.py"]
    assert out["areas"]["docs"]["owner"] == "carol"


def test_both_sides_adding_one_key_with_different_lists_keeps_both_lists_entries():
    base = dumps({"areas": {}})
    ours = dumps({"areas": {"new": ["x/a.py"]}})
    theirs = dumps({"areas": {"new": ["x/b.py"]}})
    assert json.loads(union.settle_json(base, ours, theirs, lists_as_sets=True))["areas"]["new"] == ["x/a.py", "x/b.py"]


@pytest.mark.parametrize("ours, theirs", [
    ([1, 2, 3], [1, 2, 4]),
    ([{"p": "a"}, {"p": "c"}], [{"p": "a"}, {"p": "d"}]),
])
def test_a_list_of_anything_but_text_is_still_refused(ours, theirs):
    base = dumps({"items": ours[:-1]})
    with pytest.raises(union.Refused, match="not text"):
        union.settle_json(base, dumps({"items": ours}), dumps({"items": theirs}), lists_as_sets=True)


def test_a_list_that_holds_an_entry_twice_is_refused_and_names_it():
    base = owners("src/a.py")
    with pytest.raises(union.Refused, match="'src/c.py' twice"):
        union.settle_json(base, owners("src/a.py", "src/c.py", "src/c.py"), owners("src/a.py", "src/d.py"),
                          lists_as_sets=True)


def test_a_value_both_sides_changed_differently_is_still_refused():
    base = owners("src/a.py")
    ours, theirs = json.loads(owners("src/a.py", "src/c.py")), json.loads(owners("src/a.py", "src/d.py"))
    ours["areas"]["docs"]["owner"], theirs["areas"]["docs"]["owner"] = "carol", "dave"
    with pytest.raises(union.Refused, match="one value differently"):
        union.settle_json(base, dumps(ours), dumps(theirs), lists_as_sets=True)


def test_without_set_a_list_both_sides_changed_is_still_refused():
    """The near miss: the same two appends, for a JSON file that was not named with --set."""
    base = owners("src/a.py", "src/b.py")
    with pytest.raises(union.Refused):
        union.settle_json(base, owners("src/a.py", "src/b.py", "src/c.py"), owners("src/a.py", "src/b.py", "src/d.py"))


# ---- through a real rebase ------------------------------------------------------------------------

def git(wt, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(wt), *args], env=ENV, capture_output=True, text=True, check=False)


def stopped_rebase(tmp_path, ours: str, theirs: str, base: str):
    """A repository whose branch `topic` (adding `theirs`) is stopped rebasing onto `main` (adding
    `ours`), both from `base`, in owners.json."""
    wt = tmp_path / "repo"
    wt.mkdir()
    git(wt, "init", "-q", "-b", "main")
    (wt / "owners.json").write_text(base)
    git(wt, "add", "owners.json")
    git(wt, "commit", "-q", "-m", "base")
    git(wt, "checkout", "-q", "-b", "topic")
    (wt / "owners.json").write_text(theirs)
    git(wt, "commit", "-q", "-am", "topic adds a pattern")
    git(wt, "checkout", "-q", "main")
    (wt / "owners.json").write_text(ours)
    git(wt, "commit", "-q", "-am", "main adds a pattern")
    git(wt, "checkout", "-q", "topic")
    r = git(wt, "-c", "merge.conflictStyle=diff3", "rebase", "main")
    assert r.returncode != 0 and union.conflicted(wt, ENV) == ["owners.json"], r.stdout + r.stderr
    return wt


def test_a_rebase_stopped_on_two_appends_settles_and_stages_with_set(tmp_path):
    base = owners("src/a.py", "src/b.py")
    wt = stopped_rebase(tmp_path, owners("src/a.py", "src/b.py", "src/c.py"),
                        owners("src/a.py", "src/b.py", "src/d.py"), base)
    assert union.settle_tree(wt, sets=("owners.json",), env=ENV) == 0
    assert json.loads((wt / "owners.json").read_text())["areas"]["core"]["patterns"] \
        == ["src/a.py", "src/b.py", "src/c.py", "src/d.py"]
    assert union.conflicted(wt, ENV) == []
    assert git(wt, "-c", "core.editor=true", "rebase", "--continue").returncode == 0


def test_the_same_rebase_without_set_is_refused_and_left_as_git_left_it(tmp_path, capsys):
    base = owners("src/a.py", "src/b.py")
    wt = stopped_rebase(tmp_path, owners("src/a.py", "src/b.py", "src/c.py"),
                        owners("src/a.py", "src/b.py", "src/d.py"), base)
    before = (wt / "owners.json").read_text()
    assert union.settle_tree(wt, env=ENV) == 1
    assert (wt / "owners.json").read_text() == before
    assert "owners.json: refused" in capsys.readouterr().err


# ---- settle_file, the one set of rules settle_tree and a predicting caller share -------------------

def test_settle_file_merges_a_json_file_named_as_a_set_and_refuses_it_unnamed():
    base = owners("src/a.py")
    ours, theirs = owners("src/a.py", "src/c.py"), owners("src/a.py", "src/d.py")
    out = union.settle_file("owners.json", None, base, ours, theirs, sets=("owners.json",))
    assert json.loads(out)["areas"]["core"]["patterns"] == ["src/a.py", "src/c.py", "src/d.py"]
    with pytest.raises(union.Refused):
        union.settle_file("owners.json", None, base, ours, theirs)


def test_settle_file_refuses_a_file_one_side_deleted_on_every_path():
    for f, sets in (("owners.json", ("owners.json",)), ("ledger.py", ("ledger.py",)), ("notes.txt", ())):
        with pytest.raises(union.Refused, match="one side deleted it"):
            union.settle_file(f, None, "a\n", "a\nb\n", None, sets=sets)
    with pytest.raises(union.Refused, match="one side deleted it"):
        union.settle_file("notes.txt", None, "a\n", "a\nb\n", "a\nc\n")


def test_settle_file_refuses_a_set_ledger_that_does_not_parse():
    base = "X = [\n    'a',\n]\n"
    with pytest.raises(union.Refused, match="does not parse"):
        union.settle_file("ledger.py", None, base, base.replace("]\n", "]\n)\n"), base.replace("'a',\n", "'a',\n    'b',\n"),
                          sets=("ledger.py",))


def test_settle_file_keeps_both_sides_of_a_plain_block_as_settle_tree_does():
    merged = "a\n<<<<<<< ours\nb\n||||||| base\n=======\nc\n>>>>>>> theirs\n"
    assert union.settle_file("notes.txt", merged, "a\n", "a\nb\n", "a\nc\n") == "a\nb\nc\n"
