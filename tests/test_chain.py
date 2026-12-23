"""The hook chain: several hooks in one interpreter, in order, refusing on the first refusal."""
import io
import json
import os
import stat
import subprocess
import sys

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
