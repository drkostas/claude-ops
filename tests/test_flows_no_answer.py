"""Flows that ask git, with a git that gives no answer. Each must end as broken: no answer is not "no"."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from claude_ops.hooks import flows, public_voice

GIT = shutil.which("git")
LINE = 'x = {"' + "pass" + 'word": ""}\n'
WORKFLOW = "jobs:\n  t:\n    runs-on: self-hosted\n"
COMMIT = "git add -A && git commit -m x"
CLAIM = {"claim_tool": "mcp__tracker__claim", "repositories": ["example-org/service"]}
BODY = {"repositories": ["example-org/service"], "words": ["part of"]}
COST = {"paths": ["hooks/*.py"], "words": ["before"]}
LAYER = {"repositories": "example-org/", "base": "origin/main", "files": ["*.py"], "names": "general code",
         "say": "Say where general code went."}
PR = "gh pr create -t x --body y"

#: flow, settings, call (a command, or None for an edit of a.txt), what the flow says when git answers, and a word of
#: each question to git that decides it
ASKS = [
    ("git_flows:commit_on_main", {}, "git commit -m x", "held", ["symbolic-ref", "for-each-ref", "get-url"]),
    ("git_flows:commit_on_main", {}, "git checkout a.txt && git commit -m x", "held", ["rev-parse"]),
    ("git_flows:lose_edits", {}, "git reset --hard", "held", ["diff"]),
    ("git_flows:lose_edits", {}, "git checkout a.txt", "held", ["rev-parse", "diff"]),
    ("git_flows:lose_edits", {}, "git add a.txt && git commit -m x && git reset --hard", "passed", ["diff", "--cached"]),
    ("git_flows:push_local", {"branches": ["main"]}, "git push", "held", ["symbolic-ref", "get-url"]),
    ("git_flows:push_local", {"branches": ["main"]}, "git push --all", "held", ["for-each-ref"]),
    ("git_flows:push_local", {"branches": ["main"]}, "git switch -c b && git switch - && git push", "held", ["symbolic-ref"]),
    ("pr_flows:body", BODY, PR, "held", ["get-url"]),
    ("pr_flows:body", COST, f"{PR} -R example-org/service", "held", ["get-url", "diff"]),
    ("steps_before:layer_named", LAYER, PR, "held", ["get-url", "diff"]),
    ("content_flows:repo_files", {}, COMMIT, "held", ["rev-parse", "diff", "ls-files", "MERGE_HEAD", "get-url"]),
    ("content_flows:repo_files", {}, f"git init -q sub && cd sub && {COMMIT}", "passed", ["init", "hash-object"]),
    ("content_flows:repo_files", {}, "git add -A && git commit --amend -m x", "held", ["HEAD^2", "HEAD^"]),
    ("content_flows:repo_files", {}, f"git checkout main && {COMMIT}", "held", ["main^{commit}"]),
    ("content_flows:workflow_files", {}, COMMIT, "held", ["rev-parse", "diff", "ls-files", "MERGE_HEAD", "get-url"]),
    ("content_flows:push_shapes", {"repositories": ["^example-org/"]}, f"{COMMIT} && git push", "held",
     ["rev-parse", "@{u}", "get-url", "HEAD^{commit}", "log"]),
    ("first_edit_flows:claim", CLAIM, None, "held", ["ls-files", "get-url"]),
    ("first_edit_flows:history", {}, None, "held", ["show", "log"]),
]
#: how git gives no answer
SILENT = {"takes too long": "#!/bin/sh\nexec /bin/sleep 20\n", "is killed": "#!/bin/sh\nkill -9 $$\n",
          "does not start": "#!/nowhere/sh\n"}


def git(folder, *args):
    subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def judge(tmp_path, monkeypatch):
    """A public repository on main with an edit in a.txt and new files, and the frame's word for one call in it."""
    repo = tmp_path / "repo"
    for name in ("hooks", "sub", ".github/workflows"):
        (repo / name).mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", "https://github.com/example-org/service.git")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "a")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "hooks" / "a.py").write_text("a = 1\n")
    git(repo, "add", "hooks")
    git(repo, "commit", "-q", "-m", "b")
    for name, text in {"a.txt": "b\n", "CLAUDE.md": "x\n", "b.py": LINE, ".github/workflows/ci.yml": WORKFLOW}.items():
        (repo / name).write_text(text)
    shapes = tmp_path / "shapes.json"
    shapes.write_text(json.dumps({"shapes": [{"name": "empty-key", "pattern": '"pass[w]ord":'}]}))
    (tmp_path / "talk.jsonl").write_text("")
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(tmp_path / "notes"))
    monkeypatch.setattr(public_voice, "repo_visibility", lambda slug: "PUBLIC")

    said = []

    def run(flow, settings, command, program=None, seconds=30):
        if program is not None:
            fake = tmp_path / "bin" / "git"
            fake.write_text(program)
            fake.chmod(0o755)
            monkeypatch.setenv("PATH", str(tmp_path / "bin"))
        settings = {"shapes": str(shapes), "visibility_cache": str(tmp_path / "seen.json"), **settings}
        edit = {"file_path": str(repo / "a.txt"), "old_string": "a", "new_string": "b"}
        flows.judge({"log": str(tmp_path / "log.jsonl"), "total_seconds": 60, "flows": {"f": {
            "function": f"claude_ops.hooks.{flow}", "mode": "holds", "seconds": seconds, "settings": settings}}},
            {"tool_name": "Edit" if command is None else "Bash", "tool_input": edit if command is None else {"command": command},
             "cwd": str(repo), "session_id": "s1", "transcript_path": str(tmp_path / "talk.jsonl")})
        lines = [json.loads(row)["result"] for f in tmp_path.glob("log-*.jsonl") for row in f.read_text().splitlines()]
        new = lines[len(said):]
        said.extend(new)
        return new[-1] if new else "none"
    return run


@pytest.mark.parametrize("flow, settings, command, want, words", ASKS)
def test_git_that_answers(judge, flow, settings, command, want, words):
    assert judge(flow, settings, command) == want


@pytest.mark.parametrize("how", SILENT)
@pytest.mark.parametrize("flow, settings, command, want, words", ASKS)
def test_git_that_gives_no_answer(judge, flow, settings, command, want, words, how):
    # the questions of git_flows, pr_flows and steps_before have a limit of their own, and the others end with the limit
    # of the flow
    seconds = 30 if flow.startswith(("git_flows", "pr_flows", "steps_before")) else 1
    assert judge(flow, settings, command, SILENT[how], seconds) == "broken"


@pytest.mark.parametrize("flow, settings, command, word", [(*a[:3], word) for a in ASKS for word in a[4]])
def test_one_question_without_an_answer(judge, flow, settings, command, word):
    program = f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = '{word}' ] && kill -9 $$; done\nexec '{GIT}' \"$@\"\n"
    assert judge(flow, settings, command, program) == "broken"


@pytest.mark.parametrize("command, want", [("git commit -m x", "passed"), ("git -C ../later commit -m x", "passed")])
def test_a_no_of_git_is_an_answer(judge, command, want):
    assert judge("git_flows:commit_on_main", {}, command, "#!/bin/sh\nexit 1\n") == want


def test_a_claim_without_an_answer_is_asked_for_again(judge):
    killed = f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = get-url ] && kill -9 $$; done\nexec '{GIT}' \"$@\"\n"
    assert judge("first_edit_flows:claim", CLAIM, None, killed) == "broken"
    assert judge("first_edit_flows:claim", CLAIM, None, f"#!/bin/sh\nexec '{GIT}' \"$@\"\n") == "held"


def test_a_claim_without_an_answer_is_asked_for_only_so_often(judge):
    hangs = f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = get-url ] && exec /bin/sleep 20; done\nexec '{GIT}' \"$@\"\n"
    assert [judge("first_edit_flows:claim", CLAIM, None, hangs, 1) for _ in range(4)] == ["broken", "broken", "ran", "none"]  # "ran": the first quiet run after a failed one


def test_edits_before_git_tracks_a_file_use_up_no_claim(judge, tmp_path):
    repo = tmp_path / "repo"
    git(repo, "rm", "-q", "--cached", "a.txt")
    assert [judge("first_edit_flows:claim", CLAIM, None) for _ in range(3)] == ["none"] * 3
    git(repo, "add", "a.txt")
    assert judge("first_edit_flows:claim", CLAIM, None) == "held"


#: lines that tell the answer, so that git is asked only what the answer needs, or nothing
TOLD = [
    ("git_flows:shared_identity", "git switch -c b && git config user.email a@example.org", "held"),
    ("git_flows:shared_identity", "git checkout a.txt && git config user.email a@example.org", "held"),
    ("git_flows:shared_identity", "git branch -m b c && git config user.email a@example.org", "held"),
    ("git_flows:commit_on_main", "git switch -c b && git commit -m x", "passed"),
    ("git_flows:push_local", "git branch -m b c && git push origin b", "passed"),
    ("git_flows:lose_edits", "git add a.txt && git commit -m x && git switch -c b", "none"),
]


@pytest.mark.parametrize("flow, command, want", TOLD)
def test_git_is_not_asked_what_the_line_tells(judge, tmp_path, flow, command, want):
    git(tmp_path / "repo", "worktree", "add", "-q", "-b", "work", str(tmp_path / "work"))
    (tmp_path / "work" / "a.txt").write_text("b\n")
    assert judge(flow, {}, f"cd ../work && {command}", SILENT["is killed"]) == want


def test_a_push_of_a_new_local_branch_asks_only_for_the_address(judge):
    program = f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = symbolic-ref ] && kill -9 $$; done\nexec '{GIT}' \"$@\"\n"
    assert judge("git_flows:push_local", {}, "git switch -c proof/x && git push", program) == "held"
    assert judge("git_flows:push_local", {}, "git push origin proof/x", SILENT["is killed"]) == "broken"


@pytest.mark.parametrize("flow, settings, command, want", [
    ("git_flows:commit_on_main", {}, "commit -m x", "passed"),
    ("git_flows:lose_edits", {}, "reset --hard", "passed"),
    ("content_flows:push_shapes", {"repositories": ["^example-org/"]}, "push", "none")])
def test_a_folder_nobody_may_enter_is_an_answer(judge, tmp_path, flow, settings, command, want):
    shut = tmp_path / "repo" / "sub"
    shut.chmod(0)
    try:
        if os.access(shut, os.X_OK):
            pytest.skip("this user may enter every folder")
        assert judge(flow, settings, f"git -C sub {command}") == want
    finally:
        shut.chmod(0o755)


def test_every_flow_asks_through_the_frame():
    """`flows.ended` raises when no answer came. These give a None for it, which reads as a no."""
    for file in Path(flows.__file__).parent.glob("*_flows.py"):
        text = file.read_text()
        assert not re.findall(r"^import subprocess|subprocess\.\w+\(|\bof_folder\(|github_remote\.read\(|\bcl\.Git\(|commandline\.Git\(",
                              text, re.M), file.name
