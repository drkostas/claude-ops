"""What a commit would record and a push would publish: calls that must be held, near misses, and a check that cannot run."""
import json
import subprocess

import pytest

from claude_ops.hooks import content_flows as cf
from claude_ops.hooks import flows, public_voice

WORD = "pass" + "word"
LINE = f'x = {{"{WORD}": ""}}\n'
SELF = "jobs:\n  t:\n    runs-on: [self-hosted, macOS]\n"
VAR = "jobs:\n  t:\n    runs-on: ${{ vars.RUNS_ON || 'ubuntu-latest' }}\n"
HOSTED = "jobs:\n  t:\n    runs-on: ubuntu-latest\n"
MATRIX = "    strategy:\n      matrix:\n        python-version: ['3.12', '3.13']\n"
RUN = "    steps:\n      - run: "
W = ".github/workflows/ci.yml"
COMMIT = "git add -A && git commit -m x"
PUSH = "git push origin HEAD"

#: flow, repository, files (path -> content), command, what the frame must say
CASES = [
    ("repo_files", "public", {"CLAUDE.md": "x"}, COMMIT, "held"),
    ("repo_files", "public", {".claude/skills/a/SKILL.md": "x"}, "git add .claude && git commit -m x", "held"),
    ("repo_files", "public", {"docs/release-plan.md": "x"}, "bash -c 'git add docs && git commit -m x'", "held"),
    ("repo_files", "private", {"lib/tool.jar": "x"}, COMMIT, "held"),
    ("repo_files", "private", {"logo.png": b"\x7fELF\x02"}, COMMIT, "held"),
    ("repo_files", "private", {"CLAUDE.md": "x", "notes.md": "x"}, COMMIT, "passed"),
    ("repo_files", "public", {"docs/planning.md": "x", "CLAUDE.md.txt": "x", "src/jar.py": "x"}, COMMIT, "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x", "a.py": "x"}, "git add a.py && git commit -m 'CLAUDE.md'", "passed"),
    ("repo_files", "agent-tools", {"CLAUDE.md": "x"}, COMMIT, "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "echo 'git commit'", "none"),
    ("repo_files", "unknown", {"CLAUDE.md": "x"}, COMMIT, "broken"),
    ("workflow_files", "public", {W: SELF}, COMMIT, "held"),
    ("workflow_files", "public", {W: "jobs:\n  t:\n    runs-on: ${{ matrix.os }}\n    strategy:\n      matrix:\n        os: [self-hosted]\n"}, COMMIT, "held"),
    ("workflow_files", "private", {W: VAR + MATRIX}, COMMIT, "held"),
    ("workflow_files", "private", {W: SELF + RUN + "taskpolicy -d throttle make\n"}, COMMIT, "held"),
    ("workflow_files", "private", {W: SELF + RUN + "nice -n 10 make\n"}, COMMIT, "passed"),
    ("workflow_files", "public", {W: HOSTED + MATRIX + RUN + "echo self-hosted\n"}, COMMIT, "passed"),
    ("workflow_files", "public", {W: VAR + MATRIX}, COMMIT, "passed"),
    ("workflow_files", "private", {W: SELF + MATRIX.replace("python", "node")}, COMMIT, "passed"),
    ("workflow_files", "public", {W: HOSTED + "    # runs-on: self-hosted\n"}, COMMIT, "passed"),
    ("workflow_files", "public", {"docs/ci.yml": SELF}, COMMIT, "none"),
    ("workflow_files", "unknown", {W: SELF}, COMMIT, "broken"),
    ("push_shapes", "private", {"a.py": LINE}, f"{COMMIT} && {PUSH}", "held"),
    ("push_shapes", "private", {"a.py": LINE.replace("x", "y")}, f"{COMMIT}; git push", "held"),
    ("push_shapes", "private", {"a.py": f'x = {{"{WORD}s": ""}}\n'}, f"{COMMIT} && {PUSH}", "passed"),
    ("push_shapes", "private", {"a.py": LINE}, PUSH, "passed"),
    ("push_shapes", "private", {"a.py": LINE}, f"{COMMIT} && git push --dry-run", "none"),
    ("push_shapes", "private", {"a.py": LINE}, "git push origin no-such-branch", "broken"),
]


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@example.org", *args], check=True, capture_output=True)


@pytest.fixture
def judge(tmp_path, monkeypatch):
    monkeypatch.setattr(public_voice, "repo_visibility",
                        lambda slug: {"public": "PUBLIC", "private": "PRIVATE", "agent-tools": "PUBLIC"}.get(slug.split("/")[1]))
    shapes = tmp_path / "shapes.json"
    shapes.write_text(json.dumps({"shapes": [{"name": "empty-key", "pattern": f'"pass[w]ord":', "fix": "build the key"}]}))
    settings = {"visibility_cache": str(tmp_path / "seen.json"), "allow": ["^jane/agent-tools:"], "shapes": str(shapes),
                "private_runners": [r"vars\.RUNS_ON"]}

    def run(flow, repo, command, **more):
        log = tmp_path / "log.jsonl"
        log.write_text("")
        spec = {"function": f"{cf.__name__}:{flow}", "mode": "holds", "seconds": 30, "settings": settings, **more}
        said = flows.judge({"log": str(log), "total_seconds": 60, "flows": {"f": spec}},
                           {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)})
        return (json.loads(log.read_text())["result"] if log.read_text() else "none"), said[0]
    return run


def make(tmp_path, name, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", f"https://github.com/jane/{name}.git")
    git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    write(repo, files)
    return repo


def write(repo, files):
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(text if isinstance(text, bytes) else text.encode())


@pytest.mark.parametrize("flow,name,files,command,want", CASES, ids=[f"{c[0]}-{i}-{c[4]}" for i, c in enumerate(CASES)])
def test_each_call(judge, tmp_path, flow, name, files, command, want):
    got, said = judge(flow, make(tmp_path, name, files), command)
    assert got == want, said
    assert bool(said) == (want == "held")


def test_every_commit_of_a_push_is_read_and_what_a_remote_has_is_not(judge, tmp_path):
    repo = make(tmp_path, "private", {"a.py": LINE})
    git(repo, "add", "."), git(repo, "commit", "-qm", "adds")
    write(repo, {"a.py": "x = 1\n"})
    git(repo, "commit", "-qam", "removes")
    got, said = judge("push_shapes", repo, PUSH)
    assert got == "held" and "a.py:1 (empty-key, build the key)" in said[0]
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert judge("push_shapes", repo, PUSH)[0] == "passed"


def test_a_removed_file_and_one_that_a_merge_brings_are_not_held(judge, tmp_path):
    repo = make(tmp_path, "public", {"CLAUDE.md": "x"})
    git(repo, "checkout", "-qb", "other"), git(repo, "add", "."), git(repo, "commit", "-qm", "x")
    git(repo, "checkout", "-q", "-")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "other")
    assert judge("repo_files", repo, "git commit -m merge")[0] == "passed"
    write(repo, {"CLAUDE.md": "changed"})
    assert judge("repo_files", repo, "git commit -am merge")[0] == "held"
    git(repo, "add", "."), git(repo, "commit", "-qm", "merge"), git(repo, "rm", "-q", "CLAUDE.md")
    assert judge("repo_files", repo, "git commit -m gone")[0] == "passed"


def test_an_unknown_visibility_holds_when_the_settings_say_so(judge, tmp_path):
    got, said = judge("repo_files", make(tmp_path, "unknown", {"CLAUDE.md": "x"}), COMMIT, broken="holds")
    assert got in ("broken", "held") and "GitHubDidNotAnswer" in said[0]


def test_another_call_starts_no_process(judge, tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("a process was started"))
    for command in ("git status", "echo commit", "git log --grep push", "rg 'git commit' && ls"):
        for flow in ("repo_files", "push_shapes", "workflow_files"):
            assert judge(flow, tmp_path, command)[0] == "none"
