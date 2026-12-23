"""One file for each change in changelog.d, and CHANGELOG.md written when a version is released."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ".github/scripts/changelog_files.sh"
OLD = "# Changelog\n\n<!-- towncrier release notes start -->\n\n## 0.4.0\n\n- An older line.\n"


@pytest.fixture
def repo(tmp_path):
    """A repository with this one's own settings, script and template, on a branch from its main."""
    for name in (SCRIPT, "changelog.d/README.md", "changelog.d/_template.md", "pyproject.toml"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, tmp_path / name)
    put(tmp_path, "CHANGELOG.md", OLD)
    put(tmp_path, "src/a.py", "A = 1\n")
    git(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path)
    git(tmp_path, "checkout", "-q", "-b", "topic")
    return tmp_path


def git(at, *args):
    return subprocess.run(["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=t@example.org", *args], check=True,
                          capture_output=True, text=True).stdout


def put(at, name, text):
    (at / name).parent.mkdir(parents=True, exist_ok=True)
    (at / name).write_text(text)


def commit(at):
    git(at, "add", "-A")
    git(at, "commit", "-q", "-m", "a change")


def asked(at, what="main"):
    r = subprocess.run(["bash", SCRIPT, what], cwd=at, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def bump(at, to):
    p = at / "pyproject.toml"
    old = next(ln for ln in p.read_text().splitlines() if ln.startswith("version = "))
    p.write_text(p.read_text().replace(old, f'version = "{to}"', 1))


def gather(at, version):
    subprocess.run([sys.executable, "-m", "towncrier", "build", "--yes", "--version", version], cwd=at, check=True, capture_output=True, text=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org"})


def test_a_change_of_the_package_needs_its_file(repo):
    put(repo, "src/a.py", "A = 2\n")
    commit(repo)
    rc, said = asked(repo)
    assert rc == 1 and "changelog.d/+a-few-words.change.md" in said
    put(repo, "changelog.d/+a-is-two.change.md", "`A` is 2.\n")
    commit(repo)
    assert asked(repo)[0] == 0


def test_a_change_outside_the_package_needs_none(repo):
    put(repo, "README.md", "words\n")
    commit(repo)
    assert asked(repo)[0] == 0


def test_a_line_written_in_the_changelog_is_refused(repo):
    put(repo, "CHANGELOG.md", OLD.replace("- An older", "- A new line.\n- An older"))
    put(repo, "changelog.d/+new.change.md", "A new line.\n")
    commit(repo)
    rc, said = asked(repo)
    assert rc == 1 and "file of its own" in said


def test_an_older_line_may_be_corrected(repo):
    put(repo, "CHANGELOG.md", OLD.replace("An older line.", "An older line, spelled right."))
    commit(repo)
    assert asked(repo)[0] == 0


@pytest.mark.parametrize("name", ["new.md", "12.change.md", "+new.fix.md", "deep/+new.change.md"])
def test_a_name_the_release_would_not_read_is_refused(repo, name):
    put(repo, f"changelog.d/{name}", "A line.\n")
    commit(repo)
    rc, said = asked(repo)
    assert rc == 1 and name in said


def test_two_changes_at_once_do_not_conflict_and_a_release_gathers_both(repo):
    for topic, line in (("one", "The first line, with `code`."), ("two", "The second line. It has two sentences.")):
        git(repo, "checkout", "-q", "-b", topic, "main")
        put(repo, f"src/{topic}.py", "")
        put(repo, f"changelog.d/+{topic}.change.md", line + "\n")
        commit(repo)
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "one", "one")
    git(repo, "merge", "-q", "--no-ff", "-m", "two", "two")
    git(repo, "checkout", "-q", "-b", "release")
    bump(repo, "9.0.0")
    commit(repo)
    rc, said = asked(repo)
    assert rc == 1 and "+one.change.md" in said and "+two.change.md" in said, "a version with files left over is refused"
    assert asked(repo, "--tag")[0] == 1
    gather(repo, "9.0.0")
    commit(repo)
    text = (repo / "CHANGELOG.md").read_text()
    assert text.index("## 9.0.0") < text.index("- The first line, with `code`.") < text.index("- The second line. It has two sentences.") < text.index("## 0.4.0")
    assert "- An older line." in text and not list((repo / "changelog.d").glob("*.change.md"))
    assert asked(repo)[0] == 0 and asked(repo, "--tag")[0] == 0


def test_a_version_is_refused_while_older_lines_stand_under_unreleased(repo):
    bump(repo, "9.0.0")
    put(repo, "CHANGELOG.md", OLD.replace("## 0.4.0", "## Unreleased"))
    commit(repo)
    rc, said = asked(repo)
    assert rc == 1 and "Unreleased" in said


def test_a_base_git_does_not_know_is_no_silent_pass(repo):
    assert asked(repo, "origin/nowhere")[0] == 1
