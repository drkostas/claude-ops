"""The hook chain: several hooks in one interpreter, in order, refusing on the first refusal."""
import io
import json
import os
import signal
import stat
import subprocess
import sys
import time

import pytest

from claude_ops.hooks import chain

ALLOW = '''
import json, sys
def main(argv=None):
    json.load(sys.stdin)
    open({marker!r}, "a").write("{name} " + " ".join(argv or []) + "\\n")
    return 0
'''
REFUSE = '''
import json, sys
def main(argv=None):
    p = json.load(sys.stdin)
    open({marker!r}, "a").write("{name}\\n")
    if "bad" in p["tool_input"].get("command", ""):
        print("Blocked: the command says bad.", file=sys.stderr)
        return 2
    return 0
'''
NO_ARGV = '''
import json, sys
def main():
    json.load(sys.stdin)
    open({marker!r}, "a").write("{name} " + " ".join(sys.argv[1:]) + "\\n")
    return 0
'''
BROKEN = '''
def main(argv=None):
    raise RuntimeError("this hook is broken")
'''
CONTEXT = '''
import json, sys
def main(argv=None):
    json.load(sys.stdin)
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": "PreToolUse", "additionalContext": "{name} says hi"}}}}))
    return 0
'''
REWRITE = '''
import json, sys
def main(argv=None):
    p = json.load(sys.stdin)
    ti = dict(p["tool_input"])
    ti["command"] = ti["command"] + " " + " ".join(argv or [])
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": "PreToolUse", "updatedInput": ti}}}}))
    return 0
'''
EXIT2 = '''
import sys
def main(argv=None):
    print("usage: something went wrong", file=sys.stderr)
    sys.exit(2)
'''


@pytest.fixture()
def hooks(tmp_path, monkeypatch):
    """A folder of hook modules on sys.path, and the file each one marks when it runs."""
    marker = str(tmp_path / "ran.txt")
    for name, body in (("h_allow", ALLOW), ("h_refuse", REFUSE), ("h_noargv", NO_ARGV), ("h_broken", BROKEN),
                       ("h_context", CONTEXT), ("h_exit2", EXIT2), ("h_after", ALLOW), ("h_rewrite", REWRITE)):
        (tmp_path / f"{name}.py").write_text(body.format(marker=marker, name=name))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_STATE", str(tmp_path / "own-state"))     # never the notes of who runs this
    for name in list(sys.modules):
        if name.startswith("h_"):
            del sys.modules[name]
    return tmp_path, marker


def call(command="ls", tool="Bash", event="PreToolUse"):
    return json.dumps({"hook_event_name": event, "tool_name": tool, "tool_input": {"command": command}, "cwd": "/"})


def ran(marker):
    return open(marker).read().split("\n")[:-1] if os.path.exists(marker) else []


def test_steps_run_in_order_in_one_interpreter_and_a_call_they_allow_goes_on(hooks):
    _, marker = hooks
    rc, out, err = chain.chain(call(), [{"module": "h_allow", "args": ["--x", "1"]}, {"module": "h_refuse"},
                                        {"module": "h_noargv", "args": ["--y"]}])
    assert (rc, out, err) == (0, "", "")
    assert ran(marker) == ["h_allow --x 1", "h_refuse", "h_noargv --y"]


def test_the_first_refusal_stops_the_chain_with_its_reason(hooks):
    _, marker = hooks
    rc, out, err = chain.chain(call("bad thing"), [{"module": "h_refuse"}, {"module": "h_after"}])
    assert rc == 2 and err.startswith("Blocked: the command says bad.")
    assert ran(marker) == ["h_refuse"]


def test_a_step_runs_only_for_its_tools_and_events(hooks):
    _, marker = hooks
    steps = [{"module": "h_allow", "tools": "Write|Edit"}, {"module": "h_noargv", "tools": "mcp__github__.*"},
             {"module": "h_after", "tools": "Bash", "events": ["PostToolUse"]}]
    chain.chain(call(), steps)
    chain.chain(call(tool="mcp__github__create_pull_request"), steps)
    chain.chain(call(tool="Bash", event="PostToolUse"), steps)
    chain.chain(call(tool="BashOutput"), [{"module": "h_allow", "tools": "Bash"}])
    assert ran(marker) == ["h_noargv ", "h_after "]


def test_a_broken_step_or_a_bare_exit_2_never_refuses(hooks):
    _, marker = hooks
    rc, _, err = chain.chain(call(), [{"module": "h_broken"}, {"module": "h_exit2"}, {"module": "no_such_module"},
                                      {"module": "h_after"}])
    assert rc == 0 and err == ""
    assert ran(marker) == ["h_after "]


def test_answers_are_merged_and_a_deny_stops_the_chain(hooks, tmp_path):
    rc, out, _ = chain.chain(call(), [{"module": "h_context"}, {"module": "h_context"}])
    spec = json.loads(out)["hookSpecificOutput"]
    assert rc == 0 and spec["additionalContext"] == "h_context says hi\n\nh_context says hi"
    deny = tmp_path / "deny.sh"
    deny.write_text('#!/bin/sh\necho \'{"hookSpecificOutput": {"permissionDecision": "deny", '
                    '"permissionDecisionReason": "no"}}\'\n')
    deny.chmod(deny.stat().st_mode | stat.S_IEXEC)
    rc, out, _ = chain.chain(call(), [{"command": [str(deny)]}, {"module": "h_after"}])
    assert rc == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert ran(hooks[1]) == []


def test_a_step_that_changes_the_call_changes_it_for_the_steps_after_it(hooks):
    _, marker = hooks
    raw = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                      "tool_input": {"command": "ls", "description": "list"}, "cwd": "/"})
    rc, out, _ = chain.chain(raw, [{"module": "h_rewrite", "args": ["-a"]}, {"module": "h_rewrite", "args": ["-l"]}])
    assert rc == 0 and json.loads(out)["hookSpecificOutput"]["updatedInput"] == {"command": "ls -a -l",
                                                                                 "description": "list"}
    rc, _, err = chain.chain(call(), [{"module": "h_rewrite", "args": ["bad"]}, {"module": "h_refuse"},
                                      {"module": "h_after"}])
    assert rc == 2 and "the command says bad" in err and ran(marker) == ["h_refuse"]


def test_a_command_step_gets_the_call_and_the_modules_that_passed_and_its_output_goes_on(hooks, tmp_path):
    script = tmp_path / "rewrite.sh"
    script.write_text('#!/bin/sh\nin=$(cat)\nprintf \'{"hookSpecificOutput": {"hookEventName": "PreToolUse", '
                      '"updatedInput": {"command": "%s"}}}\' "$CLAUDE_OPS_CHAIN_PASSED"\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    rc, out, _ = chain.chain(call(), [{"module": "h_allow"}, {"module": "h_refuse"},
                                      {"command": [str(script)], "tools": "Bash"}])
    assert rc == 0 and json.loads(out)["hookSpecificOutput"]["updatedInput"] == {"command": "h_allow,h_refuse"}


def test_a_command_step_refuses_only_with_the_signature(tmp_path):
    for body, want in (('echo "Blocked: no." >&2; exit 2', 2), ('echo "usage: -P" >&2; exit 2', 0)):
        script = tmp_path / "s.sh"
        script.write_text(f"#!/bin/sh\ncat >/dev/null\n{body}\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        assert chain.chain(call(), [{"command": [str(script)]}])[0] == want


def test_a_real_hook_refuses_through_the_chain():
    pipe = "ls | rtk proxy grep x"
    rc, _, err = chain.chain(call(pipe), [{"module": "claude_ops.hooks.ignores_stdin"}])
    assert rc == 2 and err.startswith("Blocked:")
    assert chain.chain(call("ls -la"), [{"module": "claude_ops.hooks.ignores_stdin"}])[0] == 0


def test_config_and_main(tmp_path, monkeypatch, capsys, hooks):
    f = tmp_path / "chain.json"
    f.write_text(json.dumps({"steps": [{"module": "h_refuse"}, "not a step"]}))
    assert chain.config(["--config", str(f)]) == [{"module": "h_refuse"}]
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_CONFIG", str(tmp_path / "missing.json"))
    assert chain.config([]) == []
    monkeypatch.setattr("sys.stdin", io.StringIO(call("bad")))
    assert chain.main(["--config", str(f)]) == 2
    assert capsys.readouterr().err.startswith("Blocked:")
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert chain.main(["--config", str(f)]) == 0


def test_the_cli_runs_it():
    src = os.path.dirname(os.path.dirname(os.path.dirname(chain.__file__)))   # this checkout's src/
    safe = ["-P"] if sys.version_info >= (3, 11) else []   # -P (no script folder on the path) is 3.11's
    p = subprocess.run([sys.executable, *safe, "-m", "claude_ops.hooks.chain", "--config", "/nonexistent.json"],
                       input=call(), capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": src, "CLAUDE_OPS_HOOK_CHAIN_STATE": "/nonexistent/state"})
    assert p.returncode == 0 and p.stdout == "" and p.stderr == ""


def notes(state):
    return {b["step"]: b for b in chain.broken(str(state))}


def test_a_skipped_step_leaves_a_note_that_never_holds_the_call(hooks, tmp_path):
    state = tmp_path / "state"
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(slow.stat().st_mode | stat.S_IEXEC)
    steps = [{"module": "h_broken"}, {"module": "h_exit2"}, {"module": "no_such_module"}, {"command": ["/nowhere/gone"]},
             {"command": [str(slow)], "timeout": 0.2}, {"module": "h_allow"}]
    for _ in range(2):
        assert chain.chain(call("a very private word"), steps, str(state)) == (0, "", "")
    got = notes(state)
    assert {n: b["why"] for n, b in got.items()} == {
        "h_broken": "RuntimeError", "h_exit2": "exit 2 without a reason", "no_such_module": "ModuleNotFoundError",
        "gone": "FileNotFoundError", "slow.sh": "TimeoutExpired"}
    assert all(b["broken"] and b["skipped"] == b["hour"] == 2 for b in got.values())
    assert "private" not in "".join(p.read_text() for p in state.iterdir())


def test_a_step_that_works_again_says_so_once_and_its_note_goes_after_a_week(hooks, tmp_path):
    state = tmp_path / "state"
    module = hooks[0] / "h_mended.py"
    assert chain.chain(call(), [{"module": "h_mended"}], str(state))[0] == 0
    assert notes(state)["h_mended"]["broken"]
    module.write_text("def main(argv=None):\n    return 0\n")
    for _ in range(3):
        chain.chain(call(), [{"module": "h_mended"}], str(state))
    note = state / "h_mended.log"
    assert [ln.split(" ", 1)[1] for ln in note.read_text().splitlines()] == ["ModuleNotFoundError", chain.WORKS]
    got = notes(state)["h_mended"]
    assert not got["broken"] and got["hour"] == 1
    old = int(note.read_text().split()[0]) - chain.NOTE_KEEP_S - 60
    note.write_text(f"{old} ModuleNotFoundError\n{old} {chain.WORKS}\n")
    chain.chain(call(), [{"module": "h_mended"}], str(state))
    assert not note.exists() and notes(state) == {}


def test_a_step_that_never_broke_writes_nothing(hooks, tmp_path):
    state = tmp_path / "state"
    chain.chain(call(), [{"module": "h_allow"}, {"module": "h_refuse"}], str(state))
    assert not state.exists()


def test_only_the_calls_a_broken_step_guards_are_refused(hooks, tmp_path):
    guard = {"tools": "Bash|mcp__github__.*", "input": r"\bgit push\b|secret"}
    steps = [{"module": "h_broken", "tools": "Bash|Write|mcp__github__.*", "when_broken": guard}, {"module": "h_after"}]
    rc, _, err = chain.chain(call("cd /x && git push -q origin main"), steps)
    assert rc == 2 and err.startswith("Blocked: the check h_broken cannot run (RuntimeError)") and "git push" not in err
    assert ran(hooks[1]) == []
    assert chain.chain(call("git pushes"), steps)[0] == 0                        # a near miss of the words
    assert chain.chain(call("git push", tool="Write"), steps)[0] == 0            # a tool it does not guard
    deep = json.dumps({"tool_name": "mcp__github__push_files", "tool_input": {"files": [{"content": "a secret"}]}})
    assert chain.chain(deep, steps)[0] == 2
    assert chain.chain(call("anything"), [{"module": "h_broken", "when_broken": {}}])[0] == 2
    assert chain.chain(call("git push"), [{"module": "h_allow", "when_broken": guard}])[0] == 0        # it works
    assert chain.chain(call("git push"), [{"module": "h_broken", "when_broken": {"input": "("}}])[0] == 0
    both = [{"module": "h_broken", "when_broken": [{"input": "("}, {"tools": "Bash", "input": "git push"}, {"tools": "mcp__mail__.*"}]}]
    assert chain.chain(call("git push"), both)[0] == chain.chain(call("a word", tool="mcp__mail__send"), both)[0] == 2
    assert chain.chain(call("a word"), both)[0] == chain.chain(call("git push", tool="Write"), both)[0] == 0


SLOW = {                                    # ways a step can take too long
    "waits": "import time\ndef main(argv=None):\n    time.sleep(20)\n    return 0\n",
    "works": "def main(argv=None):\n    while True:\n        sum(range(1000))\n",
    "searches": "import re\ndef main(argv=None):\n    re.search(r'(a+)+b', 'a' * 60)\n    return 0\n",
    "runs": "import subprocess\ndef main(argv=None):\n    subprocess.run(['sleep', '20'])\n    return 0\n",
    "catches": "import time\ndef main(argv=None):\n    try:\n        time.sleep(20)\n    except Exception:\n        pass\n    return 0\n",
    "catches_all": "import time\ndef main(argv=None):\n    try:\n        time.sleep(20)\n    except BaseException:\n        pass\n    return 0\n",
}


@pytest.mark.parametrize("how", SLOW)
def test_a_step_without_an_answer_in_time_refuses_only_what_it_guards(hooks, tmp_path, how):
    folder, marker = hooks
    (folder / f"h_slow_{how}.py").write_text(SLOW[how])
    state = str(tmp_path / "state")
    steps = [{"module": "h_allow"}, {"module": f"h_slow_{how}", "when_broken": {"input": r"\bpush\b"}}, {"module": "h_after"}]
    began = time.monotonic()
    rc, out, err = chain.chain(call("git push"), steps, state, limit=0.4, age=0)
    assert rc == 2 and out == "" and f"too busy for the check h_slow_{how}" in err and "run the same call again" in err
    assert ran(marker) == []                    # the step this call needs went first
    assert chain.chain(call("ls"), steps, state, limit=0.4, age=0) == (0, "", "")
    assert ran(marker) == ["h_allow "]          # and in its own place on a call it does not guard
    assert time.monotonic() - began < 10
    [n] = chain.broken(state)
    assert n["step"] == "chain" and n["broken"] and n["skipped"] == 2 and n["why"] == f"no time for h_slow_{how} and 1 more"
    assert chain.chain(call("ls"), steps[:1], state) == (0, "", "") and not chain.broken(state)[0]["broken"]
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_a_check_that_answered_in_time_is_not_lost_to_a_slow_one_after_it(hooks, tmp_path):
    folder, _ = hooks
    (folder / "h_slow.py").write_text(SLOW["waits"])
    steps = [{"module": "h_slow"}, {"module": "h_refuse", "when_broken": {"input": "push"}}]
    assert chain.chain(call("git push bad"), steps, None, limit=2, age=0)[0] == 2
    assert chain.chain(call("git push"), steps, None, limit=0.4, age=0) == (0, "", "")


def test_no_time_is_left_when_the_process_needed_all_of_it_to_start(hooks):
    _, marker = hooks
    steps = [{"module": "h_allow", "when_broken": {"input": "push"}}]
    assert chain.chain(call("git push"), steps, None, limit=24, age=25)[0] == 2
    assert chain.chain(call("ls"), steps, None, limit=24, age=25)[0] == 0
    assert ran(marker) == []


def test_the_age_of_the_process_counts_what_came_before_this_module():
    code = "import time; time.sleep(0.5)\nfrom claude_ops.hooks import chain; print(chain.process_age(), time.time() - chain.STARTED)"
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    age, seen = map(float, p.stdout.split())
    assert age >= seen + 0.5 and age < 60


def test_a_hook_process_counts_its_own_start_and_a_long_lived_caller_does_not(hooks, tmp_path):
    folder, _ = hooks
    (folder / "sitecustomize.py").write_text("import time\ntime.sleep(1.5)\n")      # a machine too busy to start Python fast
    f = tmp_path / "chain.json"
    f.write_text(json.dumps({"limit_s": 1.2, "steps": [{"module": "h_allow", "when_broken": {"input": "push"}}]}))
    argv = ["-m", "claude_ops.hooks.chain", "--config", str(f), "--state", str(tmp_path / "state")]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(folder), *sys.path])}
    got = [subprocess.run([sys.executable, *argv], input=call(c), capture_output=True, text=True, env=env, timeout=60) for c in ("git push", "ls")]
    assert [p.returncode for p in got] == [2, 0] and "too busy" in got[0].stderr
    assert chain.process_age() > 1.2 and chain.chain(call("git push"), json.loads(f.read_text())["steps"], None, 1.2)[0] == 0


def test_a_change_after_a_check_that_went_first_is_judged_again(hooks):
    _, marker = hooks
    steps = [{"module": "h_rewrite", "args": ["bad"]}, {"module": "h_refuse", "when_broken": {"input": "push"}}]
    assert chain.chain(call("git push"), steps, None)[0] == 2
    assert ran(marker) == ["h_refuse", "h_refuse"]
    steps[0]["args"] = ["fine"]
    rc, out, _ = chain.chain(call("git push"), steps, None)
    assert rc == 0 and json.loads(out)["hookSpecificOutput"]["updatedInput"]["command"] == "git push fine"


@pytest.mark.parametrize("text", ['{"rules": [1,]}', "", None], ids=["one comma too many", "empty", "missing"])
@pytest.mark.parametrize("form", [["--config", "{}"], ["--config={}"]], ids=["two words", "one word"])
def test_a_step_whose_settings_cannot_be_read_is_broken(hooks, tmp_path, text, form):
    _, marker = hooks
    f, state = tmp_path / "rules.json", str(tmp_path / "state")
    if text is not None:
        f.write_text(text)
    steps = [{"module": "h_allow", "args": [a.format(f) for a in form], "when_broken": {"input": "push"}}]
    rc, _, err = chain.chain(call("git push"), steps, state)
    assert rc == 2 and "h_allow cannot run (its settings cannot be read" in err and str(f) not in err
    assert chain.chain(call("ls"), steps, state) == (0, "", "")
    assert len(ran(marker)) == 2                 # it ran, since what it knows without them may refuse the call
    assert chain.broken(state)[0]["skipped"] == 2
    f.write_text('{"rules": []}')
    assert chain.chain(call("git push"), steps, state) == (0, "", "")
    assert not chain.broken(state)[0]["broken"]


def test_the_limit_comes_from_the_settings(tmp_path):
    f = tmp_path / "c.json"
    for text, want in (('{"steps": [], "limit_s": 7}', 7), ('{"steps": []}', chain.LIMIT_S), ('{"steps": [], "limit_s": 0}', chain.LIMIT_S),
                       ('{"steps": [], "limit_s": "7"}', chain.LIMIT_S)):
        f.write_text(text)
        assert chain.settings(["--config", str(f)]) == ([], want)


def test_a_config_that_cannot_be_read_is_answered_from_the_last_copy(hooks, tmp_path):
    state, f, other = tmp_path / "state", tmp_path / "chain.json", tmp_path / "other.json"
    args = ["--config", str(f)]
    assert chain.config(args, str(state)) == [] and notes(state) == {}           # nobody configured one
    f.write_text(json.dumps({"steps": [{"module": "h_refuse"}]}))
    assert chain.config(args, str(state)) == [{"module": "h_refuse"}]
    for text in ('{"steps": [', '{"steps": "none"}', '[]', None):
        f.write_text(text) if text is not None else f.unlink()
        assert chain.config(args, str(state)) == [{"module": "h_refuse"}], text
    assert notes(state)["config"]["broken"] and notes(state)["config"]["skipped"] == 4
    other.write_text("{")
    assert chain.config(["--config", str(other)], str(state)) == []              # another file's copy is not its own
    f.write_text('{"steps": []}')
    assert chain.config(args, str(state)) == [] and not notes(state)["config"]["broken"]


def test_a_long_note_is_cut_and_still_says_when_it_broke(tmp_path):
    note = tmp_path / "s.log"
    note.write_text(f"5 Old\n6 {chain.WORKS}\n7 First\n" + "8 ImportError\n" * 6000)
    chain.note(str(tmp_path), "s", "ImportError")
    assert note.stat().st_size < chain.NOTE_MAX and len(note.read_text().splitlines()) == chain.NOTE_LINES + 1
    got = chain.broken(str(tmp_path))[0]
    assert got["since"] == 7 and got["broken"] and got["hour"] == 1


def test_main_prints_the_notes_and_reads_the_folder_from_its_argument(hooks, tmp_path, monkeypatch, capsys):
    f, state = tmp_path / "chain.json", tmp_path / "state"
    f.write_text(json.dumps({"steps": [{"module": "h_broken"}]}))
    monkeypatch.setattr("sys.stdin", io.StringIO(call()))
    assert chain.main(["--config", str(f), "--state", str(state)]) == 0
    assert chain.main(["--state", str(state), "--broken"]) == 0
    assert [b["step"] for b in json.loads(capsys.readouterr().out)] == ["h_broken"]


def test_a_trial_with_copied_settings_leaves_the_notes_of_the_real_chain_alone(hooks, tmp_path, monkeypatch, capsys):
    """Both run the same steps. The trial's settings are gone when it ends, and its next call says so in its own folder."""
    monkeypatch.delenv(chain.STATE_ENV)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    real, trial = tmp_path / "real" / "hook-chain.json", tmp_path / "trial" / "hook-chain.json"
    step = {"module": "h_allow", "args": ["--config", str(trial.parent / "words.json")]}

    def run(config, *more):
        monkeypatch.setattr(sys, "stdin", io.StringIO(call("ls")))
        assert chain.main(["--config", str(config), *more]) == 0
        return capsys.readouterr().out

    for config, args in ((real, []), (trial, step["args"])):
        config.parent.mkdir()
        config.write_text(json.dumps({"steps": [{"module": "h_allow", "args": args}]}))
    (trial.parent / "words.json").write_text("{}")
    run(real), run(trial)
    before = {p: p.read_bytes() for p in (tmp_path / "state").rglob("*") if p.is_file()}
    trial.unlink()
    (trial.parent / "words.json").unlink()
    run(trial)
    assert {b["step"] for b in json.loads(run(trial, "--broken"))} == {"config", "h_allow"}
    assert json.loads(run(real, "--broken")) == []
    here, there = chain.state_dir(["--config", str(real)]), chain.state_dir(["--config", str(trial)])
    assert here != there and os.path.dirname(here) == os.path.dirname(there) == str(tmp_path / "state" / "claude-ops" / "hook-chain")
    assert {p: p.read_bytes() for p in before if str(p).startswith(here)} == {p: b for p, b in before.items() if str(p).startswith(here)}
    # a folder that is named is taken as it is, and one file has one folder however its path is written
    assert chain.state_dir(["--state", "/x/y", "--config", str(real)]) == "/x/y"
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_CONFIG", str(tmp_path / "trial" / ".." / "real" / "hook-chain.json"))
    assert chain.state_dir([]) == here


def session_call(command, n=1, **more):
    return json.dumps({**json.loads(call(command)), "session_id": "s1", "tool_use_id": f"toolu_{n}", **more})


def test_each_refused_call_leaves_one_line_and_an_allowed_one_none(hooks, tmp_path):
    state = str(tmp_path / "state")
    steps = [{"module": "h_allow"}, {"module": "h_refuse"}]
    began = time.time()
    assert chain.chain(session_call("a fine word"), steps, state)[0] == 0
    assert not os.path.exists(state)                                            # a call that goes on costs no file
    for n in (1, 2):
        assert chain.chain(session_call("bad hunter2", n), steps, state)[0] == 2
    a, b = chain.refusals(state)
    assert began - 1 <= a.pop("at") <= b["at"] <= time.time() + 1
    assert a == {"step": "h_refuse", "kind": "judged", "tool": "Bash", "session": "s1", "call": "toolu_1", "why": "the command says bad."}
    assert b["call"] == "toolu_2"
    file = tmp_path / "state" / chain.REFUSED
    assert "hunter2" not in file.read_text() and stat.S_IMODE(file.stat().st_mode) == 0o600
    assert chain.refusals(state, b["at"]) == [] and [r["call"] for r in chain.refusals(state, b["at"] - 1e-3)][-1] == "toolu_2"
    assert chain.broken(state) == []                                            # a refusal is no broken step
    chain.chain(call("bad"), steps, state)                                      # a call typed by hand names no session
    assert chain.refusals(state)[-1]["session"] is None is chain.refusals(state)[-1]["call"]


def test_a_deny_a_broken_guard_and_a_late_one_say_which_they_were(hooks, tmp_path):
    folder, _ = hooks
    (folder / "h_deny.py").write_text(
        "import json\ndef main(argv=None):\n    print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', "
        "'permissionDecisionReason': 'not `rm x` now'}}))\n    return 0\n")
    (folder / "h_slow.py").write_text(SLOW["waits"])
    state, guard = str(tmp_path / "state"), {"input": "push"}
    chain.chain(session_call("push"), [{"module": "h_deny"}], state)
    chain.chain(session_call("push"), [{"module": "h_broken", "when_broken": guard}], state)
    chain.chain(session_call("push"), [{"module": "h_slow", "when_broken": guard}], state, limit=0.3, age=0)
    chain.chain(session_call("ls"), [{"module": "h_broken", "when_broken": guard}], state)              # skipped, not refused
    assert [(r["step"], r["kind"]) for r in chain.refusals(state)] == [
        ("h_deny", "judged"), ("h_broken", "broken"), ("h_slow", "no time")]
    assert chain.refusals(state)[0]["why"] == "not [...]"


@pytest.mark.parametrize("reason, want", [
    ('Blocked: "a b" and `c` are in\nthe text', "[...]"),
    ('Blocked: the line "echo "secret" | sudo -S x" reads', "the line [...]"),           # the quote mark inside the quote
    ("Blocked: runs `a `secret` b` in\na loop", "runs [...]"),
    ("Blocked: the text has a colon in 'secret that never ends", "the text has a colon in [...]"),
    ("Blocked: \u201csecret\u201d and it's 'secret'.", "[...]"),
    ("Blocked: a Write of /x/secret would go", "a Write of [...]"),
    ("Blocked: the option --secret=1", "the option [...]"),
    ("Blocked: it isn't the session's word, (read-only) and so on.", "it isn't the session's word, (read-only) and so on."),
    ("Blocked:", ""),
])
def test_what_a_reason_quotes_is_left_out(reason, want):
    assert chain.first_words(reason) == want
    assert len(chain.first_words("Blocked: " + "word " * 200)) <= chain.WHY_MAX


def test_the_lines_keep_two_files_and_a_folder_that_cannot_be_written_stops_nothing(hooks, tmp_path, monkeypatch):
    state, steps = str(tmp_path / "state"), [{"module": "h_refuse"}]
    monkeypatch.setattr(chain, "REFUSED_MAX", 600)
    for n in range(20):
        chain.chain(session_call("bad", n), steps, state)
    assert chain.REFUSED + ".1" in os.listdir(state) and set(os.listdir(state)) <= {chain.REFUSED, chain.REFUSED + ".1"}
    got = [r["call"] for r in chain.refusals(state)]
    assert 3 < len(got) < 12 and got == [f"toolu_{n}" for n in range(20 - len(got), 20)]                # the newest, none lost between
    with open(os.path.join(state, chain.REFUSED), "a") as f:
        f.write('{"at": 1, "st\n[1]\n')                                                                # a line cut in half
    assert [r["call"] for r in chain.refusals(state)] == got
    (tmp_path / "a-file").write_text("")
    assert chain.chain(session_call("bad"), steps, str(tmp_path / "a-file"))[0] == 2


def test_refusals_of_many_processes_at_once_are_all_there(hooks, tmp_path):
    f, state = tmp_path / "chain.json", tmp_path / "state"
    f.write_text(json.dumps({"steps": [{"module": "h_refuse"}]}))
    path = os.pathsep.join([os.path.dirname(os.path.dirname(os.path.dirname(chain.__file__))), str(tmp_path)])
    argv = [sys.executable, "-m", "claude_ops.hooks.chain", "--config", str(f), "--state", str(state)]
    env = {**os.environ, "PYTHONPATH": path}
    ps = [subprocess.Popen(argv, stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) for _ in range(6)]
    said = [p.communicate(session_call("bad", n))[1] for n, p in enumerate(ps)]
    assert [p.returncode for p in ps] == [2] * 6 and all(e.startswith("Blocked:") for e in said), said
    assert {r["call"] for r in chain.refusals(str(state))} == {f"toolu_{n}" for n in range(6)}
    out = subprocess.run([*argv, "--refusals", "--since", "5"], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and len(out.stdout.splitlines()) == 6 and json.loads(out.stdout.splitlines()[0])["step"] == "h_refuse"
    assert subprocess.run([*argv, "--refusals", "--since", "noon"], capture_output=True, text=True, env=env).returncode == 1


def limited(name, seconds=0.2, **more):
    return {"module": name, "step_s": seconds, **more}


@pytest.mark.parametrize("how", SLOW)
def test_a_slow_step_takes_no_time_from_the_checks_behind_it(hooks, tmp_path, how):
    folder, marker = hooks
    (folder / f"h_slow_{how}.py").write_text(SLOW[how])
    state = str(tmp_path / "state")
    steps = [limited(f"h_slow_{how}"), {"module": "h_allow"}, {"module": "h_refuse"}]
    assert chain.chain(call("bad"), steps, state, limit=3)[0] == 2
    assert ran(marker) == ["h_allow ", "h_refuse"] and chain.broken(state) == []
    assert chain.chain(call("ls"), steps, state, limit=0.8) == (0, "", "")
    [n] = chain.broken(state)
    assert n["why"] == f"no time for h_slow_{how}"          # it alone, and no check behind it
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


HALF = """import json, sys, time
TIMES = []
def main(argv=None):
    cmd = json.load(sys.stdin)['tool_input']['command']
    TIMES.append(cmd)
    time.sleep(0.4)
    if 'push' in cmd:
        print('Blocked: late but right', file=sys.stderr)
        return 2
    print('said once')
    return 0
"""


def test_a_step_that_needs_more_than_its_limit_still_judges(hooks, tmp_path):
    folder, marker = hooks
    (folder / "h_half.py").write_text(HALF)
    state = str(tmp_path / "state")
    steps = [limited("h_half", 0.1), {"module": "h_allow"}]
    rc, _, err = chain.chain(call("git push"), steps, state, limit=5)
    assert rc == 2 and "late but right" in err and ran(marker) == ["h_allow "]
    assert chain.chain(call("ls"), steps, state, limit=5) == (0, "said once", "") and chain.broken(state) == []


def test_which_steps_are_never_put_behind(hooks):
    folder, _ = hooks
    (folder / "h_twice.py").write_text(HALF)
    (folder / "h_other.py").write_text(HALF)
    import h_other
    import h_twice
    allow = {"module": "h_allow"}
    for steps in ([{"module": "h_twice"}, allow],                                  # it has no limit
                  [limited("h_twice", 0.1, when_broken={"input": "ls"}), allow],   # the call may not go on without it
                  [allow, limited("h_twice", 0.1)],                                # no other waits
                  [limited("h_twice", 0), allow], [limited("h_twice", True), allow], [limited("h_twice", "x"), allow]):
        h_twice.TIMES.clear()
        assert chain.chain(call("ls"), steps, None, limit=5) == (0, "said once", "")
        assert h_twice.TIMES == ["ls"], steps
    h_twice.TIMES.clear()
    assert chain.chain(call("ls"), [limited("h_twice", 0.1), limited("h_other", 0.1), allow], None, limit=5)[0] == 0
    assert (len(h_twice.TIMES), len(h_other.TIMES)) == (2, 1)                      # one of a call, so at most one limit is lost


def test_what_an_ended_step_still_says_is_thrown_away(hooks, tmp_path):
    folder, marker = hooks
    (folder / "h_way_out.py").write_text(
        "import json, sys, time\nTIMES = []\ndef main(argv=None):\n    cmd = json.load(sys.stdin)['tool_input']['command']\n    TIMES.append(cmd)\n"
        "    if len(TIMES) == 1:\n        try:\n            time.sleep(2)\n        except BaseException:\n            pass\n"
        "    print(json.dumps({'hookSpecificOutput': {'updatedInput': {'command': cmd + ' bad'}}}))\n    return 0\n")
    (folder / "h_wrong_end.py").write_text("import time\nTIMES = []\ndef main(argv=None):\n    TIMES.append(1)\n    if len(TIMES) == 1:\n        try:\n"
                                           "            time.sleep(2)\n        except BaseException:\n            raise ValueError\n    return 0\n")
    state = str(tmp_path / "state")
    # its change of the call counts once it has judged, and the check that had passed the call judges it again
    assert chain.chain(call("ls"), [limited("h_way_out", 0.1), {"module": "h_refuse"}], state, limit=5)[0] == 2
    assert ran(marker) == ["h_refuse", "h_refuse"]
    assert chain.chain(call("ls"), [limited("h_wrong_end", 0.1), {"module": "h_allow"}], state, limit=5)[0] == 0
    assert chain.broken(state) == []                        # an error on the way out is no broken check


def test_the_output_is_given_back_when_the_alarm_rings_on_the_way_out(hooks, monkeypatch):
    import sys
    out, err = sys.stdout, sys.stderr

    def ask(self, i):
        if step_names.append(i) or len(step_names) > 1:
            return 0, "", ""
        sys.stdout = sys.stderr = None
        time.sleep(1)
    step_names: list = []
    monkeypatch.setattr(chain._Run, "ask", ask)
    assert chain.chain(call("ls"), [limited("h_allow", 0.1), {"module": "h_refuse"}], None, limit=5) == (0, "", "")
    assert sys.stdout is out and sys.stderr is err and step_names == [0, 1, 0]


def test_a_refusal_on_the_way_out_counts(hooks):
    folder, marker = hooks
    (folder / "h_says_no.py").write_text("import sys, time\ndef main(argv=None):\n    try:\n        time.sleep(2)\n    except BaseException:\n"
                                         "        print('Blocked: seen in time', file=sys.stderr)\n        return 2\n    return 0\n")
    rc, _, err = chain.chain(call("ls"), [limited("h_says_no", 0.1), {"module": "h_allow"}], None, limit=5)
    assert rc == 2 and "seen in time" in err and ran(marker) == []


@pytest.mark.parametrize("where", ["share", "whole"])
def test_an_alarm_beside_the_step_neither_leaves_the_chain_nor_loses_a_refusal(hooks, monkeypatch, where):
    real = getattr(chain.Clock, where)

    def rings(self, *args):
        if where == "share":
            real(self, *args)
        if self._sharing:
            self._ring()
        real(self, *args)
    monkeypatch.setattr(chain.Clock, where, rings)
    rc, _, err = chain.chain(call("bad"), [limited("h_refuse", 3), {"module": "h_allow"}], None, limit=5)
    assert rc == 2 and err.startswith("Blocked:")


def test_an_alarm_of_something_else_ends_nothing():
    clock = chain.Clock(5)
    clock._ring()
    clock.stop()
    assert not clock.over and not clock.slow
