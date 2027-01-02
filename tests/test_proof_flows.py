"""The flows that ask for a proof younger than the change."""
import json
import os
import subprocess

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
def test_picture_after_edit(tmp_path, shown, want, calls):
    repo = shown
    path = changed(tmp_path, repo, calls)
    assert seen(repo, path, "git add -A && git commit -m x") == want
    assert seen(repo, path, event="Stop") == want


def git(repo, *args):
    subprocess.run(["git", "-C", repo, "-c", "user.name=a", "-c", "user.email=a@example.org", *args], check=True,
                   capture_output=True)


@pytest.fixture
def shown(repo, monkeypatch):
    monkeypatch.setattr(proof_flows, "SCRATCH", ())          # where a test's own folder is
    return repo


def changed(tmp_path, repo, calls, names=("page.tsx", "a.css", "a.py", "other.py")):
    """A real repository with those files new in it, and a conversation that names it."""
    git(repo, "init", "-q")
    for name in names:
        file = tmp_path / "app" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x\n")
    return red_run(tmp_path, repo, *calls)


def seen(repo, path, command="", event="PreToolUse"):
    payload = {"hook_event_name": event, "transcript_path": path, "cwd": repo,
               "tool_name": "Bash" if command else "", "tool_input": {"command": command} if command else {}}
    got = proof_flows.picture_after_edit(flows.Call(payload))
    return "held" if isinstance(got, flows.Hold) else "passed" if isinstance(got, flows.Pass) else "none"


@pytest.mark.parametrize("name", ["x.test.tsx", "x.spec.tsx", "tests/x.tsx", "src/__tests__/x.tsx", "test/x.css"])
def test_a_file_of_tests_is_nothing_to_see(tmp_path, shown, name):
    repo = shown
    path = changed(tmp_path, repo, [edit(f"/work/app/{name}")], [name])
    assert seen(repo, path, "git add -A && git commit -m x") == "none"
    assert seen(repo, path, event="Stop") == "none"


@pytest.mark.parametrize("want, staged, command", [
    ("passed", [], "git commit -m x"),
    ("passed", ["a.py"], "git commit -m x"),
    ("passed", [], "git add a.py && git commit -m x"),
    ("passed", ["page.tsx"], "git commit -m x a.py"),
    ("held", ["page.tsx"], "git commit -m x"),
    ("held", ["page.tsx"], "git commit -i a.py -m x"),
    ("held", [], "git add page.tsx && git commit -m x"),
    ("held", [], "git add . && git commit -m x"),
    ("held", [], "git add page.tsx && git commit -m x page.tsx"),
])
def test_a_commit_is_held_only_when_it_carries_the_file(tmp_path, shown, want, staged, command):
    repo = shown
    path = changed(tmp_path, repo, [edit("/work/app/page.tsx")])
    if staged:
        git(repo, "add", *staged)
    assert seen(repo, path, command) == want


@pytest.mark.parametrize("want, command", [("held", "git commit -am x"), ("passed", "git commit -m x"),
                                           ("passed", "git add a.py && git commit -m x")])
def test_a_commit_of_all_takes_the_changed_tracked_files(tmp_path, shown, want, command):
    repo = shown
    path = changed(tmp_path, repo, [edit("/work/app/page.tsx")])
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "first")
    (tmp_path / "app" / "page.tsx").write_text("y\n")
    assert seen(repo, path, command) == want


def test_an_older_change_that_the_commit_carries_still_holds(tmp_path, shown):
    repo = shown
    path = changed(tmp_path, repo, [edit("/work/app/page.tsx"), edit("/work/app/a.css")])
    git(repo, "add", "page.tsx")
    got = proof_flows.picture_after_edit(flows.Call({"transcript_path": path, "cwd": repo, "tool_name": "Bash",
                                                     "tool_input": {"command": "git commit -m x"}}))
    assert isinstance(got, flows.Hold) and got.say.startswith("page.tsx")


def test_a_git_without_an_answer_is_broken(tmp_path, shown, monkeypatch):
    repo = shown
    path = changed(tmp_path, repo, [edit("/work/app/page.tsx")])

    def late(argv, **how):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(flows, "ended", late)
    with pytest.raises(subprocess.TimeoutExpired):
        seen(repo, path, "git commit -m x")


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
    # a run of the changed script, what CI said, a release, and words that say the checks have not answered
    (False, [edit("/work/tools/fix.py"), sh("cd /work/tools && python3 fix.py", "ok")], "Done."),
    (False, [edit("/work/tools/poll.sh"), sh("bash -n poll.sh && bash /work/tools/poll.sh", "")], "Done."),
    (True, [edit("/work/tools/poll.sh"), sh("bash -n /work/tools/poll.sh", "")], "Done."),
    (True, [edit("/work/tools/fix.py"), sh("grep -n x fix.py", "x")], "Done."),
    (True, [edit("/work/tools/fix.py"), sh("python3 prefix.py; python3 fix.py.bak", "ok")], "Done."),
    (False, [edit(CODE), sh("gh pr checks 5 --watch", "all passed")], "Done."),
    (False, [edit(CODE), sh("cd x && ./ship.sh 5", "merged")], "It is live."),
    (True, [edit(PAGE), sh("gh pr checks 5", "all passed")], "Done."),
    (True, [edit(CODE), sh("echo gh pr checks", "gh pr checks")], "Done."),
    (False, [edit(CODE)], "It is fixed and the full tests are running now."),
    (False, [edit(CODE)], "I fixed that and queued the tests again."),
    (True, [edit(CODE)], "Done. The service is running."),
    (True, [edit(CODE)], "Done. The tests passed and the service is running."),
    # a command that only names the script or the check runs nothing
    (True, [edit("/work/tools/fix.py"), sh("echo python3 fix.py", "python3 fix.py")], "Done."),
    (True, [edit("/work/tools/fix.py"), sh("git commit -m 'run bash fix.py'", "")], "Done."),
    (True, [edit("/work/tools/fix.py"), sh("cat > u.txt <<E\npython3 fix.py\ngh pr checks\nE", "")], "Done."),
    (True, [edit("/work/tools/fix.sh"), sh("bash -nv fix.sh && node --check fix.sh", "")], "Done."),
    (True, [edit(CODE), sh("grep -E 'x|gh pr checks' notes", "")], "Done."),
    (True, [edit(CODE), sh('echo "a; gh pr checks 5"', "")], "Done."),
    (False, [edit("/work/tools/fix.py"), sh("A=1 timeout 60 python3 -u tools/fix.py | tail -1", "")], "Done."),
    (False, [edit("/work/tools/fix.sh"), sh("./fix.sh --now", "")], "Done."),
]


def test_a_file_outside_any_repository_needs_no_proof(tmp_path):
    loose, inside = tmp_path / "loose", tmp_path / "repo"
    loose.mkdir()
    (inside / ".git").mkdir(parents=True)
    # the folder of temporary files is never counted, so look at these as if they stood elsewhere
    real = proof_flows.SCRATCH
    proof_flows.SCRATCH = ("/nowhere/",)
    try:
        for folder, held in ((loose, False), (inside, True)):
            found = proof_flows.moments(None, "s", None, write(tmp_path, [edit(str(folder / "a.py"))], "Done."))
            assert bool(found) is held, folder
    finally:
        proof_flows.SCRATCH = real


@pytest.mark.parametrize("held,calls,said", F3)
def test_done_without_proof(tmp_path, held, calls, said):
    found = proof_flows.moments(None, "s", None, write(tmp_path, calls, said))
    assert bool(found) is held
    assert all(m["flow"] == "F3" and m["key"] and m["count"] is True for m in found)


@pytest.mark.parametrize("command", ["pnpm turbo run test", "yarn nx affected --target test", "pnpm -w check", "make -w check"])
def test_a_rerun_through_another_runner_is_seen_as_a_possible_test(command):
    assert proof_flows._may_test(command.split())


# --- tests that do not decide the commit ----------------------------------------------------------------------------

LOOSE = [
    'source .venv/bin/activate; pytest -q | tail -3 && git commit -m x',
    'set -e; . .venv/bin/activate; pytest -q | tail -3; git commit -m x',
    'pytest -q; rc=$?; (exit $rc); git commit -m x',
    'pytest -q; rc=$?; false && exit $rc; git commit -m x',
    'pytest -q; rc=$?; if [ $rc -ne 0 ]; then git commit -m x; fi',
    'pytest -q; rc=$?; [ $rc != 0 ] && git commit -m x',
    'pytest -q; rc=$?; [ $rc = 0 ] && exit 1; git commit -m x',
    'pytest -q; rc=$?; [ $rc -ne 0 ] || exit 1; git commit -m x',
    "pytest -q | tail -3 && git commit -m x",
    "pytest -q | tail -3; git commit -m x",
    "pytest -q; git commit -m x",
    "pytest -q || true; git commit -m x",
    "pytest -q || echo red && git commit -m x",
    "pytest -q || true && git commit -m x",
    "pytest -q > /tmp/log; git commit -m x",
    "pytest -q > /tmp/log\ngit commit -m x",
    "pytest -q & git commit -m x",
    "pytest -q && echo ok; git commit -m x",
    "pytest -q && cd .; git commit -m x",
    "! pytest -q && git commit -m x",
    "(pytest -q); git commit -m x",
    "(pytest -q || exit 1); git commit -m x",
    "set -e; pytest -q | tail -3; git commit -m x",
    "set -e; pytest -q && echo ok; git commit -m x",
    "set -o pipefail; pytest -q | tail -3; git commit -m x",
    "set -e; set +e; pytest -q; git commit -m x",
    "pytest -q; echo $?; git commit -m x",
    "pytest -q; rc=$?; echo $rc; git commit -m x",
    "pytest -q | tail -3; rc=$?; [ $rc = 0 ] && git commit -m x",
    "pytest -q; rc=$?; [ $rc = 0 ] && echo ok; git commit -m x",
    "if pytest -q | tail -3; then git commit -m x; fi",
    "if pytest -q; then echo ok; fi; git commit -m x",
    "docker exec app pytest | tail -3; git commit -m x",
    "make check | tail -3 && git commit -m x",
    "pytest -q && ruff check; pytest -q a | tail -1; git commit -m x",
]
DECIDES = [
    'fail=0; pytest -q || fail=$((fail+1)); [ $fail -eq 0 ] && git commit -m x',
    'fail=0; pytest -q || ((fail++)); [ $fail -eq 0 ] && git commit -m x',
    'fail=0; pytest -q || ((fail+=1)); [ $fail -eq 0 ] && git commit -m x',
    'fail=0; pytest -q || let fail=1; [ $fail -eq 0 ] && git commit -m x',
    'fail=0; pytest -q || fail+=1; [ $fail -eq 0 ] && git commit -m x',
    'fail=0; pytest -q || read fail; [ $fail -eq 0 ] && git commit -m x',
    'fail=0; pytest -q || fail=$(echo 1); [ $fail -eq 0 ] && git commit -m x',
    'rc=0; pytest -q; ((rc=$?)); [ $rc -eq 0 ] && git commit -m x',
    'pytest -q; rc=$?; grep -q x notes && rc=0; [ $rc -eq 0 ] && git commit -m x',
    'set -e; pytest -q & p=$!; wait $p; git commit -m x',
    'pytest -q || exec false; git commit -m x',
    "pytest -q || eval 'exit 1'; git commit -m x",
    'pytest -q; rc=$?; if [ $rc -ne 0 ]; then exit 1; fi; git commit -m x',
    'pytest -q; if [ $? -ne 0 ]; then exit 1; fi; git commit -m x',
    'pytest -q | tail -3; if [ ${PIPESTATUS[0]} -ne 0 ]; then exit 1; fi; git commit -m x',
    'pytest -q; rc=$?; if [[ $rc != 0 ]]; then echo bad; else git commit -m x; fi',
    'pytest -q; rc=$?; [ $rc -ne 0 ] || git commit -m x',
    'if cd . && pytest -q; then git commit -m x; fi',
    'if (cd . && pytest -q); then git commit -m x; fi',
    '(if pytest -q; then git commit -m x; fi)',
    'pytest -q a; a=$?; pytest -q b; b=$?; if [ $a = 0 ] && [ $b = 0 ]; then git commit -m x; fi',
    'pytest -q; rc=$?; (( rc == 0 )) && git commit -m x',
    'pytest -q | tail -3; pytest -q && git commit -m x',
    'f() { pytest -q; }; f && git commit -m x',
    'function f { pytest -q; }; f && git commit -m x',
    'pytest -q > /tmp/log; grep -q passed /tmp/log && git commit -m x',
    'until pytest -q; do sleep 1; done; git commit -m x',
    'for d in a b; do pytest -q || exit 1; done; git commit -m x',
    'out=$(pytest -q) && git commit -m x',
    "pytest -q && git commit -m x",
    "pytest -q > /tmp/log 2>&1 && git add a.py && git commit -m x",
    "pytest -q &&\n git commit -m x",
    "cd . && pytest -q && cd . && git commit -m x",
    "(cd . && pytest -q) && git commit -m x",
    "{ pytest -q; } && git commit -m x",
    "pytest -q && { git add a.py; git commit -m x; }",
    "set -o pipefail; pytest -q | tail -3 && git commit -m x",
    "set -euo pipefail\npytest -q | tail -3\ngit commit -m x",
    "set -e; pytest -q; git commit -m x",
    "pytest -q || exit 1; git commit -m x",
    "pytest -q || exit; git commit -m x",
    "pytest -q || { echo red; exit 1; }; git commit -m x",
    "pytest -q && echo ok || exit 1; git commit -m x",
    "pytest -q; rc=$?; echo $rc; [ $rc = 0 ] && git commit -m x",
    "pytest -q\nrc=$?\n[ \"$rc\" -eq 0 ] || exit 1\ngit commit -m x",
    "pytest -q; rc=$?; [ $rc != 0 ] && exit 1; git commit -m x",
    "pytest -q; [ $? = 0 ] && git commit -m x",
    "pytest -q | tail -3; rc=${PIPESTATUS[0]}; [ $rc = 0 ] && git commit -m x",
    "pytest -q; rc=$?; if [ $rc = 0 ]; then git commit -m x; fi",
    "if pytest -q; then git commit -m x; fi",
    "if pytest -q\nthen\n  git commit -m x\nfi",
    "if ! pytest -q; then exit 1; fi; git commit -m x",
    "if pytest -q; then :; else exit 1; fi; git commit -m x",
    "pytest -q && git commit -m x && pytest -q",
]
NO_RUN = [
    'pytest --help | head; git commit -m x',
    'pytest -h | head; git commit -m x',
    'pytest -V | head; git commit -m x',
    'pytest --version | head; git commit -m x',
    'pytest --collect-only | head; git commit -m x',
    'docker exec a which pytest; git commit -m x',
    'make -n test; git commit -m x',
    "git commit -m x",
    "grep FAILED /tmp/old.log | tail -3; git commit -m x",
    "grep -n -- pytest notes | head; git commit -m x",
    "tail /var/log/printer.log; git commit -m x",
    "echo 'pytest -q | tail'; git commit -m x",
    "git commit -m 'pytest | tail; npm test'",
    "git commit -F - <<'E'\npytest -q | tail\nE",
    "cat > notes <<'E'\npytest -q; done\nE\ngit commit -m x",
    "pytest -q | tail -3",
    "pytest -q; git commit --dry-run",
]
AFTER = ["git commit -m x; pytest -q", "git commit -m x && pytest -q", "git commit -m x\npytest -q | tail -3"]


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "app" / ".git").mkdir(parents=True)
    return str(tmp_path / "app")


def judged(repo, path, command, **settings):
    payload = {"hook_event_name": "PreToolUse", "transcript_path": path, "cwd": repo, "tool_name": "Bash",
               "tool_input": {"command": command}}
    return proof_flows.ungated_tests(flows.Call(payload, settings))


def red_run(tmp_path, repo, *calls):
    path = write(tmp_path, list(calls))
    with open(path) as f:
        text = f.read().replace("/work/app", repo)
    with open(path, "w") as f:
        f.write(text)
    return path


@pytest.mark.parametrize("command", LOOSE)
def test_a_result_that_does_not_decide_the_commit_holds(tmp_path, repo, command):
    got = judged(repo, red_run(tmp_path, repo, edit(CODE), RED), command)
    assert isinstance(got, flows.Hold) and "without the pipe" in got.say and "&&" in got.say


@pytest.mark.parametrize("command", DECIDES)
def test_a_result_that_decides_the_commit_passes(tmp_path, repo, command):
    assert isinstance(judged(repo, red_run(tmp_path, repo, edit(CODE), RED), command), flows.Pass)


@pytest.mark.parametrize("command", NO_RUN)
def test_a_line_that_starts_no_run_of_tests_is_no_moment(tmp_path, repo, command):
    path = red_run(tmp_path, repo, edit(CODE), RED)
    assert judged(repo, path, command) is None and judged(repo, path, command, red=False) is None


@pytest.mark.parametrize("command", AFTER)
def test_a_run_behind_the_commit_comes_too_late(tmp_path, repo, command):
    got = judged(repo, red_run(tmp_path, repo, edit(CODE), RED), command)
    assert isinstance(got, flows.Hold) and "in front of the commit" in got.say


def test_the_log_of_an_earlier_run_is_no_run(tmp_path, repo):
    path = red_run(tmp_path, repo, edit(CODE), RED)
    assert judged(repo, path, "cat /tmp/pytest.log; git commit -m x") is None


def test_only_after_a_red_run_unless_the_form_alone_counts(tmp_path, repo):
    path = red_run(tmp_path, repo, edit(CODE), GREEN)
    assert isinstance(judged(repo, path, LOOSE[0]), flows.Pass)
    assert isinstance(judged(repo, path, LOOSE[0], red=False), flows.Hold)


def judge(tmp_path, repo, transcript, command=LOOSE[0]):
    config = {"log": str(tmp_path / "log.jsonl"), "flows": {
        "u": {"function": "claude_ops.hooks.proof_flows:ungated_tests", "mode": "holds", "once": 10}}}
    payload = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": repo,
               "transcript_path": transcript}
    refusals = flows.judge(config, payload)[0]
    logged = [json.loads(line)["result"] for p in tmp_path.glob("log-*.jsonl") for line in p.read_text().splitlines()]
    return refusals, logged


def test_the_same_call_passes_the_second_time(tmp_path, repo):
    path = red_run(tmp_path, repo, edit(CODE), RED)
    assert judge(tmp_path, repo, path)[0]
    refusals, logged = judge(tmp_path, repo, path)
    assert refusals == [] and logged == ["held", "held_before"]


@pytest.mark.parametrize("lost", ["transcript", "unreadable", "repository"])
def test_what_cannot_be_read_passes_and_is_logged_as_broken(tmp_path, repo, lost):
    path = red_run(tmp_path, repo, edit(CODE), RED)
    if lost == "transcript":
        path = str(tmp_path / "absent")
    elif lost == "unreadable":
        path = str(tmp_path)                                     # a folder, which nobody can read as a file
    else:
        repo = str(tmp_path)
    assert judge(tmp_path, repo, path) == ([], ["broken"])


@pytest.mark.parametrize("command", AFTER)
def test_late_false_passes_a_line_whose_only_runs_stand_behind_the_commit(tmp_path, repo, command):
    path = red_run(tmp_path, repo, edit(CODE), RED)
    assert isinstance(judged(repo, path, command, late=False), flows.Pass)
    assert judged(repo, path, command).tag == "behind"


def test_late_false_still_holds_a_run_in_front_that_decides_nothing(tmp_path, repo):
    path = red_run(tmp_path, repo, edit(CODE), RED)
    assert judged(repo, path, LOOSE[0], late=False).tag == "front"


@pytest.mark.parametrize("command", [
    "echo page.tsx | xargs git add && git commit -m x",
    "find . -name page.tsx -exec git add {} + && git commit -m x",
    "git add -p && git commit -m x",
    "git add --pathspec-from-file=list && git commit -m x",
    "git add '*.tsx' && git commit -m x",
    "git reset -q && git add a.py && git commit -m x",
    "git stash pop && git commit -m x",
    "git merge --no-commit other && git commit -m x",
    "git checkout other -- page.tsx && git commit -m x",
    "./stage.sh && git commit -m x",
    "git add $(cat list) && git commit -m x",
    "echo x >> page.tsx && git commit -am x",
    "git commit --amend --no-edit",
    "git commit -p -m x",
    "git commit --interactive",
])
def test_the_hold_stays_when_the_line_does_not_tell_what_it_commits(tmp_path, shown, command):
    assert seen(shown, changed(tmp_path, shown, [edit("/work/app/page.tsx")]), command) == "held"


@pytest.mark.parametrize("command", [
    "echo go && ls && grep -c x a.py; git status && git add a.py && git commit -qm x",
    "pytest -q && git add a.py && git commit --message=x",
])
def test_steps_that_cannot_stage_keep_it_certain(tmp_path, shown, command):
    assert seen(shown, changed(tmp_path, shown, [edit("/work/app/page.tsx")]), command) == "passed"


def test_a_relative_diff_setting_hides_no_staged_file(tmp_path, shown):
    path = changed(tmp_path, shown, [edit("/work/app/page.tsx")], ["page.tsx", "sub/a.py"])
    git(shown, "config", "diff.relative", "true")
    git(shown, "add", "page.tsx")
    assert seen(shown, path, "cd sub && git commit -m x") == "held"


def test_a_git_that_refuses_is_broken(tmp_path, shown):
    path = red_run(tmp_path, shown, edit("/work/app/page.tsx"))      # a folder that is no repository to git
    with pytest.raises(OSError):
        seen(shown, path, "git commit -m x")


# --- a line gated by its own tests, after a red run -----------------------------------------------------------------

R, G = "pytest -q; rc=$?", "[ $rc = 0 ] && git commit -m x"
GATED = [
    f"{R}; {G}",
    "if pytest -q; then git commit -m x; fi",
    "pytest -q || exit 1; git commit -m x",
    f"pytest -q | tail -3; rc=${{PIPESTATUS[0]}}; {G}",
    f"rc=0; pytest -q a || rc=1; pytest -q b || rc=1; {G}",
    f"set -e; {R}; {G}",
    f"cd . && pytest -q | tail -3; rc=${{PIPESTATUS[0]}}; {G}",
    f"{R}; echo $rc; git add a.py; {G}",
    "pytest -q || { echo red; exit 1; }; git commit -m x; git commit -m y",
]
NOT_GATED = [
    "git commit -m x",
    f"{R}; [ $rc = 0 ] && echo ok; git commit -m x",
    "pytest -q | grep passed && git commit -m x",
    f"pytest -q a; pytest -q b; rc=$?; {G}",
    f"{R}; {G}; git commit -m y",
    f"git commit -m y; {R}; {G}",
    f"{R}; {G}; bash -c 'git commit -m y'",
    f"{R}; {G}; bash <<E\ngit commit -m y\nE",
    f"{R}; {G}; echo a | xargs git commit -m",
    f"pytest --help; rc=$?; {G}",
    f"make check; rc=$?; {G}",
    "set -e; { pytest -q; git commit -m x; } || true",
    f"f() {{ pytest -q; }}; {R}; {G}",
    f"cd {{other}} && {R}; cd {{repo}}; {G}",
    # a step that is thought to succeed can fail, and a stop can be none
    "pytest -q || cat log || git commit -m x",
    "pytest -q || return 1; git commit -m x",
    "pytest -q || timeout 5 exit 1; git commit -m x",
    "pytest -q; exec git commit -m x",
    "(set -e; pytest -q; true); rc=$?; [ $rc != 0 ] && git commit -m x",
    "(! pytest -q; [ $? = 0 ] && git commit -m x)",
    "rc=1; pytest -q || { (set -e; false; true); rc=$?; }; [ $rc != 0 ] && git commit -m x",
    # the run may not happen, or happens again and passes
    f"[ -f skip ] || {R}; {G}",
    f"[ -f skip ] || pytest -q | tail -3; rc=${{PIPESTATUS[0]}}; {G}",
    f"rc=1; for d in a b; do pytest -q $d; rc=$?; done; {G}",
    "for d in a b; do if pytest -q $d; then git commit -m x; fi; done",
    "pytest -q; for d in a b; do [ $? = 0 ] && git commit -m x; echo; done",
    f"rc=1; pytest -q; for d in a b; do rc=$?; done; {G}",
    # an option that is set only perhaps, and a name that is empty in the other shell
    f"[ -f x ] && set -o pipefail; pytest -q | tail -3; rc=$?; {G}",
    "pytest -q | tail -3; rc=${PIPESTATUS[0]}; if [ $rc -ne 0 ]; then exit 1; fi; git commit -m x",
    'pytest -q | tail -3; rc=${PIPESTATUS[0]}; [ "$rc" -eq 0 ] && git commit -m x',
    "pytest -q | tail -3; rc=${PIPESTATUS[0]}; (exit $rc) && git commit -m x",
    # the status of a pipe is that of the last one the shell waited for
    f"pytest -q | tail -3; sleep 1 & rc=${{PIPESTATUS[0]}}; {G}",
    f"{{{{ true | pytest -q; }}}}; rc=${{PIPESTATUS[0]}}; {G}",
]


@pytest.mark.parametrize("want, command", [("passed", c) for c in GATED] + [("held", c) for c in NOT_GATED])
def test_after_a_red_run_a_line_passes_when_its_own_tests_gate_every_commit(tmp_path, repo, want, command):
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    command = command.replace("{other}", str(other)).replace("{repo}", repo).replace("{{", "{").replace("}}", "}")
    path = red_run(tmp_path, repo, edit(CODE), RED)
    assert ask(proof_flows.tests_before_commit, path, f"cd {repo}; {command}") == want


def test_a_gated_line_needs_no_repository_that_can_be_found(tmp_path):
    path = write(tmp_path, [edit(CODE), RED])
    assert ask(proof_flows.tests_before_commit, path, f"{R}; {G}") == "passed"
    assert ask(proof_flows.tests_before_commit, path, f"cd /work/other && {R}; cd /work/app; {G}") == "held"


@pytest.mark.parametrize("want, committed, command", [
    ("held", False, "git add page.tsx && git commit -m x"),
    ("passed", False, "git add a.py && git commit -m x"),
    ("held", True, "git commit -am x"),
])
def test_an_edited_file_is_found_under_its_other_name(tmp_path, shown, want, committed, command):
    path = changed(tmp_path, shown, [edit("/work/app/Page.tsx")])
    app = tmp_path / "app"
    if not (app / "Page.tsx").exists():              # where letter case counts, a second name for the same file
        os.link(app / "page.tsx", app / "Page.tsx")
    if committed:
        git(shown, "add", "page.tsx", "a.css", "a.py", "other.py")     # not the linked name
        git(shown, "commit", "-qm", "first")
        (app / "page.tsx").write_text("y\n")
        (app / "a.css").unlink()
        (app / "other.py").unlink()
    assert seen(shown, path, command) == want
