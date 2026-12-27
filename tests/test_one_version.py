"""A program that keeps the version it began with, run against a real checkout that moves while it runs."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
ENV = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "PYTHONPATH": str(SRC),
       "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.org", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.org"}


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], env=ENV, check=True, capture_output=True, text=True).stdout.strip()


def commit(root, files, message):
    for name, text in files.items():
        at = root / name
        if text is None:
            at.unlink()
            continue
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def versions(tmp_path_factory):
    """A repository with an old and a new version, made once for all the tests."""
    repo = tmp_path_factory.mktemp("versions")
    git(repo, "init", "-q", "-b", "main")
    old = commit(repo, {"app/__init__.py": "from claude_ops import one_version\nKEPT = one_version.keep('app')\n",
                        "app/words.py": "old_name = 'old'\n", "app/late.py": "from app.words import old_name as found\n",
                        "app/same.py": "found = 'same'\n", "app/gone.py": "found = 'gone'\n",
                        "app/sub/__init__.py": "found = 'old sub'\n", "app/sub/leaf.py": "found = 'old leaf'\n"}, "old")
    new = commit(repo, {"app/words.py": "new_name = 'new'\n", "app/late.py": "from app.words import new_name as found\n",
                        "app/gone.py": None, "app/added.py": "found = 'added'\n",
                        "app/sub/__init__.py": "found = 'new sub'\n", "app/sub/leaf.py": "found = 'new leaf'\n"}, "new")
    return repo, old, new


@pytest.fixture
def checkout(versions, tmp_path):
    """A linked worktree of its own for each test, on the old version and on no branch."""
    (repo, old, new), live = versions, tmp_path / "live"
    git(repo, "worktree", "add", "-q", "--detach", str(live), old)
    for file in live.rglob("*.py"):              # written well before the program begins, as a checkout at rest is
        os.utime(file, (1_700_000_000, 1_700_000_000))
    return live, new


def run(live, move, ask, before=""):
    """The program loads app.words, the checkout moves, and then it loads what `ask` names."""
    code = (f"{before}\nimport app, app.words, subprocess, sys\n"
            f"subprocess.run(['git', '-C', {str(live)!r}, 'checkout', '-q', '--detach', {move!r}], check=True)\n{ask}\n")
    return subprocess.run([sys.executable, "-c", code], cwd=live, env=ENV, capture_output=True, text=True, timeout=60, check=False)


def test_a_late_module_comes_from_the_version_the_program_began_with(checkout):
    live, new = checkout
    r = run(live, new, "import app.late, app.gone, app.same\nfrom app.sub import leaf\nimport app.sub\n"
                       "print(app.late.found, app.gone.found, app.same.found, app.sub.found, leaf.found, app.late.__file__)")
    assert r.stdout.split() == ["old", "gone", "same", "old", "sub", "old", "leaf", str(live / "app/late.py")], r.stderr


def test_without_it_the_same_program_fails(checkout):
    live, new = checkout
    r = run(live, new, "import app.late", before="from claude_ops import one_version\none_version.keep = lambda *a: []")
    assert "cannot import name 'new_name'" in r.stderr


def test_the_next_run_has_the_new_version(checkout):
    live, new = checkout
    assert run(live, new, "import app.late").returncode == 0
    r = run(live, new, "import app.late, app.added; print(app.late.found, app.added.found)")
    assert r.stdout.split() == ["new", "added"], r.stderr


def test_a_kept_module_leaves_no_compiled_copy_for_the_next_run(checkout):
    live, new = checkout
    run(live, new, "import app.late")
    assert not list((live / "app" / "__pycache__").glob("late.*"))


def test_an_edit_on_a_branch_is_loaded(checkout):
    live, new = checkout
    git(live, "checkout", "-q", "-b", "work")
    r = run(live, new, "import app.same; print(app.KEPT)")
    assert r.stdout.split() == ["[]"], r.stderr


def test_a_file_that_did_not_change_starts_no_git(checkout):
    live, _ = checkout
    r = subprocess.run([sys.executable, "-c", "import app, subprocess\nsubprocess.run = None\nimport app.same, app.sub.leaf\nprint(app.KEPT)"],
                       cwd=live, env=ENV, capture_output=True, text=True, timeout=60, check=False)
    assert r.stdout.split() == ["['app']"], r.stderr


def test_a_missing_module_stays_missing(checkout):
    live, new = checkout
    r = run(live, new, "import app.nowhere")
    assert "ModuleNotFoundError: No module named 'app.nowhere'" in r.stderr


def test_a_git_that_gives_no_text_is_said_in_one_line_and_the_new_file_is_loaded(checkout):
    live, new = checkout
    r = run(live, new, "import app.added\n"                       # on the disk now, and in no commit the program began with
                       "def gone(*a, **kw):\n    raise FileNotFoundError('git')\nsubprocess.run = gone\n"
                       "from app.sub import leaf\nprint(app.added.found, leaf.found)")
    lines = r.stderr.splitlines()
    assert r.stdout == "added new leaf\n" and len(lines) == 3, r.stderr       # app.added, app.sub and app.sub.leaf
    assert "app.added was written after this program began" in lines[0] and "app/added.py" in lines[0]
    assert "app.sub.leaf was written after this program began" in lines[2] and "FileNotFoundError" in lines[2]


def test_a_module_that_git_gave_is_loaded_without_a_word(checkout):
    live, new = checkout
    r = run(live, new, "import app.late, app.gone, app.same\nfrom app.sub import leaf")
    assert (r.returncode, r.stderr) == (0, "")
