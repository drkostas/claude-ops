"""A program that keeps the version it began with, run against a real checkout that moves while it runs."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
ENV = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "PYTHONPATH": str(SRC),
       "PYTHONDONTWRITEBYTECODE": "1",   # a compiled copy is taken for two versions of one size, written in one second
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


def write_new_files(live, new):
    """The first half of a move: the files are new, and the commit is the old one still."""
    for name in ("app/words.py", "app/late.py"):
        (live / name).write_text(git(live, "show", f"{new}:{name}") + "\n")


def start(live, ask):
    return subprocess.run([sys.executable, "-c", f"import app, {ask}"], cwd=live, env=ENV, capture_output=True, text=True,
                          timeout=60, check=False)


def test_a_program_that_starts_in_the_middle_of_a_move_has_the_old_version_whole(checkout):
    live, new = checkout
    lock = Path(git(live, "rev-parse", "--path-format=absolute", "--git-path", "index.lock"))
    lock.touch()                                                  # git takes it before it writes a file
    write_new_files(live, new)
    r = start(live, "app.words; print(app.words.old_name)")
    assert (r.stdout, r.stderr) == ("old\n", "")
    lock.unlink()                                                 # the same files with no move under way are what stands there
    r = start(live, "app.words; print(app.words.new_name)")
    assert (r.stdout, r.stderr) == ("new\n", "")


def test_a_lock_that_a_dead_git_left_says_nothing(checkout):
    live, new = checkout
    lock = Path(git(live, "rev-parse", "--path-format=absolute", "--git-path", "index.lock"))
    lock.touch()
    os.utime(lock, (1_700_000_000, 1_700_000_000))
    write_new_files(live, new)
    r = start(live, "app.words; print(app.words.new_name)")
    assert (r.stdout, r.stderr) == ("new\n", "")


def test_the_hook_chain_keeps_every_step_at_the_version_it_began_with(tmp_path):
    """A step moves the checkout, as a deployment does while the chain runs, and the next step needs a name of the old one."""
    live = tmp_path / "live"
    shutil.copytree(SRC, live / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    git(live, "init", "-q", "-b", "main")
    hooks = "src/claude_ops/hooks"
    first = ("import json, subprocess\nfrom . import zz_words\n\n\ndef main():\n"
             f"    subprocess.run(['git', '-C', {str(live)!r}, 'checkout', '-q', '--detach', 'main'], check=True)\n    return 0\n")
    second = "import sys\nfrom .zz_words import {0}\n\n\ndef main():\n    print('Blocked: {0}', file=sys.stderr)\n    return 2\n"
    old = commit(live, {f"{hooks}/zz_words.py": "old_name = 1\n", f"{hooks}/zz_first.py": first,
                        f"{hooks}/zz_second.py": second.format("old_name")}, "old")
    commit(live, {f"{hooks}/zz_words.py": "new_name = 1\n", f"{hooks}/zz_second.py": second.format("new_name")}, "new")
    git(live, "checkout", "-q", "--detach", old)
    (tmp_path / "chain.json").write_text(json.dumps({"steps": [{"module": "claude_ops.hooks.zz_first"},
                                                               {"module": "claude_ops.hooks.zz_second"}]}))

    def call():
        return subprocess.run([sys.executable, "-m", "claude_ops.hooks.chain", "--config", str(tmp_path / "chain.json"),
                               "--state", str(tmp_path / "state")], input='{"tool_name": "Bash", "tool_input": {}}', cwd=tmp_path,
                              env={**ENV, "PYTHONPATH": str(live / "src")}, capture_output=True, text=True, timeout=60, check=False)
    during, after = call(), call()
    assert (during.returncode, during.stderr.strip()) == (2, "Blocked: old_name")
    assert (after.returncode, after.stderr.strip()) == (2, "Blocked: new_name")


def test_a_slow_git_gets_its_seconds_once_for_all_files_together(checkout):
    live, new = checkout
    r = run(live, new, "import time\nasked = []\n"
                       "def slow(*a, timeout, **kw):\n    asked.append(timeout)\n    time.sleep(0.2)\n"
                       "    raise subprocess.TimeoutExpired(a, timeout)\nsubprocess.run = slow\n"
                       "sys.meta_path[0].git_s = 0.1\n"
                       "import app.late\nfrom app.sub import leaf\nprint(asked, leaf.found)")
    assert r.stdout == "[0.1] new leaf\n", r.stderr              # the first file took all of it, and the others are the new ones
    assert "TimeoutExpired" in r.stderr and "git had no time left" in r.stderr
