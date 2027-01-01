"""The frame that runs many small checks: modes, one answer, alarms, the override, broken and slow flows."""
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from claude_ops.hooks import ending, flows


def wrong_word(call):
    if "deploy" not in call.command:
        return None
    if "--dry" in call.command:
        return flows.Pass()
    return flows.Hold("add --dry")


def rewrite(call):
    return flows.Hold("added -n", {**call.input, "command": call.command + " -n"}) if "sync" in call.command else None


def breaks(call):
    raise RuntimeError("x")


def sleeps(call):
    time.sleep(2)


def config(tmp_path, **specs):
    return {"log": str(tmp_path / "log.jsonl"), "alarm": [{"field": "urgent", "values": [True]}], "flows": specs}


def spec(name, mode="holds", **more):
    return {"function": f"{__name__}:{name}", "mode": mode, **more}


def bash(command, **more):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, **more}


def results(tmp_path):
    path = tmp_path / "log.jsonl"
    return [(x["flow"], x["result"]) for x in map(json.loads, path.read_text().splitlines())] if path.exists() else []


def test_counting_lets_the_call_pass_and_writes_no_word_of_it(tmp_path, capsys):
    assert flows.hook(config(tmp_path, a=spec("wrong_word", "counts")), bash("deploy secretword")) == 0
    assert capsys.readouterr().out == ""
    assert results(tmp_path) == [("a", "would_hold")]
    assert "secretword" not in (tmp_path / "log.jsonl").read_text()


def test_all_faults_of_a_call_come_in_one_refusal(tmp_path, capsys):
    assert flows.hook(config(tmp_path, a=spec("wrong_word"), b=spec("wrong_word")), bash("deploy")) == 2
    err = capsys.readouterr().err
    assert err.startswith("Blocked: ") and "a: add --dry" in err and "b: add --dry" in err


def test_a_call_that_is_no_moment_leaves_no_line(tmp_path):
    assert flows.hook(config(tmp_path, a=spec("wrong_word")), bash("ls")) == 0
    assert results(tmp_path) == []
    flows.hook(config(tmp_path, a=spec("wrong_word")), bash("deploy --dry"))
    assert results(tmp_path) == [("a", "passed")]


def test_two_rewrites_build_on_each_other(tmp_path, capsys):
    assert flows.hook(config(tmp_path, a=spec("rewrite"), b=spec("rewrite")), bash("sync")) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["updatedInput"]["command"] == "sync -n -n"


def test_an_alarm_is_never_held(tmp_path):
    call = bash("deploy")
    call["tool_input"]["urgent"] = True
    assert flows.hook(config(tmp_path, a=spec("wrong_word")), call) == 0
    assert results(tmp_path) == [("a", "alarm")]


@pytest.mark.parametrize("command, code", [("deploy  # meant so: the test server", 0), ("deploy '# meant so: x'", 2),
                                           ("deploy # meant so:", 2)])
def test_the_override_is_a_real_comment_with_a_reason(tmp_path, command, code):
    assert flows.hook(config(tmp_path, a=spec("wrong_word")), bash(command)) == code


@pytest.mark.parametrize("broken, code", [("passes", 0), ("holds", 2)])
def test_a_broken_flow_passes_or_holds_as_its_settings_say(tmp_path, broken, code):
    assert flows.hook(config(tmp_path, a=spec("breaks", broken=broken), b=spec("wrong_word")), bash("ls")) == code
    assert ("a", "broken") in results(tmp_path)


def test_a_slow_flow_is_ended_and_an_outer_timer_stays(tmp_path):
    old = signal.signal(signal.SIGALRM, lambda *a: None)
    signal.setitimer(signal.ITIMER_REAL, 30)
    try:
        flows.hook(config(tmp_path, a=spec("sleeps", seconds=0.1)), bash("ls"))
        assert 28 < signal.getitimer(signal.ITIMER_REAL)[0] <= 30
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert results(tmp_path) == [("a", "broken")]


def test_a_stop_is_held_once(tmp_path, capsys):
    specs = config(tmp_path, a={"function": f"{__name__}:always", "mode": "holds", "events": ["Stop"]})
    assert flows.hook(specs, {"hook_event_name": "Stop"}) == 2
    assert flows.hook(specs, {"hook_event_name": "Stop", "stop_hook_active": True}) == 0
    assert [r for _, r in results(tmp_path)] == ["held", "gave_up"]


def always(call):
    return flows.Hold("not yet")


def test_a_moment_needs_no_function(tmp_path):
    specs = config(tmp_path, w={"moment": {"command": r"\bsetnetwork\b"}, "say": "use the script", "mode": "holds"})
    assert flows.hook(specs, bash("setnetwork en0 x")) == 2
    assert flows.hook(specs, bash("echo hello")) == 0


def test_set_cases_and_past(tmp_path, capsys):
    path = tmp_path / "flows.json"
    path.write_text(json.dumps(config(tmp_path, a=spec("wrong_word"))))
    assert flows.main(["set", "a", "off", "--config", str(path)]) == 0
    assert flows.load(str(path))["flows"]["a"]["mode"] == "off"
    cases = tmp_path / "cases.jsonl"
    cases.write_text("".join(json.dumps({"flow": "a", "input": {"command": c}, "want": w}) + "\n"
                             for c, w in [("deploy", "held"), ("deploy --dry", "passed"), ("ls", "none")]))
    assert flows.main(["cases", str(cases), "--config", str(path)]) == 0
    block = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "deploy now"}}
    line = json.dumps({"timestamp": "2026-05-02T10:00:00Z", "message": {"content": [block]}})
    (tmp_path / "talk.jsonl").write_text(line + "\n" + line + "\n")
    capsys.readouterr()
    assert flows.main(["past", "--config", str(path), "--root", str(tmp_path), "--since", "2026-05-01"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["calls"] == 1 and out["flows"]["a"]["held"] == 1 and out["flows"]["a"]["sample"][0]["old"] == "deploy now"


def test_unreadable_settings_count_as_not_judged(tmp_path, monkeypatch):
    path = tmp_path / "flows.json"
    path.write_text("[")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("ls"))))
    assert isinstance(flows.main(["--config", str(path)]), ending.Unjudged)


def test_run_as_a_program_the_answers_of_a_function_are_still_known(tmp_path):
    (tmp_path / "mine.py").write_text("from claude_ops.hooks import flows\n\ndef fine(call):\n    return flows.Pass()\n")
    path = tmp_path / "flows.json"
    path.write_text(json.dumps({"log": str(tmp_path / "log.jsonl"), "path": [str(tmp_path)],
                                "flows": {"a": {"function": "mine:fine", "mode": "holds"}}}))
    source = str(Path(flows.__file__).parents[2])
    ran = subprocess.run([sys.executable, "-P", "-m", "claude_ops.hooks.flows", "--config", str(path)],
                         input=json.dumps(bash("ls")), text=True, capture_output=True,
                         env={**os.environ, "PYTHONPATH": source})
    assert (ran.returncode, ran.stderr) == (0, "")
    assert results(tmp_path) == [("a", "passed")]


def test_past_replays_the_end_of_each_turn(tmp_path, capsys):
    def line(role, content):
        return json.dumps({"timestamp": "2026-05-02T10:00:00Z", "message": {"role": role, "content": content}})

    said = [{"type": "text", "text": "done"}]
    (tmp_path / "talk.jsonl").write_text("\n".join([line("user", "go"), line("assistant", said), line("user", "more"),
                                                    line("assistant", said)]) + "\n")
    path = tmp_path / "flows.json"
    path.write_text(json.dumps(config(tmp_path, a={"function": f"{__name__}:always", "events": ["Stop"]})))
    assert flows.main(["past", "--config", str(path), "--root", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["flows"]["a"]["held"] == 2
    assert sorted(x["at"].rsplit(":", 1)[1] for x in out["flows"]["a"]["sample"]) == ["2", "4"]


def test_a_flow_can_refuse_the_override(tmp_path, capsys):
    command = bash("deploy # meant so: a trial")
    assert flows.hook(config(tmp_path, a=spec("wrong_word"), b=spec("wrong_word", meant=False)), command) == 2
    err = capsys.readouterr().err
    assert "b: add --dry" in err and "a: add" not in err and "meant so" not in err
    assert flows.hook(config(tmp_path, a=spec("wrong_word")), bash("deploy")) == 2
    assert "meant so" in capsys.readouterr().err


def noisy(call):
    print("debug")
    print("debug", file=sys.stderr)


def text_answer(call):
    return "no"


def leaves(call):
    sys.exit(0)


def edits(call):
    call.input["command"] += " --changed"


def swallows(call):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        try:
            time.sleep(0.05)
        except:  # noqa: E722
            pass


@pytest.mark.parametrize("other", [spec("noisy", "counts"), spec("text_answer", "counts"), spec("leaves", "counts"),
                                   spec("wrong_word", "counts", tools="Bash("), spec("breaks", "counts"),
                                   {"moment": {"command": "("}, "say": "x"}, "not an object",
                                   spec("rewrite", settings="x")])
def test_a_faulty_flow_takes_nothing_from_the_others(tmp_path, capsys, other):
    assert flows.hook(config(tmp_path, a=other, h=spec("wrong_word")), bash("deploy")) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err.startswith("Blocked: ") and "h: add --dry" in out.err
    assert not ending.faulted()


def test_a_flow_changes_only_its_own_copy(tmp_path):
    call = bash("ls")
    flows.hook(config(tmp_path, a=spec("edits")), call)
    assert call["tool_input"]["command"] == "ls"


def test_a_broken_flow_lets_a_turn_end(tmp_path):
    specs = config(tmp_path, a=spec("breaks", broken="holds", events=["Stop"]))
    assert flows.hook(specs, {"hook_event_name": "Stop"}) == 2
    assert flows.hook(specs, {"hook_event_name": "Stop", "stop_hook_active": True}) == 0


@pytest.mark.parametrize("command, code", [
    ("cat > n <<'EOF'\n# meant so: example\nEOF\ndeploy", 2),
    ("git commit -m 'x # meant so: x' && deploy # meant so: y", 0),
    ("cat <<EOF\ndon't\nEOF\ndeploy # meant so: y", 0),
    ("deploy;# meant so: y", 0)])
def test_the_override_is_read_as_the_shell_reads(tmp_path, command, code):
    assert flows.hook(config(tmp_path, a=spec("wrong_word")), bash(command)) == code


def test_the_chains_timer_is_back_when_a_flow_swallows_the_frames(tmp_path):
    rang = []
    old = signal.signal(signal.SIGALRM, lambda *a: rang.append(time.monotonic()))
    began = time.monotonic()
    try:
        signal.setitimer(signal.ITIMER_REAL, 1.0)
        flows.judge(config(tmp_path, a=spec("swallows", seconds=0.2)), bash("ls"))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert rang and rang[0] - began < 2
    assert results(tmp_path) == [("a", "broken")]


def test_no_flow_starts_that_an_outer_limit_would_cut(tmp_path):
    old = signal.signal(signal.SIGALRM, lambda *a: None)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        refusals, _, _ = flows.judge(config(tmp_path, h=spec("wrong_word", seconds=0.1), s=spec("sleeps", seconds=1)),
                                     bash("deploy"))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert refusals[0] == "h: add --dry"
    assert ("s", "broken") in results(tmp_path)
