"""The git flows: which command lines they hold, which near misses they let pass."""
import pytest

from claude_ops.hooks import flows, git_flows

CASES = [
    (git_flows.stage_all, "git add -A", "held"),
    (git_flows.stage_all, "git add --all && git commit -m x", "held"),
    (git_flows.stage_all, "cd sub && git add .", "held"),
    (git_flows.stage_all, "git -C /tmp/r add -- :/", "held"),
    (git_flows.stage_all, "git add -Av", "held"),
    (git_flows.stage_all, "git stage -A", "held"),
    (git_flows.stage_all, "git add ./*", "held"),
    (git_flows.stage_all, "git add ./src/a.py .gitignore", "passed"),
    (git_flows.stage_all, "git add -A docs/", "passed"),
    (git_flows.stage_all, "git add --all -- src/a.py", "passed"),
    (git_flows.stage_all, "git add --refresh .", "passed"),
    (git_flows.stage_all, "git init -q . && git add -A", "passed"),
    (git_flows.stage_all, "git init -q new && git add -A", "held"),
    (git_flows.stage_all, "git add -p .", "passed"),
    (git_flows.stage_all, "git add -u .", "passed"),
    (git_flows.stage_all, "git add -n -A", "passed"),
    (git_flows.stage_all, "echo 'git add -A'", "none"),
    (git_flows.stage_all, "git status", "none"),
    (git_flows.no_verify, "git commit --no-verify -m x", "held"),
    (git_flows.no_verify, "git commit -n -m x", "held"),
    (git_flows.no_verify, "git commit -anm x", "held"),
    (git_flows.no_verify, "git push --no-verify origin feat/a", "held"),
    (git_flows.no_verify, "git commit -m 'why --no-verify is wrong'", "passed"),
    (git_flows.no_verify, "git commit -m -n", "passed"),
    (git_flows.no_verify, "git commit -mnote", "passed"),
    (git_flows.no_verify, "git commit -uno -m x", "passed"),
    (git_flows.no_verify, "git push -n origin feat/a", "passed"),
    (git_flows.no_verify, "git log -n 3", "none"),
]


@pytest.mark.parametrize("flow, command, want", CASES)
def test_case(flow, command, want):
    call = flows.Call({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp"})
    got = flow(call)
    assert ("none" if got is None else "held" if isinstance(got, flows.Hold) else "passed") == want
