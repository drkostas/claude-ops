import subprocess
import types

import pytest

from claude_ops import commits


@pytest.fixture
def repo(tmp_path):
    env = {**commits.clean_env(), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    (tmp_path / "f.txt").write_text("hello\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "f.txt"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "one"], check=True, env=env)
    head = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True, env=env).stdout.strip()
    blob = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD:f.txt"], capture_output=True, text=True,
                          check=True, env=env).stdout.strip()
    return tmp_path, head, blob


def test_a_commit_prefix_is_known_and_its_near_misses_are_not(repo):
    path, head, blob = repo
    got = commits.known(path, [head[:8], head.upper()[:10], blob[:10], "deadbeef12", "0d0e0f10", "HEAD", "abc"])
    # a blob, a missing prefix, a reference name and a token too short are never commits
    assert got == {head[:8], head[:10]}


def test_one_git_process_answers_for_every_token(repo):
    path, head, _ = repo
    calls = []

    def run(argv, **kw):
        calls.append(kw["input"])
        return subprocess.run(argv, **kw)
    assert commits.known(path, [head[:8], "deadbeef12", head[:12]], run=run) == {head[:8], head[:12]}
    assert len(calls) == 1 and calls[0].count("\n") == 3


def test_nothing_to_ask_runs_nothing():
    def run(*a, **k):
        raise AssertionError("git must not run")
    assert commits.known("/nowhere", ["HEAD", "", "main", "xyz12345"], run=run) == set()


def test_git_failing_answers_no(repo, tmp_path_factory):
    path, head, _ = repo
    assert commits.known(tmp_path_factory.mktemp("plain"), [head[:8]]) == set()   # not a repository
    for err in (OSError("no git"), subprocess.TimeoutExpired("git", 10)):
        def run(*a, _e=err, **k):
            raise _e
        assert commits.known(path, [head[:8]], run=run) == set()
    short = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr="")  # noqa: E731
    assert commits.known(path, [head[:8]], run=short) == set()


def test_git_variables_of_the_caller_never_reach_git(repo, monkeypatch, tmp_path_factory):
    path, head, _ = repo
    monkeypatch.setenv("GIT_DIR", str(tmp_path_factory.mktemp("elsewhere")))
    assert "GIT_DIR" not in commits.clean_env()
    assert commits.is_commit(path, head[:8]) is True


def test_env_reaches_git(repo):
    path, head, _ = repo
    seen = []

    def run(argv, **kw):
        seen.append(kw["env"])
        return subprocess.run(argv, **kw)
    commits.known(path, [head[:8]], env={"PATH": "/usr/bin:/bin", "X": "1"}, run=run)
    assert seen == [{"PATH": "/usr/bin:/bin", "X": "1"}]
