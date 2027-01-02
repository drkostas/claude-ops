"""The flows that ask for a proof younger than the change."""
import json

import pytest

from claude_ops.hooks import flows, proof_flows

IMAGE = [{"type": "image"}]


def edit(path):
    return ("Edit", {"file_path": path}, "ok", False)


def sh(command, out="", error=False):
    return ("Bash", {"command": command}, out, error)


def read(path):
    return ("Read", {"file_path": path}, IMAGE, False)


def write(tmp_path, calls, said=None):
    rows = [{"type": "user", "uuid": "p", "timestamp": "2026-01-01T10:00:00Z", "message": {"content": "go"}}]
    for n, (name, tool_input, out, error) in enumerate(calls):
        at = f"2026-01-01T10:{n + 1:02d}:00Z"
        rows.append({"type": "assistant", "uuid": f"a{n}", "timestamp": at, "cwd": "/work/app",
                     "message": {"content": [{"type": "tool_use", "id": f"t{n}", "name": name, "input": tool_input}]}})
        rows.append({"type": "user", "uuid": f"r{n}", "timestamp": at, "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{n}", "content": out, "is_error": error}]}})
    if said:
        rows.append({"type": "assistant", "uuid": "last", "timestamp": "2026-01-01T11:00:00Z",
                     "message": {"content": [{"type": "text", "text": said}]}})
    path = tmp_path / "conversation.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(path)


def ask(flow, path, command="git commit -m x", event="PreToolUse"):
    payload = {"hook_event_name": event, "transcript_path": path, "cwd": "/work/app",
               "tool_name": "Bash" if event == "PreToolUse" else "",
               "tool_input": {"command": command} if event == "PreToolUse" else {}}
    got = flow(flows.Call(payload))
    return "held" if isinstance(got, flows.Hold) else "passed" if isinstance(got, flows.Pass) else "none"


CODE, PAGE = "/work/app/a.py", "/work/app/page.tsx"
RED, GREEN = sh("pytest -q", "1 failed, 3 passed in 0.2s", True), sh("pytest -q", "4 passed in 0.2s")

TESTS = [
    ("held", [edit(CODE), RED]),
    ("held", [edit(CODE), sh("python3 -m pytest | tail -3", "2 failed, 1 passed in 1.0s")]),
    ("held", [edit(CODE), sh("npm test", "Tests:       1 failed, 2 total", True)]),
    ("passed", [edit(CODE), RED, GREEN]),
    ("held", [sh("sed -i '' s/a/b/ /work/app/a.py && pytest -q", "1 failed in 0.2s", True)]),
    ("held", [edit(CODE), sh("python3 tests/a_test.py", "1 failed, 3 passed", True)]),
    ("passed", [edit(CODE), RED, sh("python3 tests/a_test.py", "12 passed")]),
    ("passed", [edit(CODE), sh("ruff check --fix . ; pytest -q", "Found 3 errors (3 fixed, 0 remaining).\n4 passed in 0.2s")]),
    ("none", [edit(CODE), GREEN, sh("cat /other/log", "=== 1 failed, 3 passed in 0.2s ===")]),
    ("passed", [RED, edit(CODE)]),
    ("passed", [edit(CODE), sh("pytest -q; grep x y", "4 passed in 0.2s", True)]),
    ("passed", [RED, sh("python3 - <<'E'\nopen('/work/app/a.py','w').write('x')\nE")]),
    ("passed", [edit(CODE), sh("grep -c '1 failed' notes", "1 failed")]),
    ("none", [sh("grep -c '1 failed' notes", "1 failed")]),
    ("held", [edit(CODE), RED, edit("/work/app/notes.md")]),
    # every closing line counts, each for its own run
    ("held", [edit(CODE), sh("pytest -q a; pytest -q b", "1 failed in 0.2s\n4 passed in 0.2s")]),
    ("held", [edit(CODE), sh("cd a; pytest -q; cd ../b; pytest -q", "1 failed in 0.2s\n4 passed in 0.2s")]),
    ("passed", [edit(CODE), sh("pytest -q a; pytest -q b", "3 passed in 0.2s\n4 passed in 0.2s")]),
    ("passed", [edit(CODE), sh("pytest -q; sed -i '' s/a/b/ a.py; pytest -q", "1 failed in 0.2s\n4 passed in 0.2s")]),
    ("held", [edit(CODE), sh("pytest -q; sed -i '' s/a/b/ a.py; pytest -q", "4 passed in 0.2s\n1 failed in 0.2s")]),
    ("none", [edit(CODE), sh("pytest -q; sed -i '' s/a/b/ a.py; pytest -q | wc -l", "1 failed in 0.2s\n3")]),
    # a newer run that nobody can read decides nothing, and neither does the older one
    ("none", [edit(CODE), GREEN, sh("docker exec app pytest", "1 failed in 0.2s", True)]),
    ("none", [edit(CODE), GREEN, sh("make check", "make: *** [check] Error 1", True)]),
    ("none", [edit(CODE), RED, sh("make check", "ok")]),
    ("none", [edit(CODE), GREEN, sh("pytest -q > /tmp/log")]),
    ("held", [edit(CODE), GREEN, sh("python3 -W ignore tests/a_test.py", "1 failed, 3 passed", True)]),
    ("held", [edit(CODE), RED, sh("docker exec app pytest", "1 failed in 0.2s", True)]),
    ("held", [edit(CODE), RED, sh("docker ps"), sh("make build"), sh("pytest --version", "pytest 8")]),
    # only the name of the target or the script tells of tests
    *[("held", [edit(CODE), RED, sh(c, "ok")]) for c in (
        "yarn add test-utils", "npm install ci-info", "npm view tests", "make test-data", "npm ci", "make -C tests build",
        "npm run build -- check")],
    *[("none", [edit(CODE), RED, sh(c, "ok")]) for c in (
        "make test-unit", "make -C app check", "npm run check:all", "npm --prefix web run verify", "yarn ci",
        "yarn workspace web check", "pnpm --filter web check")],
]
# a passing check whose name holds the words of failure, and a file name behind `--`
TESTS += [
    ("passed", [edit(CODE), sh("pytest -q", "4 passed in 0.2s"),
                sh("python3 tests/a_test.py", "ok    a run with 1 failed is held\nPASS  FAIL lines: 2 errors are read\n12 passed")]),
    ("passed", [edit(CODE), sh("./run_tests.sh | tail -4", "ok    1 failed is reported\n  ✓ shows 3 errors\ntest_x (m.T.test_x) ... ok")]),
    ("passed", [edit(CODE), sh("grep FAILED -- tests/a_test.py", "FAILED to sync the calendar")]),
    ("passed", [edit(CODE), sh("diff -- a_test.py b_test.py", "FAILED to start", True)]),
    ("held", [edit(CODE), sh("heavy.sh -- ./run_tests.sh | tail -1", "FAILED (failures=1)")]),
    ("held", [edit(CODE), sh("./run_tests.sh | tail -2", "ok    first check\nFAIL  second check")]),
    ("held", [edit(CODE), sh("./run_tests.sh | tail -1", "PASS 10, 2 failed")]),
    ("held", [edit(CODE), sh("./run_tests.sh | tail -1", "ok: 10 passed, 1 failed")]),
    ("held", [edit(CODE), sh("pytest -q -k one", "1 failed, 9 deselected in 0.2s", True)]),
]

# a run on a change that the same line takes back is no run of what stays
PROBES = [
    "sed -i '' s/a/b/ a.py && pytest -q; git checkout -- a.py",
    "sed -i '' s/a/b/ a.py; pytest -q | tail -3; git restore a.py",
    "git checkout HEAD~1 -- a.py && pytest -q; git checkout HEAD -- a.py",
    "cp a.py /tmp/a.bak && python3 /tmp/break.py && pytest -q; cp /tmp/a.bak a.py",
    "cp a.py a.py.orig; sed -i '' s/a/b/ a.py; pytest -q; mv a.py.orig a.py",
    "mv a.py /tmp/a.bak; pytest -q; mv /tmp/a.bak a.py",
    "git stash -q && pytest -q; git stash pop",
]
# the change stays, or only a part of it is taken back, or the take-back is not reached after a failure
NO_PROBES = [
    "sed -i '' s/a/b/ a.py && pytest -q",
    "pytest -q; git checkout -- a.py",
    "sed -i '' s/a/b/ a.py && pytest -q && git checkout -- a.py",
    "sed -i '' s/a/b/ a.py; sed -i '' s/a/b/ test_a.py; pytest -q; git checkout -- test_a.py",
    "set -e; sed -i '' s/a/b/ a.py; pytest -q; git checkout -- a.py",
    "sed -i '' s/a/b/ a.py; pytest -q; git checkout HEAD~1 -- a.py",
    "sed -i '' s/a/b/ a.py; git checkout -- a.py; pytest -q",
    "cp a.py b.py; sed -i '' s/a/b/ b.py; pytest -q; cp b.py a.py",
    "git stash --keep-index && pytest -q; git stash pop",
]
TESTS += [("passed", [edit(CODE), GREEN, sh(c, "1 failed in 0.2s")]) for c in PROBES]
TESTS += [("held", [edit(CODE), GREEN, sh(c, "1 failed in 0.2s")]) for c in NO_PROBES]
TESTS += [
    # the older red run is still the last one of what stays
    ("held", [edit(CODE), RED, sh(PROBES[0], "4 passed in 0.2s")]),
    # the run after the take-back counts by its own closing line
    ("passed", [edit(CODE), sh(PROBES[0] + "; pytest -q", "1 failed in 0.2s\n4 passed in 0.2s")]),
    ("held", [edit(CODE), sh(PROBES[0] + "; pytest -q", "1 failed in 0.2s\n1 failed in 0.2s")]),
]

SEEN = [
    ("held", [edit(PAGE)]),
    ("held", [edit(PAGE), sh("screencapture /tmp/a.png")]),
    ("held", [read("/tmp/old.png"), edit("/work/app/a.css")]),
    ("passed", [edit(PAGE), sh("screencapture /tmp/a.png"), read("/tmp/a.png")]),
    ("passed", [edit(PAGE), ("mcp__browser__take_screenshot", {}, IMAGE, False)]),
    ("none", [edit(CODE)]),
]


@pytest.mark.parametrize("want,calls", TESTS)
def test_tests_before_commit(tmp_path, want, calls):
    assert ask(proof_flows.tests_before_commit, write(tmp_path, calls)) == want


@pytest.mark.parametrize("want, command, out", [
    ("held", "cd {app} && pytest -q a && cd sub && pytest -q", "1 failed in 0.2s"),
    ("none", "cd {app} && pytest -q a && cd ../other && pytest -q", "1 failed in 0.2s"),
    ("none", "cd {app} && pytest -q a | tail -1; cd sub && pytest -q | wc -l", "4 passed in 0.2s\n3"),
])
def test_one_answer_for_runs_in_two_folders(tmp_path, want, command, out):
    """A failure counts when every folder is in the repository of the commit."""
    app = tmp_path / "app"
    (app / ".git").mkdir(parents=True)
    path = write(tmp_path, [GREEN, sh(command.format(app=app), out, "failed" in out)])
    assert ask(proof_flows.tests_before_commit, path, f"cd {app} && git commit -m x") == want


@pytest.mark.parametrize("want,calls", SEEN)
def test_picture_after_edit(tmp_path, want, calls):
    path = write(tmp_path, calls)
    assert ask(proof_flows.picture_after_edit, path) == want
    assert ask(proof_flows.picture_after_edit, path, event="Stop") == want


@pytest.mark.parametrize("command", ["git status", "git log --grep commit", "echo git commit"])
def test_other_calls_are_no_moment(tmp_path, command):
    path = write(tmp_path, [edit(CODE), RED])
    assert ask(proof_flows.tests_before_commit, path, command) == "none"


def test_a_missing_file_is_broken_and_the_frame_passes_it(tmp_path):
    config = {"log": str(tmp_path / "log"), "flows": {
        "t": {"function": "claude_ops.hooks.proof_flows:tests_before_commit", "mode": "holds"}}}
    refusals, _changes, _new = flows.judge(config, {"tool_name": "Bash", "tool_input": {"command": "git commit -m x"},
                                                    "transcript_path": str(tmp_path / "absent")})
    assert refusals == []


F3 = [
    (True, [edit(PAGE)], "The page is fixed."),
    (True, [edit("/work/app/api/items.py"), GREEN], "Done."),
    (True, [edit("/work/app/migrations/1.sql")], "The table is now live."),
    (False, [edit(CODE), ("mcp__tasks__done", {}, "ok", False)], None),
    (False, [edit(CODE), sh("python3 tests/a_test.py", "12 passed")], "Done."),
    (False, [edit(PAGE)], "Nothing is done."),
    (False, [edit(PAGE)], "None of it is finished."),
    (False, [edit("/work/app/api/items.py"), sh("curl http://127.0.0.1/items", "[]")], "Done."),
    (False, [edit(CODE), GREEN], "Done."),
    (False, [edit(PAGE)], "The page is not fixed yet."),
    (False, [edit(PAGE)], "Done, but not checked by eye."),
    (False, [], "Done."),
]


@pytest.mark.parametrize("held,calls,said", F3)
def test_done_without_proof(tmp_path, held, calls, said):
    found = proof_flows.moments(None, "s", None, write(tmp_path, calls, said))
    assert bool(found) is held
    assert all(m["flow"] == "F3" and m["key"] and m["count"] is True for m in found)


@pytest.mark.parametrize("command", ["pnpm turbo run test", "yarn nx affected --target test", "pnpm -w check", "make -w check"])
def test_a_rerun_through_another_runner_is_seen_as_a_possible_test(command):
    assert proof_flows._may_test(command.split())
