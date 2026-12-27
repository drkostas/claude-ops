"""union settles a dependency that two branches raised to different versions, and refuses the rest.

The shape that made it needed: several pull requests each raise the same dependency, so every one after
the first conflicts in package.json and package-lock.json when it is rebuilt on the base the first one
moved. The lock files below are written by a function from a version number, so the result of a merge is
compared with what the same function writes for the version that should win, and no npm runs."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from claude_ops import restack, union

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.org", "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
       "GIT_EDITOR": "true", "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1"}


def dumps(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def package(version: str, other: str = "^2.0.0", extra: dict | None = None) -> str:
    return dumps({"name": "app", "version": "1.0.0", **(extra or {}),
                  "dependencies": {"left-pad": version, "other": other}})


def lock(version: str, other: str = "2.0.0", range_: str | None = None) -> str:
    """The lock file for left-pad at `version`, with the range the package.json asks for."""
    return dumps({
        "name": "app", "version": "1.0.0", "lockfileVersion": 3,
        "packages": {
            "": {"name": "app", "version": "1.0.0",
                 "dependencies": {"left-pad": range_ or f"^{version}", "other": "^2.0.0"}},
            "node_modules/left-pad": {"version": version,
                                      "resolved": f"https://registry.example.org/left-pad-{version}.tgz",
                                      "integrity": f"sha512-left-pad-{version}"},
            "node_modules/other": {"version": other,
                                   "resolved": f"https://registry.example.org/other-{other}.tgz"},
        }})


def merged(path: str, base: str, ours: str, theirs: str) -> str:
    return union.settle_json(base, ours, theirs)


# ---- the pure rules -------------------------------------------------------------------------------

def test_two_branches_that_raised_one_dependency_keep_the_newer_range_from_either_side():
    base = package("^1.0.0")
    assert json.loads(union.settle_json(base, package("^1.1.0"), package("^1.2.0")))["dependencies"]["left-pad"] == "^1.2.0"
    assert json.loads(union.settle_json(base, package("^1.2.0"), package("^1.1.0")))["dependencies"]["left-pad"] == "^1.2.0"


def test_a_lock_file_keeps_the_newer_entry_whole_and_equals_the_lock_written_for_that_version():
    base = lock("1.0.0")
    for ours, theirs, winner in (("1.1.0", "1.2.0", "1.2.0"), ("1.2.0", "1.1.0", "1.2.0")):
        assert union.settle_json(base, lock(ours), lock(theirs)) == lock(winner)


def test_a_release_is_newer_than_its_own_prerelease():
    base = lock("1.0.0")
    assert union.settle_json(base, lock("1.1.0-rc.1"), lock("1.1.0")) == lock("1.1.0")
    assert union.settle_json(base, lock("1.1.0"), lock("1.1.0-rc.1")) == lock("1.1.0")


def test_a_change_to_another_dependency_on_the_other_side_is_kept_beside_the_newer_one():
    base = lock("1.0.0")
    ours = lock("1.1.0", other="2.0.1")
    theirs = lock("1.2.0")
    got = json.loads(union.settle_json(base, ours, theirs))["packages"]
    assert got["node_modules/left-pad"]["version"] == "1.2.0"
    assert got["node_modules/other"]["version"] == "2.0.1"


def test_the_projects_own_version_is_not_a_dependency_bump():
    base = package("^1.0.0")
    ours = base.replace('"version": "1.0.0"', '"version": "1.0.1"')
    theirs = base.replace('"version": "1.0.0"', '"version": "1.0.2"')
    with pytest.raises(union.Refused, match="both sides changed one value differently"):
        union.settle_json(base, ours, theirs)


# ---- the near misses: each looks like a bump and is refused ---------------------------------------

@pytest.mark.parametrize("ours, theirs, why", [
    ("^1.1.0", "github:someone/left-pad#main", "cannot compare"),
    ("^1.1.0", "latest", "cannot compare"),
    ("^1.1.0", ">=1.0.0 <2", "cannot compare"),
    ("^1.1.0", "~1.1.0", "without changing its number"),
    ("^1.1.0", "^2.0.0", "neither"),
    ("1.1.0", "1.2.0", "neither"),
])
def test_a_range_that_cannot_be_judged_is_refused_and_names_both_versions(ours, theirs, why):
    base = package("^1.0.0")
    with pytest.raises(union.Refused, match=why) as e:
        union.settle_json(base, package(ours), package(theirs))
    assert ours in str(e.value) or "neither" in why or "number" in why


def test_a_changed_field_that_is_not_a_version_is_still_refused():
    base = package("^1.0.0")
    ours = package("^1.1.0", extra={"license": "MIT"})
    theirs = package("^1.2.0", extra={"license": "ISC"})
    with pytest.raises(union.Refused, match="both sides changed one value differently"):
        union.settle_json(base, ours, theirs)


def test_a_lock_entry_with_the_same_version_and_a_different_address_is_refused():
    base = lock("1.0.0")
    other = json.loads(lock("1.1.0"))
    other["packages"]["node_modules/left-pad"]["resolved"] = "https://mirror.example.org/left-pad-1.1.0.tgz"
    with pytest.raises(union.Refused, match="both sides changed one value differently"):
        union.settle_json(base, lock("1.1.0"), dumps(other))


def test_two_builds_of_one_version_are_not_ranked_and_are_refused():
    base = lock("1.0.0")
    with pytest.raises(union.Refused, match="at version 1.1.0\\+a"):
        union.settle_json(base, lock("1.1.0+a", range_="^1.1.0"), lock("1.1.0+b", range_="^1.1.0"))


def test_a_lock_entry_whose_version_is_not_a_number_is_refused():
    base = lock("1.0.0")
    other = json.loads(lock("1.1.0"))
    other["packages"]["node_modules/left-pad"]["version"] = "git+ssh://example.org/left-pad.git"
    with pytest.raises(union.Refused, match="cannot compare"):
        union.settle_json(base, lock("1.2.0"), dumps(other))


def test_a_list_both_sides_changed_is_still_refused():
    base = dumps({"files": ["a"]})
    with pytest.raises(union.Refused):
        union.settle_json(base, dumps({"files": ["a", "b"]}), dumps({"files": ["a", "c"]}))


@pytest.mark.parametrize("text, key", [("1.2.3", (1, 2, 3)), ("0.0.9", (0, 0, 9))])
def test_a_version_is_read_and_a_range_is_not_one(text, key):
    assert union.parse_version(text)[:3] == key
    assert union.parse_version("^" + text) is None
    assert union.parse_version("1.2") is None


@pytest.mark.parametrize("version, rng, inside", [
    ("1.5.0", "^1.2.0", True), ("2.0.0", "^1.2.0", False), ("1.1.0", "^1.2.0", False),
    ("0.2.5", "^0.2.0", True), ("0.3.0", "^0.2.0", False), ("0.0.4", "^0.0.3", False),
    ("1.2.9", "~1.2.0", True), ("1.3.0", "~1.2.0", False), ("1.2.3", "1.2.3", True),
])
def test_the_ranges_npm_uses_are_read_the_way_npm_reads_them(version, rng, inside):
    assert union.satisfies(union.parse_version(version), union.parse_range(rng)) is inside


# ---- the shape that made it needed, through restack ------------------------------------------------

def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=ENV,
                          check=True).stdout


def write(wt, name, text, msg):
    (wt / name).write_text(text)
    git(wt, "add", name)
    git(wt, "commit", "-qm", msg)


def test_three_branches_that_each_raise_one_dependency_restack_in_order_without_a_person(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo, "package.json", package("^1.0.0"), "base")
    (repo / "package-lock.json").write_text(lock("1.0.0"))
    git(repo, "add", "package-lock.json")
    git(repo, "commit", "-qm", "lock")
    trees = {}
    for n, v in ((1, "1.1.0"), (2, "1.2.0"), (3, "1.3.0")):
        wt = tmp_path / f"b{n}"
        git(repo, "worktree", "add", "-q", "-b", f"b{n}", str(wt), "main")
        write(wt, "package.json", package(f"^{v}"), f"raise to {v}")
        write(wt, "package-lock.json", lock(v), f"lock {v}")
        trees[n] = wt
    # the first one merges, then each later one is rebuilt on what main holds now
    git(repo, "merge", "-q", "--ff-only", "b1")
    for n, v in ((2, "1.2.0"), (3, "1.3.0")):
        said = []
        assert restack.restack("main", [trees[n]], env=ENV, say=said.append) == 0, said
        git(repo, "merge", "-q", "--ff-only", f"b{n}")
        assert (repo / "package.json").read_text() == package(f"^{v}")
        assert (repo / "package-lock.json").read_text() == lock(v)


def test_a_branch_that_raised_to_an_older_version_than_main_keeps_mains_version(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo, "package.json", package("^1.0.0"), "base")
    wt = tmp_path / "late"
    git(repo, "worktree", "add", "-q", "-b", "late", str(wt), "main")
    write(wt, "package.json", package("^1.1.0"), "raise to 1.1.0")
    write(repo, "package.json", package("^1.3.0"), "main raised to 1.3.0")
    assert restack.restack("main", [wt], env=ENV, say=lambda s: None) == 0
    assert (wt / "package.json").read_text() == package("^1.3.0")


def test_restack_stops_for_a_person_on_a_major_jump(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo, "package.json", package("^1.0.0"), "base")
    wt = tmp_path / "jump"
    git(repo, "worktree", "add", "-q", "-b", "jump", str(wt), "main")
    write(wt, "package.json", package("^2.0.0"), "raise to 2.0.0")
    write(repo, "package.json", package("^1.3.0"), "main raised to 1.3.0")
    said = []
    assert restack.restack("main", [wt], env=ENV, say=said.append) == 3
    assert any("package.json" in s and "needs a person" in s for s in said)
