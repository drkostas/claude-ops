import stat
import subprocess

import pytest

from claude_ops import gh_token

SIGNED = "github.com:\n    user: octo\n    git_protocol: ssh\n    users:\n        octo: {}\n"


def gh(*answers, calls=None):
    """A gh that gives these (exit code, output, error output) one after the other, the last one for ever."""
    left = list(answers)

    def run(argv, **kw):
        if calls is not None:
            calls.append((argv, kw))
        a = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(a, Exception):
            raise a
        return subprocess.CompletedProcess(argv, *a)
    return run


NONE = (1, "", "no oauth token found for github.com\n")


@pytest.fixture
def env(tmp_path):
    (tmp_path / "hosts.yml").write_text(SIGNED)
    return {"GH_CONFIG_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}


def test_a_token_comes_back_at_the_first_call(env):
    calls, slept = [], []
    assert gh_token.read(env=env, run=gh((0, "gho_x\n", ""), calls=calls), sleep=slept.append) == ("gho_x", "")
    assert len(calls) == 1 and not slept
    assert calls[0][0] == ["gh", "auth", "token", "--hostname", "github.com"] and calls[0][1]["env"] is env


def test_a_keychain_that_answers_late_is_asked_again(env):
    slept = []
    assert gh_token.read(env=env, run=gh(NONE, NONE, (0, "gho_x\n", "")), sleep=slept.append) == ("gho_x", "")
    assert slept == [gh_token.WAIT_S] * 2


def test_a_signed_in_account_with_no_token_is_not_told_to_sign_in(env):
    calls = []
    token, why = gh_token.read(env=env, run=gh(NONE, calls=calls), sleep=lambda s: None)
    assert token is None and len(calls) == 3
    assert "exit 1, no oauth token found for github.com" in why and "Try again" in why
    assert "gh auth login" not in why and "octo" not in why


def test_nobody_signed_in_is_said_at_once(tmp_path):
    calls = []
    token, why = gh_token.read(env={"GH_CONFIG_DIR": str(tmp_path)}, run=gh(NONE, calls=calls), sleep=lambda s: None)
    assert token is None and len(calls) == 1 and "gh auth login" in why


def test_success_with_no_words_is_no_token(env):
    assert gh_token.read(env=env, run=gh((0, "\n", "")), tries=1)[0] is None


def test_a_failed_call_never_gives_what_it_printed(env):
    token, why = gh_token.read(env=env, run=gh((1, "gho_half", "broken")), tries=1)
    assert token is None and "gho_half" not in why and "in 1 try (" in why


@pytest.mark.parametrize("fault,words", [(subprocess.TimeoutExpired("gh", 20), "within 20 s"),
                                         (FileNotFoundError("gh"), "could not run (FileNotFoundError)")])
def test_a_gh_that_does_not_answer_says_so(env, fault, words):
    calls = []
    token, why = gh_token.read(env=env, run=gh(fault, calls=calls), sleep=lambda s: None)
    assert token is None and words in why and "gh auth login" not in why and len(calls) == 1


@pytest.mark.parametrize("text,host,expected", [
    (SIGNED, "github.com", True),
    (SIGNED, "GitHub.com", True),
    (SIGNED, "git.example.org", False),
    ("git.example.org:\n    user: octo\ngithub.com:\n    git_protocol: ssh\n", "github.com", False),   # another host's account
    ("github.com:\n    git_protocol: ssh\n    users:\n        octo: {}\n", "github.com", False),       # known, and none in use
    ("github.com:\n    user: \"\"\n", "github.com", False),
    ("github.com:\n    git_protocol: ssh\n# git.example.org\n    user: octo\n", "github.com", True),
    ("", "github.com", False),
])
def test_signed_in_reads_the_account_of_that_host(tmp_path, text, host, expected):
    (tmp_path / "hosts.yml").write_text(text)
    assert gh_token.signed_in(host, {"GH_CONFIG_DIR": str(tmp_path)}) is expected


def test_the_settings_follow_the_environment(tmp_path):
    assert gh_token.settings({"GH_CONFIG_DIR": "/a", "XDG_CONFIG_HOME": "/b"}).as_posix() == "/a/hosts.yml"
    assert gh_token.settings({"XDG_CONFIG_HOME": "/b", "HOME": "/c"}).as_posix() == "/b/gh/hosts.yml"
    assert gh_token.settings({"HOME": "/c"}).as_posix() == "/c/.config/gh/hosts.yml"
    assert gh_token.signed_in(env={"HOME": str(tmp_path)}) is False


def test_a_real_process_is_asked_with_the_given_environment(tmp_path, env):
    fake = tmp_path / "gh"
    fake.write_text("#!/bin/sh\n[ \"$4\" = github.com ] && echo \"$TOKEN_FOR_TEST\"\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    assert gh_token.read(env={**env, "PATH": f"{tmp_path}:/usr/bin:/bin", "TOKEN_FOR_TEST": "made-up"}) == ("made-up", "")
