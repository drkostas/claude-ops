"""The checks that guard a commit, a push or a merge, with a git or a gh that gives no answer. Each must say that it could
not judge the call: no answer is not "no", and a real "no" stays one."""
import importlib
import io
import json
import os
import shutil
import subprocess

import pytest

from claude_ops import github_remote
from claude_ops.hooks import chain, commandline, content_flows, ending, public_voice

GIT = shutil.which("git")
#: how a program gives no answer
SILENT = {"takes too long": "#!/bin/sh\nexec /bin/sleep 20\n", "is killed": "#!/bin/sh\nkill -9 $$\n",
          "does not start": "#!/nowhere/sh\n"}
VOICE = {"terms": ["quuxcorp"], "visibility_cache": "{tmp}/vis.json"}
GATE = {"repositories": ["example-org/service"]}
MAIN = {"main": {"branches": ["main"]}}

#: hook, its settings, a call it refuses when git answers, and a word of each question to git that decides it
ASKS = [
    ("no_session_links", None, "git commit -m x", ["--cached"]),
    ("no_session_links", None, "git add n.txt && git commit -m x", ["ls-files"]),
    ("no_session_links", None, "git push", ["log"]),
    ("conflict_markers", None, "git commit -m x", ["--cached"]),
    ("conflict_markers", None, "git add c.txt", ["ls-files"]),
    ("public_voice", VOICE, "git commit -m x", ["--show-toplevel", "--cached", "get-url"]),
    ("public_voice", VOICE, "git push", ["log", "get-url"]),
    ("public_voice", VOICE, "echo quuxcorp > w.txt", ["get-url"]),
    ("public_voice", VOICE, "gh pr create -t x --body quuxcorp", ["get-url"]),
    ("merge_gate", GATE, "gh pr merge 5", ["get-url"]),
    ("merge_gate", {"approval": {**GATE, "command": ["/usr/bin/false"]}}, "gh pr merge 5 --auto", ["get-url"]),
    ("no_way_back", MAIN, "git push origin main", ["get-url", "show-ref"]),
    ("no_way_back", MAIN, "git push", ["symbolic-ref", "get-url"]),
]
ASKED = [(*a[:3], word) for a in ASKS for word in a[3]]


def git(folder, *args):
    subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def ask(tmp_path, monkeypatch, capsys):
    """A public repository with something in its index, in a commit nobody has pushed and in new files that each hook
    refuses, and what a hook answers there for one command."""
    links = importlib.import_module("claude_ops.hooks.no_session_links")
    fake = "0d0e0f10-1111-4222-8333-444455556666"
    monkeypatch.setattr(links, "_sessions", {fake})
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bad = f"{fake}\nquuxcorp\n" + "<" * 7 + " HEAD\n"
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "plain").mkdir()
    (tmp_path / "bin").mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", "https://github.com/example-org/service.git")
    git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    for name in ("pushed.txt", "staged.txt"):
        (repo / name).write_text(bad)
        git(repo, "add", name)
        if name == "pushed.txt":
            git(repo, "commit", "-q", "-m", "b")
    for name in ("n.txt", "c.txt"):
        (repo / name).write_text(bad)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr(commandline, "GIT_TIMEOUT_S", 20)

    def program(name, text):
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
        if "nowhere" in text:                   # no other program of that name may answer in its place
            monkeypatch.setenv("PATH", str(tmp_path / "bin"))
            if name != "git":
                program("git", f"#!/bin/sh\nexec '{GIT}' \"$@\"\n")

    def run(hook, settings, command, cwd="repo"):
        argv = []
        if settings is not None:
            (tmp_path / "settings.json").write_text(json.dumps(settings).replace("{tmp}", str(tmp_path)))
            argv = ["--config", str(tmp_path / "settings.json")]
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path / cwd)}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        rc = importlib.import_module(f"claude_ops.hooks.{hook}").main(argv)
        capsys.readouterr()
        return rc

    def through_the_chain(hook, settings, command):
        run(hook, settings, command)            # writes the settings
        args = ["--config", str(tmp_path / "settings.json")] if settings is not None else []
        step = {"module": f"claude_ops.hooks.{hook}", "args": args, "when_broken": {"tools": "Bash"}}
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path / "repo")}
        return chain.chain(json.dumps(payload), [step], state=str(tmp_path / "state"))

    run.program, run.chain, run.cache = program, through_the_chain, tmp_path / "vis.json"
    program("gh", "#!/bin/sh\necho PUBLIC\n")
    return run


@pytest.mark.parametrize("hook, settings, command", [a[:3] for a in ASKS])
def test_each_call_is_refused_when_git_answers(ask, hook, settings, command):
    assert ask(hook, settings, command) == 2


@pytest.mark.parametrize("how", SILENT)
@pytest.mark.parametrize("hook, settings, command", [a[:3] for a in ASKS])
def test_a_silent_git_is_said(ask, monkeypatch, hook, settings, command, how):
    ask.program("git", SILENT[how])
    monkeypatch.setattr(commandline, "GIT_TIMEOUT_S", 0.2)
    rc = ask(hook, settings, command)
    assert isinstance(rc, ending.Unjudged) and rc.why.startswith("git "), (rc, getattr(rc, "why", None))


@pytest.mark.parametrize("hook, settings, command, word", ASKED)
def test_one_question_without_an_answer_is_refused_or_said(ask, hook, settings, command, word):
    ask.program("git", f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = {word} ] && kill -9 $$; done\nexec '{GIT}' \"$@\"\n")
    rc = ask(hook, settings, command)
    assert rc == 2 or isinstance(rc, ending.Unjudged)


@pytest.mark.parametrize("hook, settings, command", [a[:3] for a in ASKS])
def test_the_chain_refuses_a_guarded_call_that_git_left_open(ask, hook, settings, command):
    ask.program("git", SILENT["is killed"])
    rc, _, err = ask.chain(hook, settings, command)
    assert rc == 2 and f"the check claude_ops.hooks.{hook} cannot run" in err and "git " in err


@pytest.mark.parametrize("hook, settings, command", [a[:3] for a in ASKS if not a[2].startswith(("echo", "gh"))])
@pytest.mark.parametrize("where", ["plain", "later"])
def test_a_folder_that_is_no_repository_or_not_there_yet_is_an_answer(ask, hook, settings, command, where):
    rc = ask(hook, settings, f"cd ../{where} && {command}")
    assert rc == 0 and not isinstance(rc, ending.Unjudged)


def test_git_in_a_folder_it_cannot_run_in_says_no(tmp_path):
    shut = tmp_path / "shut"
    shut.mkdir()
    shut.chmod(0)

    @ending.ends
    def main(folder):
        assert commandline.Git(str(folder), []).run("status") is None
        return 0
    try:
        for folder in (tmp_path / "gone", shut):
            assert os.access(shut, os.X_OK) or not isinstance(main(folder), ending.Unjudged), folder
    finally:
        shut.chmod(0o755)


def test_a_folder_without_a_github_remote_is_an_answer(ask, tmp_path):
    git(tmp_path / "repo", "remote", "set-url", "origin", "https://git.example.org/team/app.git")
    for hook, settings, command in (("merge_gate", GATE, "gh pr merge 5"), ("public_voice", VOICE, "git commit -m x")):
        rc = ask(hook, settings, command)
        assert rc == 0 and not isinstance(rc, ending.Unjudged)


NO_GITHUB = {**SILENT, "has no network": "#!/bin/sh\necho 'error connecting to api.github.com' >&2\nexit 1\n",
             "has no login": "#!/bin/sh\necho 'To get started with GitHub CLI, please run:  gh auth login' >&2\nexit 4\n",
             "says nothing": "#!/bin/sh\nexit 0\n"}


@pytest.mark.parametrize("how", NO_GITHUB)
@pytest.mark.parametrize("command", ["git commit -m x", "git push", "echo quuxcorp > w.txt", "gh pr comment 5 -R example-org/service --body quuxcorp"])
def test_a_silent_github_is_said_and_not_kept(ask, monkeypatch, command, how):
    ask.program("gh", NO_GITHUB[how])
    monkeypatch.setattr(public_voice, "GH_TIMEOUT_S", 0.3, raising=False)
    rc = ask("public_voice", VOICE, command)
    assert isinstance(rc, ending.Unjudged) and "the repository is public" in rc.why
    assert not ask.cache.exists()
    ask.program("gh", "#!/bin/sh\necho PUBLIC\n")
    monkeypatch.setattr(public_voice, "GH_TIMEOUT_S", 20, raising=False)
    assert ask("public_voice", VOICE, command) == 2


@pytest.mark.parametrize("said", [
    "echo PRIVATE", "echo INTERNAL",
    "echo \"GraphQL: Could not resolve to a Repository with the name 'example-org/service'. (repository)\" >&2; exit 1"])
def test_a_no_of_github_stays_a_no(ask, said):
    ask.program("gh", f"#!/bin/sh\n{said}\n")
    rc = ask("public_voice", VOICE, "git commit -m x")
    assert rc == 0 and not isinstance(rc, ending.Unjudged)


def test_a_visibility_counts_whatever_gh_exits_with(ask):
    ask.program("gh", "#!/bin/sh\necho PUBLIC\nexit 1\n")
    assert ask("public_voice", VOICE, "git commit -m x") == 2


@pytest.mark.parametrize("how", SILENT)
def test_ask_raises_where_read_gives_a_reason(ask, tmp_path, how):
    ask.program("git", SILENT[how])
    repo = str(tmp_path / "repo")
    with pytest.raises(github_remote.NoAnswer):
        github_remote.ask(repo, timeout_s=0.2)
    found, why = github_remote.read(repo, timeout_s=0.2)
    assert found is None and "git could not read the remote origin" in why
    assert github_remote.of_folder(repo, timeout_s=0.2) is None


def test_ask_gives_a_no_like_read(tmp_path):
    assert github_remote.ask(str(tmp_path / "gone")) == github_remote.read(str(tmp_path / "gone"))
    assert github_remote.ask(str(tmp_path / "gone"))[0] is None


PERSONAL = {**VOICE, "terms": ["zorblax"], "terms_except_personal": ["quuxcorp"], "personal_repositories": ["example-org/service"]}


@pytest.mark.parametrize("command", ["git commit -m x", "git push", "echo quuxcorp > w.txt", "gh pr create -t x --body quuxcorp"])
def test_github_is_asked_only_when_its_answer_decides(ask, command):
    """A term that a personal repository may hold is fine there, public or not."""
    ask.program("gh", NO_GITHUB["has no network"])
    rc = ask("public_voice", PERSONAL, command)
    assert rc == 0 and not isinstance(rc, ending.Unjudged)
    assert isinstance(ask("public_voice", {**PERSONAL, "terms": ["quuxcorp"]}, command), ending.Unjudged)


@pytest.mark.parametrize("how", [h for h in NO_GITHUB if h != "takes too long"])
@pytest.mark.parametrize("last, judged", [("PRIVATE", True), ("PUBLIC", False)])
def test_the_last_answer_counts_when_github_is_silent_and_it_was_private(ask, how, last, judged):
    ask.program("gh", NO_GITHUB[how])
    kept = json.dumps({"example-org/service": [last, 1000.0]})
    ask.cache.write_text(kept)
    rc = ask("public_voice", VOICE, "git commit -m x")
    assert rc == 0 and isinstance(rc, ending.Unjudged) != judged
    assert ask.cache.read_text() == kept


def test_a_github_that_takes_too_long_is_said_whatever_it_said_before(ask, monkeypatch):
    ask.program("gh", NO_GITHUB["takes too long"])
    monkeypatch.setattr(public_voice, "GH_TIMEOUT_S", 0.3)
    ask.cache.write_text(json.dumps({"example-org/service": ["PRIVATE", 1000.0]}))
    assert isinstance(ask("public_voice", VOICE, "git commit -m x"), ending.Unjudged)


def test_an_old_private_does_not_stand_against_an_answer(ask):
    ask.cache.write_text(json.dumps({"example-org/service": ["PRIVATE", 1000.0]}))
    assert ask("public_voice", VOICE, "git commit -m x") == 2


@pytest.mark.parametrize("how", SILENT)
def test_a_label_in_a_repository_git_did_not_name_is_refused_or_said(ask, monkeypatch, how):
    rules = {"rules": [{"labels": ["queue:first"], "repositories": ["example-org/service"]}]}
    command = "gh pr edit 5 --add-label queue:first"
    assert ask("guarded_labels", rules, command) == 2
    ask.program("git", SILENT[how])
    monkeypatch.setattr(commandline, "GIT_TIMEOUT_S", 0.2)
    rc = ask("guarded_labels", rules, command)
    assert rc == 2 or isinstance(rc, ending.Unjudged)


@pytest.mark.parametrize("how", [h for h in NO_GITHUB if h != "takes too long"])
def test_a_flow_takes_no_old_answer_for_a_silent_github(ask, tmp_path, how):
    repo = str(tmp_path / "repo")
    commit = content_flows.Commit(content_flows.Git(repo, []), repo, "HEAD", {}, set())
    assert commit.slug == "example-org/service"
    ask.program("gh", NO_GITHUB[how])
    ask.cache.write_text(json.dumps({"example-org/service": ["PRIVATE", 1000.0]}))
    with pytest.raises(content_flows.GitHubDidNotAnswer):
        commit.public({"visibility_cache": str(ask.cache)})
