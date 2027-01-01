"""What a commit would record and a push would publish: calls that must be held, near misses, and a check that cannot run."""
import json
import shutil
import subprocess
import time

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
    # a line that makes the branch, the tag or the first commit it pushes
    ("push_shapes", "private", {"a.py": LINE}, f"git checkout -b feat && {COMMIT} && git push -u origin feat", "held"),
    ("push_shapes", "private", {"a.py": "ok"}, f"git checkout -b feat && {COMMIT} && git push -u origin feat", "passed"),
    ("push_shapes", "private", {"a.py": LINE}, f'{COMMIT} && git push origin "$(git branch --show-current)"', "held"),
    ("push_shapes", "private", {"a.py": LINE}, f"{COMMIT} && git tag v1 && git push origin tag v1", "held"),
    ("push_shapes", "private", {"a.py": LINE}, f"{COMMIT} && bash -c 'git push'", "held"),
    ("push_shapes", "private", {"a.py": LINE}, f"git push && {COMMIT}", "passed"),
    # what an add sweeps
    ("repo_files", "public", {"notes.md": "x", "first.py": "2"}, "git add -u && git commit -m x", "passed"),
    ("repo_files", "public", {"notes.md": "x", "src/a.py": "2"}, "git add -A src && git commit -m x", "passed"),
    ("repo_files", "public", {"src/notes.md": "x"}, "git add -A src && git commit -m x", "held"),
    ("repo_files", "public", {"notes.md": "x"}, "git stage -A && git commit -m x", "held"),
    ("push_shapes", "private", {"a.py": LINE, "first.py": "2"}, f"git add -u && git commit -m x && {PUSH}", "passed"),
    ("push_shapes", "private", {"a.py": LINE, "src/b.py": "2"}, f"git add -A src && git commit -m x && {PUSH}", "passed"),
    # what is taken out again before the commit
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git add -A && git restore --staged CLAUDE.md && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git add -A && git reset -q CLAUDE.md && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git add -A && git reset HEAD -- CLAUDE.md && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git add -A && git rm --cached CLAUDE.md && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "rm CLAUDE.md && git add -A && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x", "b.md": "x"}, "git add -A && git reset -q b.md && git commit -m x", "held"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git reset -q CLAUDE.md && git add -A && git commit -m x", "held"),
    ("repo_files", "public", {"RELEASE_NOTES.md": "x"}, COMMIT, "passed"),
    # the shell's own patterns, and names it alone knows
    ("repo_files", "public", {"docs/CLAUDE.md": "x"}, "git add * && git commit -m x", "held"),
    ("repo_files", "public", {"src/docs/CLAUDE.md": "x"}, "git add src/* && git commit -m x", "held"),
    ("repo_files", "public", {"README.md": "x", "docs/CLAUDE.md": "x"}, "git add *.md && git commit -m x", "passed"),
    ("repo_files", "public", {".claude/a.md": "x", "b.py": "x"}, "git add ** && git commit -m x", "passed"),
    ("repo_files", "public", {"docs/CLAUDE.md": "x"}, "git add ** && git commit -m x", "held"),
    ("repo_files", "public", {"docs/CLAUDE.md": "x"}, "git add -A && git reset -q '*.md' && git commit -m x", "passed"),
    ("repo_files", "public", {"docs/CLAUDE.md": "x"}, "git add -A && git restore --staged '*.md' && git commit -m x", "passed"),
    ("repo_files", "public", {"docs/CLAUDE.md": "x"}, "git add -A && git rm --cached '*.md' && git commit -m x", "passed"),
    ("repo_files", "public", {"docs/CLAUDE.md": "x", "b.md": "x"}, "git add -A && git reset -q *.md && git commit -m x", "held"),
    ("repo_files", "public", {"docs/CLAUDE.md": "x"}, "git add '*.md' && git commit -m x", "held"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, 'git add -A && git reset -q "$F" && git commit -m x', "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git add -A && git reset -q ~/no-such-file.md && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "F=CLAUDE.md; git add -A && git reset -q $F && git commit -m x", "passed"),
    ("repo_files", "public", {"CLAUDE.md": "x"}, "git add -A && git reset -q && git commit -m x", "passed"),
    ("repo_files", "public", {"notes.md": "x"}, "mv notes.md guide.md && git add -A && git commit -m x", "passed"),
    ("workflow_files", "private", {W: SELF + MATRIX.replace(", '3.13'", "")}, COMMIT, "passed"),
    ("workflow_files", "public", {W: "\ufeff" + SELF}, COMMIT, "held"),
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
        for old in tmp_path.glob("log*.jsonl"):
            old.unlink()
        spec = {"function": f"{cf.__name__}:{flow}", "mode": "holds", "seconds": 30, "settings": settings, **more}
        said = flows.judge({"log": str(tmp_path / "log.jsonl"), "total_seconds": 60, "flows": {"f": spec}},
                           {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)})
        lines = [json.loads(f.read_text()) for f in tmp_path.glob("log*.jsonl")]       # one file for each day
        return (lines[0]["result"] if lines else "none"), said[0]
    return run


def make(tmp_path, name, files):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", f"https://github.com/jane/{name}.git")
    write(repo, {"first.py": "1"})
    git(repo, "add", "."), git(repo, "commit", "-q", "-m", "first")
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
    git(repo, "add", "."), git(repo, "commit", "-qm", "merge")
    write(repo, {"CLAUDE.md": "again"})
    assert judge("repo_files", repo, "git commit -am tracked")[0] == "passed"
    git(repo, "rm", "-qf", "CLAUDE.md")
    assert judge("repo_files", repo, "git commit -m gone")[0] == "passed"


def test_a_commit_that_the_line_replaces_is_not_read(judge, tmp_path):
    repo = make(tmp_path, "public", {"a.py": LINE, "CLAUDE.md": "x"})
    git(repo, "add", "."), git(repo, "commit", "-qm", "adds")
    line = "git add -A && git commit --amend --no-edit && git push --force-with-lease"
    write(repo, {"b.py": "x"})
    assert judge("push_shapes", repo, line)[0] == judge("repo_files", repo, line)[0] == "held"
    write(repo, {"a.py": "clean\n"}), (repo / "CLAUDE.md").unlink()
    assert judge("push_shapes", repo, line)[0] == judge("repo_files", repo, line)[0] == "passed"


@pytest.mark.parametrize("step", ["git checkout other", "git switch other", "git checkout -b new other", "git reset --hard", "git reset --soft HEAD~1",
                                  "git reset HEAD~1", "git checkout other first.py", "git checkout -- first.py", "git checkout $B",
                                  "git restore --source=other first.py", "git restore first.py", "git stash"])
def test_after_a_step_that_is_not_followed_exactly_nothing_is_guessed(judge, tmp_path, step):
    repo = make(tmp_path, "public", {"a.py": "1"})
    git(repo, "branch", "other"), git(repo, "add", "."), git(repo, "commit", "-qm", "second")
    write(repo, {"CLAUDE.md": LINE})
    for flow, command in (("repo_files", COMMIT), ("push_shapes", f"{COMMIT} && git push")):
        assert judge(flow, repo, command)[0] == "held"
        assert judge(flow, repo, f"{step} && {command}")[0] == "passed"


@pytest.mark.parametrize("step", ["git checkout -b new", "git switch -c new HEAD", "git checkout same", "git pull", "git restore --staged first.py"])
def test_a_step_that_keeps_the_files_and_the_base_changes_nothing(judge, tmp_path, step):
    repo = make(tmp_path, "public", {"CLAUDE.md": "x"})
    git(repo, "branch", "same")
    assert judge("repo_files", repo, f"{step} && {COMMIT}")[0] == "held"


def test_a_repository_inside_this_one_is_not_read_as_a_file(judge, tmp_path):
    repo = make(tmp_path, "private", {"a.py": LINE})
    (repo / "sub").mkdir()
    make(repo / "sub", "private", {})
    assert judge("repo_files", repo, COMMIT)[0] == "passed"
    assert judge("push_shapes", repo, f"{COMMIT} && {PUSH}")[0] == "held"


def test_the_first_commit_of_a_repository_is_read(judge, tmp_path):
    repo = make(tmp_path, "private", {"a.py": LINE, "tool.jar": "x"})
    git(repo, "update-ref", "-d", "HEAD")
    assert judge("push_shapes", repo, f"{COMMIT} && git push -u origin main")[0] == "held"
    shutil.rmtree(repo / ".git")
    assert judge("repo_files", repo, f"git init && {COMMIT}")[0] == "held"
    write(repo, {".gitignore": "*.jar"})
    assert judge("repo_files", repo, f"git init && {COMMIT}")[0] == "passed"
    assert not (repo / ".git").exists()


def test_a_commit_in_another_repository_is_not_part_of_the_push(judge, tmp_path):
    (tmp_path / "other").mkdir()
    other, repo = make(tmp_path / "other", "private", {"a.py": LINE}), make(tmp_path, "private", {})
    assert judge("push_shapes", repo, f"(cd {other} && {COMMIT}); {PUSH}")[0] == "passed"


def test_a_link_to_a_program_is_no_program(judge, tmp_path):
    repo = make(tmp_path, "private", {})
    (repo / "ls").symlink_to("/bin/ls")
    assert judge("repo_files", repo, COMMIT)[0] == "passed"


def test_a_big_binary_hides_no_line_and_output_that_is_cut_is_said(judge, tmp_path, monkeypatch):
    repo = make(tmp_path, "private", {"a.py": LINE})
    git(repo, "add", "."), git(repo, "commit", "-qm", "adds")
    monkeypatch.setattr(cf.cl, "DIFF_LIMIT", 20_000)
    write(repo, {"big.pdf": b"%PDF\0" + b"x\n" * 50_000})
    assert judge("push_shapes", repo, f"{COMMIT} && {PUSH}")[0] == "held"
    write(repo, {"big.txt": "x\n" * 50_000})
    git(repo, "add", "."), git(repo, "commit", "-qm", "big")
    assert judge("push_shapes", repo, PUSH)[0] == "broken"


def test_an_unknown_visibility_holds_when_the_settings_say_so(judge, tmp_path):
    got, said = judge("repo_files", make(tmp_path, "unknown", {"CLAUDE.md": "x"}), COMMIT, broken="holds",
                      when_broken={"tools": "Bash", "input": r"\bgit commit\b"})
    assert got in ("broken", "held") and "GitHubDidNotAnswer" in said[0]


def test_many_new_files_cost_little(tmp_path):
    repo = make(tmp_path, "private", {f"d{i % 50}/f{i}.txt": "x" for i in range(3000)})
    began = time.process_time()
    assert isinstance(cf.repo_files(flows.Call({"tool_name": "Bash", "tool_input": {"command": COMMIT}, "cwd": str(repo)})), flows.Pass)
    assert time.process_time() - began < 1


def test_another_call_starts_no_process(judge, tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("a process was started"))
    for command in ("git status", "echo commit", "git log --grep push", "rg 'git commit' && ls"):
        for flow in ("repo_files", "push_shapes", "workflow_files"):
            assert judge(flow, tmp_path, command)[0] == "none"
