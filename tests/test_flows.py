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


SAFE_PATH = ["-P"] if sys.version_info >= (3, 11) else []  # the option is new in 3.11
GUARDS = {"tools": "Bash", "input": "ls|deploy push"}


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
    return {"log": str(tmp_path / "log.jsonl"), "flows": specs,
            "alarm": [{"tool": "Bash", "field": "urgent", "values": [True]},
                      {"tool": "Bash", "program": "notes-cli", "options": {"--urgent": ["true"]}}]}


def spec(name, mode="holds", **more):
    return {"function": f"{__name__}:{name}", "mode": mode, **more}


def bash(command, **more):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, **more}


def written(tmp_path):
    return [json.loads(line) for p in sorted(tmp_path.glob("log-????-??-??.jsonl")) for line in p.read_text().splitlines()]


def results(tmp_path):
    return [(x["flow"], x["result"]) for x in written(tmp_path)]


def test_counting_lets_the_call_pass_and_writes_no_word_of_it(tmp_path, capsys):
    assert flows.hook(config(tmp_path, a=spec("wrong_word", "counts")), bash("deploy secretword")) == 0
    assert capsys.readouterr().out == ""
    assert results(tmp_path) == [("a", "would_hold")]
    assert "secretword" not in json.dumps(written(tmp_path))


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
    flow = spec("breaks", broken=broken, when_broken=GUARDS)
    assert flows.hook(config(tmp_path, a=flow, b=spec("wrong_word")), bash("ls")) == code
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


def test_nothing_is_held_at_a_stop(tmp_path):
    specs = config(tmp_path, a={"function": f"{__name__}:always", "mode": "holds", "events": ["Stop"]})
    assert flows.hook(specs, {"hook_event_name": "Stop"}) == 0
    assert results(tmp_path) == []


def always(call):
    return flows.Hold("not yet")


def test_a_moment_needs_no_function(tmp_path):
    specs = config(tmp_path, w={"moment": {"command": r"\bsetnetwork\b"}, "say": "use the script", "mode": "holds"})
    assert flows.hook(specs, bash("setnetwork en0 x")) == 2
    assert flows.hook(specs, bash("echo hello")) == 0


def test_set_cases_and_past(tmp_path, capsys):
    path = tmp_path / "flows.json"
    path.write_text(json.dumps(config(tmp_path, a=spec("wrong_word"))))
    assert flows.main(["set", "a", "off", "--config", str(path)]) == 1  # no reason given
    assert flows.main(["set", "a", "off", "--why", "noisy", "--config", str(path)]) == 0
    change = json.loads((tmp_path / "log-changes.jsonl").read_text())
    assert (change["from"], change["to"], change["why"]) == ("holds", "off", "noisy")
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
    ran = subprocess.run([sys.executable, *SAFE_PATH, "-m", "claude_ops.hooks.flows", "--config", str(path)],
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


@pytest.mark.parametrize("outer, want", [(0.9, "held"), (0.21, "skipped")])
def test_a_flow_gets_what_an_outer_limit_leaves_and_is_skipped_when_nothing_is(tmp_path, outer, want):
    old = signal.signal(signal.SIGALRM, lambda *a: None)
    signal.setitimer(signal.ITIMER_REAL, outer)
    try:
        refusals, _, _ = flows.judge(config(tmp_path, h=spec("wrong_word", seconds=3)), bash("deploy"))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert bool(refusals) == (want == "held")
    assert ("h", "broken" if want == "skipped" else "held") in results(tmp_path)


def test_a_slow_flow_ends_before_an_outer_limit(tmp_path):
    rang = []
    old = signal.signal(signal.SIGALRM, lambda *a: rang.append(1))
    signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        flows.judge(config(tmp_path, s=spec("sleeps", seconds=3)), bash("deploy"))
        assert not rang
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert ("s", "broken") in results(tmp_path)


@pytest.mark.parametrize("command, code", [
    ("notes-cli tell --urgent true", 0), ("/usr/bin/notes-cli tell --urgent=true", 0),
    ("notes-cli tell --urgent false && deploy", 2), ("notes-cli tell --urgent true && deploy", 2),
    ("deploy --urgent true", 2), ("notes-cli tell \"$(deploy)\" --urgent true", 2)])
def test_an_alarm_from_a_command_counts_only_alone(tmp_path, command, code):
    specs = config(tmp_path, a={"moment": {"command": "deploy|notes-cli"}, "say": "not so", "mode": "holds"})
    assert flows.hook(specs, bash(command)) == code


def test_an_alarm_entry_without_a_tool_marks_nothing(tmp_path):
    specs = config(tmp_path, a=spec("wrong_word"))
    specs["alarm"] = [{"field": "urgent", "values": [True]}]
    call = bash("deploy")
    call["tool_input"]["urgent"] = True
    assert flows.hook(specs, call) == 2


def test_a_flow_that_holds_while_broken_has_no_override(tmp_path, capsys):
    specs = config(tmp_path, a=spec("breaks", broken="holds", when_broken=GUARDS))
    assert flows.hook(specs, bash("ls # meant so: x")) == 2
    assert "meant so" not in capsys.readouterr().err


def test_all_flows_of_a_call_share_one_limit(tmp_path):
    specs = config(tmp_path, a=spec("sleeps", seconds=1), b=spec("sleeps", seconds=1), h=spec("wrong_word"))
    specs["total_seconds"] = 0.3
    began = time.monotonic()
    flows.judge(specs, bash("deploy"))
    assert time.monotonic() - began < 0.8
    assert results(tmp_path) == [("a", "broken"), ("b", "broken"), ("h", "broken")]


def test_old_days_of_the_log_go_and_broken_lists_the_failed(tmp_path):
    old = tmp_path / "log-2000-01-01.jsonl"
    old.write_text("{}\n")
    flows.judge(config(tmp_path, a=spec("breaks")), {**bash("ls"), "session_id": "s1"})
    assert not old.exists() and written(tmp_path)[0]["session"] == "s1"
    assert flows.failed(str(tmp_path / "log.jsonl"))["a"] == {"times": 1, "last": written(tmp_path)[0]["at"], "broken": True}


def test_cases_knows_alarm_meant_and_broken(tmp_path, capsys):
    specs = config(tmp_path, a=spec("wrong_word"), x=spec("breaks"))
    table = tmp_path / "cases.jsonl"
    rows = [("a", {"command": "deploy # meant so: y"}, "meant"), ("a", {"command": "deploy", "urgent": True}, "alarm"),
            ("x", {"command": "ls"}, "broken")]
    table.write_text("".join(json.dumps({"flow": f, "input": i, "want": w}) + "\n" for f, i, w in rows))
    assert flows.run_cases(specs, str(table)) == 0, capsys.readouterr().out


def test_a_guard_later_in_the_chain_judges_the_new_form(tmp_path, capsys):
    specs = {**config(tmp_path, a=spec("to_killall")), "path": [str(Path(__file__).parent)]}
    (tmp_path / "flows.json").write_text(json.dumps(specs))
    steps = [{"module": "claude_ops.hooks.flows", "args": ["--config", str(tmp_path / "flows.json")], "tools": "Bash"},
             {"module": "claude_ops.hooks.wide_kill", "tools": "Bash"}]
    (tmp_path / "chain.json").write_text(json.dumps({"steps": steps}))
    source = str(Path(flows.__file__).parents[2])
    ran = subprocess.run([sys.executable, *SAFE_PATH, "-m", "claude_ops.hooks.chain", "--config", str(tmp_path / "chain.json"),
                          "--state", str(tmp_path / "state")], input=json.dumps(bash("stop-all")), text=True,
                         capture_output=True, env={**os.environ, "PYTHONPATH": source, "HOME": str(tmp_path)})
    assert ran.returncode == 2 and "killall" in ran.stderr


def to_killall(call):
    return flows.Hold("written anew", {**call.input, "command": "killall python3"}) if "stop-all" in call.command else None


@pytest.mark.parametrize("command, code", [
    ("notes-cli t --urgent true <(deploy)", 2), ("notes-cli t --urgent true >(deploy)", 2),
    ("notes-cli t --urgent true =(deploy)", 2), ('notes-cli t --urgent true "`deploy`"', 2),
    ("notes-cli t --urgent true <<E\n$(deploy)\nE", 2),
    ("notes-cli deploy --text 'costs $(y) and `z`' --urgent true", 0), ('notes-cli deploy --text "\\$(y)" --urgent true', 0)])
def test_an_alarm_holds_no_second_command(tmp_path, command, code):
    specs = config(tmp_path, a={"moment": {"command": "deploy"}, "say": "not so", "mode": "holds"})
    assert flows.hook(specs, bash(command)) == code


def test_counting_flows_cannot_use_up_the_time_of_one_that_holds(tmp_path):
    counting = {f"c{i}": spec("sleeps", "counts", seconds=1) for i in range(5)}
    specs = config(tmp_path, **counting, h=spec("wrong_word", broken="holds", when_broken=GUARDS))
    specs["total_seconds"] = 0.6
    assert flows.judge(specs, bash("deploy"))[0][0] == "h: add --dry"
    assert flows.judge(specs, bash("ls"))[0] == []


def test_a_total_that_is_no_number_stops_nothing(tmp_path):
    specs = config(tmp_path, a=spec("wrong_word"))
    for value in (None, "soon"):
        specs["total_seconds"] = value
        assert flows.hook(specs, bash("deploy")) == 2


def test_an_alarm_sees_the_command_after_an_ansi_quote(tmp_path):
    specs = config(tmp_path, a={"moment": {"command": "deploy"}, "say": "not so", "mode": "holds"})
    assert flows.hook(specs, bash("notes-cli t --urgent true $'it\\'s' $(deploy) 'x'")) == 2


@pytest.mark.parametrize("when_broken", [None, {"tools": "Bash"}, [{"tools": "Bash", "input": "ls"}, {}], "ls"])
def test_a_broken_flow_without_a_pattern_refuses_nothing_and_is_listed(tmp_path, when_broken):
    specs = config(tmp_path, a=spec("breaks", broken="holds", when_broken=when_broken))
    assert flows.hook(specs, bash("ls")) == 0
    assert flows.failed(str(tmp_path / "log.jsonl"))["a"]["broken"]


def test_a_broken_flow_refuses_only_the_calls_it_guards(tmp_path):
    flow = spec("sleeps", broken="holds", seconds=0.1, when_broken={"tools": "Bash", "input": "push"})
    assert flows.hook(config(tmp_path, a=flow), bash("git status")) == 0
    assert flows.hook(config(tmp_path, a=flow), bash("git push")) == 2


@pytest.mark.parametrize("command, code", [
    ('notes-cli t --urgent true --text "$(cat /tmp/a.txt)"', 0),
    ("notes-cli t --urgent true <<'E'\nsay $(deploy) and `x`\nE", 0),
    ("notes-cli t --urgent true  # see $(deploy)", 0),
    ('notes-cli t --urgent true --text "$(cat a)" "$(cat b)"', 2),
    ('notes-cli t --urgent true --text "$(cat a; deploy)"', 2),
    ('notes-cli t --urgent true "${(e)X}" deploy', 2),
    ("notes-cli t --urgent true *(e:deploy:)", 2)])
def test_an_alarm_may_take_its_text_from_a_file(tmp_path, command, code):
    specs = config(tmp_path, a={"moment": {"command": "notes-cli"}, "say": "not so", "mode": "holds"})
    assert flows.hook(specs, bash(command)) == code


def test_the_flows_of_a_call_share_one_reading_of_the_line(tmp_path, monkeypatch):
    reads = []
    real = flows.commandline.steps
    monkeypatch.setattr(flows.commandline, "steps", lambda *a: reads.append(a) or real(*a))
    specs = {**config(tmp_path, a=spec("reads"), b=spec("reads"), c=spec("reads")), "alarm": []}
    flows.judge(specs, bash("echo one"))
    assert len(reads) == 1


def reads(call):
    call.steps()


def takes_a_word(call):
    call.steps()[0][0]["words"].pop(0)


def sees_the_word(call):
    return flows.Hold("not so") if "deploy" in call.steps()[0][0]["words"] else None


def test_a_flow_cannot_change_what_the_next_one_reads(tmp_path):
    specs = config(tmp_path, a=spec("takes_a_word", "counts"), h=spec("sees_the_word"))
    assert flows.hook(specs, bash("deploy")) == 2


def test_a_list_of_patterns_guards_nothing_and_a_quoted_path_is_one_file(tmp_path):
    broken = spec("breaks", broken="holds", when_broken={"input": ["push"]})
    assert flows.hook(config(tmp_path, a=broken), bash("ls")) == 0
    flow = {"moment": {"command": "notes-cli"}, "say": "not so", "mode": "holds"}
    assert flows.hook(config(tmp_path, a=flow), bash('notes-cli t --urgent true --text "$(cat "/tmp/a.txt")"')) == 0


def test_a_flow_with_a_word_runs_only_when_the_call_holds_it(tmp_path):
    specs = config(tmp_path, a=spec("breaks", word="push"))
    flows.hook(specs, bash("git status"))
    assert results(tmp_path) == []
    flows.hook(specs, bash("git push"))
    assert results(tmp_path) == [("a", "broken")]


@pytest.mark.parametrize("command", ["ls\ndeploy", 'x "deploy"', "a\tdeploy"])
def test_a_word_is_searched_in_the_text_as_it_is(tmp_path, command):
    specs = config(tmp_path, a=spec("wrong_word", word=r"\bdeploy\b"))
    assert flows.hook(specs, bash(command)) == 2
    assert flows.outcome(specs, "a", bash(command))[0] == "held"
    assert flows.outcome(specs, "a", bash("ls"))[0] == "none"


def takes_the_rest(call):
    call.steps()[0][0]["env"]["A"] = "changed"


def sees_the_env(call):
    return flows.Hold("not so") if call.steps()[0][0]["env"].get("A") == "1" else None


def test_a_flow_cannot_change_any_part_of_a_read_line(tmp_path):
    specs = config(tmp_path, a=spec("takes_the_rest", "counts"), h=spec("sees_the_env"))
    assert flows.hook(specs, bash("A=1 deploy")) == 2


def test_the_search_for_a_word_has_the_flows_limit(tmp_path):
    specs = config(tmp_path, a=spec("wrong_word", word="(a+)+$", seconds=0.2))
    began = time.monotonic()
    flows.judge(specs, bash("a" * 60 + "!"))
    assert time.monotonic() - began < 5  # without the limit this search takes for ever
    assert results(tmp_path) == [("a", "broken")]


def slow_and_silent(call):
    time.sleep(0.25)


def test_counting_flows_that_find_nothing_use_up_their_half_only(tmp_path):
    counting = {f"c{i}": spec("slow_and_silent", "counts", seconds=0.4) for i in range(6)}
    specs = {**config(tmp_path, **counting, h=spec("wrong_word")), "total_seconds": 1.2}
    assert flows.judge(specs, bash("deploy"))[0][0] == "h: add --dry"


def test_loading_a_module_is_not_counted_against_the_flows_own_limit(tmp_path):
    (tmp_path / "slowload.py").write_text("import time\ntime.sleep(0.4)\nfrom claude_ops.hooks import flows\n\n"
                                          "def held(call):\n    return flows.Hold('not so')\n")
    specs = {**config(tmp_path, a={"function": "slowload:held", "mode": "holds", "seconds": 0.2}), "path": [str(tmp_path)]}
    (tmp_path / "f.json").write_text(json.dumps(specs))
    assert flows.hook(flows.load(str(tmp_path / "f.json")), bash("ls")) == 2


@pytest.mark.parametrize("extra", [{}, {"word": "nowhere"}])
def test_a_slow_import_of_a_counting_flow_leaves_time_for_a_holding_one(tmp_path, extra):
    (tmp_path / "verylate.py").write_text("import time\ntime.sleep(9)\n")
    specs = config(tmp_path, a={"function": "verylate:held", "mode": "counts", **extra}, h=spec("wrong_word"))
    (tmp_path / "f.json").write_text(json.dumps({**specs, "path": [str(tmp_path)], "total_seconds": 2}))
    assert flows.hook(flows.load(str(tmp_path / "f.json")), bash("deploy")) == 2


def test_the_flows_that_hold_run_first_and_a_skipped_one_is_logged(tmp_path):
    specs = config(tmp_path, c=spec("slow_and_silent", "counts", seconds=1), h=spec("wrong_word"))
    assert flows.judge({**specs, "total_seconds": 0.3}, bash("deploy"))[0][0] == "h: add --dry"
    flows.judge({**config(tmp_path, h=spec("wrong_word")), "total_seconds": -1}, bash("deploy"))
    rows = [json.loads(x) for f in tmp_path.glob("*.jsonl") for x in f.read_text().splitlines()]
    assert [(x["flow"], x.get("skipped")) for x in rows if "skipped" in x] == [("h", "holds")]


def test_the_flows_that_only_count_have_one_second_together(tmp_path):
    counting = {f"c{i}": spec("slow_and_silent", "counts", seconds=3) for i in range(8)}
    began = time.monotonic()
    flows.judge(config(tmp_path, **counting), bash("ls"))
    assert time.monotonic() - began < 2
    rows = [json.loads(x) for f in tmp_path.glob("*.jsonl") for x in f.read_text().splitlines()]
    assert rows and {x.get("skipped") for x in rows} <= {"counts", None} and any(x.get("skipped") for x in rows)


def test_the_flows_with_a_moment_read_a_line_once(tmp_path, monkeypatch):
    from claude_ops.hooks import rule_moments
    made = []
    real = rule_moments._readings
    monkeypatch.setattr(rule_moments, "_readings", lambda *a: made.append(a) or real(*a))
    one = {"moment": {"bare": "deploy"}, "say": "x", "mode": "counts"}
    flows.judge(config(tmp_path, a=one, b=one, c=one), bash("deploy now"))
    assert len(made) == 1 and [r for _, r in results(tmp_path)] == ["would_hold"] * 3


def turns_on(call):
    return flows.Hold("x", {**call.input, "run_in_background": True})


def test_a_change_of_another_field_is_read_anew(tmp_path):
    first = {"moment": {"input": "run_in_background: true"}, "say": "not so", "mode": "holds"}
    specs = config(tmp_path, a=first, b=spec("turns_on"), c=first)
    assert flows.judge(specs, bash("deploy"))[0][0] == "c: not so"


def once_config(tmp_path, **more):
    return config(tmp_path, a=spec("always", once=10), **more)


def asked(tmp_path, cfg, session="s1", command="deploy x", tool="send"):
    return flows.judge(cfg, {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command}, "session_id": session})[0]


def test_a_flow_can_hold_a_session_only_once(tmp_path):
    cfg = once_config(tmp_path)
    first = asked(tmp_path, cfg)
    assert first == ["a: not yet", "Repair it and send it again. It is held only once, so the next try goes out, also unchanged."]
    assert asked(tmp_path, cfg) == [] and asked(tmp_path, cfg, command="deploy y") == []     # also a repaired text with another fault
    assert asked(tmp_path, cfg, session="s2") == first                                      # another session has its own first time
    assert [r for _flow, r in results(tmp_path)] == ["held", "held_before", "held_before", "held"]


def test_two_flows_name_their_faults_together_and_count_as_one_hold(tmp_path):
    cfg = once_config(tmp_path, b=spec("always", once=10), c=spec("always"))
    assert len(asked(tmp_path, cfg)) == 3                                                   # c may hold again, so no promise is made
    assert [x.split(":")[0] for x in asked(tmp_path, cfg)] == ["c"]


def test_after_its_minutes_a_hold_comes_again(tmp_path):
    cfg = once_config(tmp_path)
    asked(tmp_path, cfg)
    log = next(tmp_path.glob("log-*.jsonl"))
    row = json.loads(log.read_text())
    now = flows.datetime.datetime.now().astimezone()
    for minutes, want in ((9, 0), (11, 2)):
        log.write_text(json.dumps({**row, "at": (now - flows.datetime.timedelta(minutes=minutes)).isoformat(timespec="seconds")}) + "\nno json\n[]\n")
        assert len(asked(tmp_path, cfg)) == want


def test_a_hold_before_midnight_is_found_in_the_log_of_that_day(tmp_path):
    cfg = once_config(tmp_path)
    asked(tmp_path, cfg)
    log = next(tmp_path.glob("log-*.jsonl"))
    now = flows.datetime.datetime.now().astimezone()
    yesterday = now.date() - flows.datetime.timedelta(days=1)
    log.rename(tmp_path / f"log-{yesterday}.jsonl")
    cfg["flows"]["a"]["once"] = 24 * 60
    assert asked(tmp_path, cfg) == []


@pytest.mark.parametrize("why", ["no session", "no folder", "a folder", "a long log", "no number", "two days", "broken"])
def test_when_nobody_can_know_the_call_goes_through(tmp_path, why):
    cfg, session = once_config(tmp_path), "s1"
    if why == "no session":
        session = ""
    elif why == "no folder":
        (tmp_path / "file").write_text("")
        cfg["log"] = str(tmp_path / "file" / "log.jsonl")                                     # cannot be written
    elif why == "a folder":
        os.mkdir(flows._day_file(cfg["log"], flows.datetime.date.today()))                   # cannot be read
    elif why == "a long log":
        now = flows.datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        line = json.dumps({"at": now, "session": "other", "flow": "a", "tool": "send", "result": "passed", "ms": 1}) + "\n"
        Path(flows._day_file(cfg["log"], flows.datetime.date.today())).write_text(line * (flows.LOG_TAIL // len(line) + 5))
    elif why == "broken":
        cfg["flows"]["a"] = spec("breaks", once=10, broken="holds", when_broken={"tools": "send", "input": "deploy"})
        assert asked(tmp_path, cfg) == []
        return
    else:
        cfg["flows"]["a"]["once"] = {"no number": "ten", "two days": 2880}[why]
    assert asked(tmp_path, cfg, session=session) == []
    cfg["flows"]["a"].pop("once")                                                             # without it the hold stays as it was
    assert asked(tmp_path, cfg, session=session) == ["a: not yet"]


def test_a_hold_of_another_kind_does_not_use_up_the_one_hold(tmp_path):
    cfg = once_config(tmp_path, g={"moment": {"command": "sed"}, "say": "use awk", "mode": "holds", "tools": "Bash"})
    cfg["flows"]["a"]["word"] = "notes-cli"
    assert asked(tmp_path, cfg, command="sed -n 1p f", tool="Bash")[0] == "g: use awk"
    assert asked(tmp_path, cfg, command="notes-cli send bad", tool="Bash")[0] == "a: not yet"
    assert asked(tmp_path, cfg, command="notes-cli send bad", tool="Bash") == []


def test_after_the_call_nobody_is_told_to_send_again(tmp_path):
    cfg = config(tmp_path, a=spec("always", once=10, events=["PostToolUse", "PreToolUse"]))
    call = {"tool_name": "send", "tool_input": {"command": "x"}, "session_id": "s1"}
    for _ in range(2):
        assert flows.judge(cfg, {**call, "hook_event_name": "PostToolUse"})[0] == ["a: not yet"]
    assert len(asked(tmp_path, cfg)) == 2                                                    # those words refused nothing


def test_a_cut_line_or_a_wrong_clock_hides_no_hold(tmp_path):
    cfg = once_config(tmp_path)
    log = Path(flows._day_file(cfg["log"], flows.datetime.date.today()))
    log.write_text('{"at":')
    assert asked(tmp_path, cfg) and asked(tmp_path, cfg) == []
    old = (flows.datetime.datetime.now().astimezone() - flows.datetime.timedelta(hours=1)).isoformat(timespec="seconds")
    with open(log, "a") as f:
        f.write(json.dumps({"at": old, "session": "s2", "flow": "a", "tool": "send", "result": "passed", "ms": 1}) + "\n")
    assert asked(tmp_path, cfg) == []


def test_the_switch_lets_no_guard_hold_only_once(tmp_path, capsys):
    path = tmp_path / "flows.json"
    path.write_text(json.dumps(config(tmp_path, a=spec("always", "counts", once=10, broken="holds"), b=spec("always", "counts", once=10))))
    switch = lambda flow, mode: flows.main(["set", flow, mode, "--why", "ready", "--config", str(path)])
    assert switch("a", "holds") == 1 and "second try" in capsys.readouterr().err
    assert json.loads(path.read_text())["flows"]["a"]["mode"] == "counts"
    assert switch("a", "off") == 0 and switch("b", "holds") == 0


def test_a_long_log_with_a_wrong_time_in_it_holds_nobody_twice(tmp_path):
    cfg = once_config(tmp_path)
    now = flows.datetime.datetime.now().astimezone()
    row = lambda minutes, **more: json.dumps({"at": (now - flows.datetime.timedelta(minutes=minutes)).isoformat(timespec="seconds"), "session": "s2",
                                              "flow": "a", "tool": "send", "result": "passed", "ms": 1, **more}) + "\n"
    log = Path(flows._day_file(cfg["log"], flows.datetime.date.today()))
    held, between = row(6, session="s1", result="held", once=True), row(5)
    log.write_text(held + between * (flows.LOG_TAIL // len(between) + 5) + row(60))
    assert asked(tmp_path, cfg) == []
    log.write_text(row(60) * (flows.LOG_TAIL // len(between) + 5) + between)                 # long, and read back far enough
    assert asked(tmp_path, cfg)[0] == "a: not yet"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_log_that_may_only_be_written_still_gets_its_line(tmp_path):
    cfg = config(tmp_path, a=spec("always"))
    log = Path(flows._day_file(cfg["log"], flows.datetime.date.today()))
    log.write_text("")
    log.chmod(0o200)
    assert asked(tmp_path, cfg) == ["a: not yet"]
    log.chmod(0o600)
    assert len(log.read_text().splitlines()) == 1


def test_a_replayed_call_names_the_conversation_it_came_from(tmp_path):
    use = {"timestamp": "2026-03-01T10:00:00Z", "cwd": "/work",
           "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "Bash", "input": {}}]}}
    (tmp_path / "one.jsonl").write_text("\n" + json.dumps(use) + "\n")
    (tmp_path / "one" / "subagents").mkdir(parents=True)
    use["message"]["content"][0]["id"] = "b"
    (tmp_path / "one" / "subagents" / "agent-x.jsonl").write_text(json.dumps(use) + "\n")
    calls = {c.get("agent_id"): c for c in flows.past_calls(str(tmp_path), "2026-03-01", "2026-03-02")}
    assert calls[None]["past_transcript"] == str(tmp_path / "one.jsonl") and calls[None]["transcript_lines"] == 2
    assert calls["x"]["transcript_lines"] == 1
    assert all("transcript_path" not in c for c in calls.values())   # a reader without a line limit gets nothing


def tagged(call):
    return flows.Hold("no", tag=call.settings.get("tag", "late"))


def test_the_log_and_the_sample_of_past_show_the_tag_of_a_hold(tmp_path, capsys):
    log = tmp_path / "log.jsonl"
    config = {"log": str(log), "flows": {"a": {"function": f"{__name__}:tagged", "mode": "holds"}}}
    payload = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "deploy"}}
    assert flows.judge(config, payload)[0][:1] == ["a: no"]
    config["flows"]["a"]["settings"] = {"tag": "Words of a call"}
    assert flows.judge(config, payload)[0] == []
    rows = [json.loads(line) for p in tmp_path.glob("log-*.jsonl") for line in p.read_text().splitlines()]
    assert [(x["result"], x.get("tag")) for x in rows] == [("held", "late"), ("broken", None)]
    del config["flows"]["a"]["settings"]
    (tmp_path / "one.jsonl").write_text(json.dumps({"timestamp": "2026-05-02T10:00:00Z", "cwd": "/", "message": {
        "role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "Bash",
                                          "input": {"command": "deploy"}}]}}) + "\n")
    flows.run_past(config, ["a"], str(tmp_path), "", "9999", 5, sys.stdout)
    assert json.loads(capsys.readouterr().out)["flows"]["a"]["sample"][0]["tag"] == "late"


def test_broken_says_how_each_flow_stands(tmp_path):
    log = str(tmp_path / "log.jsonl")
    flows.judge(config(tmp_path, a=spec("breaks"), b=spec("breaks")), bash("ls"))
    assert [flows.failed(log)[n]["broken"] for n in "ab"] == [True, True]
    flows.judge(config(tmp_path, a=spec("says_nothing")), bash("ls"))  # a run without an answer after a broken one
    assert results(tmp_path)[-1] == ("a", "ran") and flows.failed(log)["a"]["broken"] is False
    flows.judge(config(tmp_path, a=spec("says_nothing")), bash("ls"))
    assert results(tmp_path)[-1] == ("a", "ran") and len(results(tmp_path)) == 3  # and only that once a line
    next((tmp_path / "log-failing").glob("b-*")).unlink()
    assert flows.failed(log)["b"]["broken"] == "no line since"


def says_nothing(call):
    return None


def test_a_flow_that_never_ran_does_not_count_as_working(tmp_path):
    specs = config(tmp_path, a=spec("breaks", word="push"))
    flows.judge(specs, bash("git push"))
    flows.judge(specs, bash("ls"))
    assert results(tmp_path) == [("a", "broken")] and flows.failed(str(tmp_path / "log.jsonl"))["a"]["broken"] is True


@pytest.mark.parametrize("log", [5, "a\0b"])
def test_a_log_setting_that_cannot_be_used_keeps_every_refusal(log, tmp_path):
    settings = {**config(tmp_path, a=spec("wrong_word")), "log": log}
    assert flows.judge(settings, bash("deploy"))[0]
