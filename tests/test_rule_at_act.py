"""rule_at_act: the rules a call must have read before it goes on, given once per session and refused until then."""
import io
import json
import os
import random
import re
import string
import subprocess
import time

import pytest

from claude_ops.hooks import chain, ending, rule_at_act

RULES = {"a": "Use the sandbox."}
MOMENTS = [{"name": "push", "bare": r"\bgit push\b", "rules": ["a"]}]
LONG = "".join(random.Random(7).choice(string.ascii_letters) for _ in range(70_000))
MEDIUM = "".join(random.Random(8).choice(string.ascii_letters) for _ in range(20_000))
HEADING = re.compile(r"=== rule (\w+)(?:, letters (\d+) to (\d+) of (\d+))? ===\n")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_STATE", str(tmp_path / "own-state"))
    return tmp_path


@pytest.fixture()
def say(monkeypatch, capsys):
    def go(cfg, payload, *argv):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        args = [] if cfg is None else ["--config", str(cfg)]
        rc = rule_at_act.main([*args, *argv])
        said = capsys.readouterr()
        return rc, said.out, said.err
    return go


def setup(tmp, rules=RULES, moments=MOMENTS, front=()):
    (tmp / "all.md").write_text("All the rules.\n")
    (tmp / "rules.json").write_text(json.dumps(rules))
    cfg = tmp / "settings.json"
    cfg.write_text(json.dumps({"rules": str(tmp / "rules.json"), "whole": str(tmp / "all.md"),
                               "front": list(front), "moments": moments}))
    return cfg


def call(command="ls", session="s-1", **extra):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
            "cwd": "/", "session_id": session, **extra}


def push(session="s-1", command="git push origin main", **extra):
    return call(command, session, **extra)


def started(session, source):
    return {"hook_event_name": "SessionStart", "source": source, "session_id": session}


def slices(text):
    """(rule id, body, first letter, last letter, letters of the rule) for each slice shown in `text`."""
    found = []
    for m in HEADING.finditer(text):
        ident, a, b, total = m.groups()
        begin = m.end()
        size = int(b) - int(a) + 1 if a else text.index("\n", begin) - begin
        assert text[begin + size] == "\n"
        body = text[begin:begin + size]
        found.append((ident, body, a and int(a), b and int(b), total and int(total)))
    return found


def log_rows(world):
    path = world / "state" / "rule-at-act.jsonl"
    return path.read_text() if path.exists() else ""


def test_the_same_push_is_refused_once_then_passes(world, say):
    cfg = setup(world)
    rc, _, err = say(cfg, push())
    assert rc == 2 and err.startswith("Blocked:") and "Use the sandbox." in err
    assert "as it is" in err.rstrip().splitlines()[-1]
    assert say(cfg, push()) == (0, "", "")


def test_a_command_that_is_no_push_passes_at_once(world, say):
    cfg = setup(world)
    assert say(cfg, call("ls")) == (0, "", "")
    assert not (world / "state").exists()


def test_a_push_in_quotes_passes_with_bare(world, say):
    cfg = setup(world)
    assert say(cfg, push(command='echo "git push"')) == (0, "", "")


def test_a_push_in_quotes_is_refused_with_command(world, say):
    cfg = setup(world, moments=[{"name": "push", "command": r"\bgit push\b", "rules": ["a"]}])
    rc, _, err = say(cfg, push(command='echo "git push"'))
    assert rc == 2 and err.startswith("Blocked:")


def test_a_long_rule_comes_in_three_parts_then_passes(world, say):
    cfg = setup(world, rules={"a": LONG})
    bodies = []
    done = 0
    for part in (1, 2, 3):
        rc, _, err = say(cfg, push())
        assert rc == 2 and err.startswith("Blocked:")
        assert f"part {part} of 3" in err
        # the heading counts toward the limit, so each slice is shorter than 30,000 letters
        assert len(err) <= 30_000
        ident, body, start, end, total = slices(err)[0]
        assert ident == "a" and total == 70_000
        assert start == done + 1 and end == done + len(body)
        done = end
        bodies.append(body)
    assert done == 70_000
    assert say(cfg, push())[0] == 0
    assert "".join(bodies) == LONG


@pytest.mark.parametrize("source", ["compact", "clear"])
def test_after_a_compaction_or_a_clear_the_rule_is_refused_again(world, say, source):
    cfg = setup(world)
    assert say(cfg, push())[0] == 2
    assert say(cfg, push())[0] == 0
    assert say(cfg, started("s-1", source))[0] == 0
    assert say(cfg, push())[0] == 2


@pytest.mark.parametrize("source", ["resume", "startup"])
def test_after_a_resume_or_a_startup_the_rule_is_not_refused_again(world, say, source):
    cfg = setup(world)
    assert say(cfg, push())[0] == 2
    assert say(cfg, started("s-1", source))[0] == 0
    assert say(cfg, push()) == (0, "", "")


def test_a_compaction_empties_the_list_even_when_the_settings_are_broken(world, say):
    cfg = setup(world)
    assert say(cfg, push())[0] == 2
    assert say(cfg, push())[0] == 0
    cfg.write_text("{not json")
    assert say(cfg, started("s-1", "compact"))[0] == 0
    cfg = setup(world)
    assert say(cfg, push())[0] == 2


def test_a_helper_is_refused_although_the_session_had_the_rule(world, say):
    cfg = setup(world)
    assert say(cfg, push("s-1"))[0] == 2
    assert say(cfg, push("s-1"))[0] == 0
    assert say(cfg, push("s-1", agent_id="a1"))[0] == 2


def test_a_helper_refused_first_does_not_give_the_session_the_rule(world, say):
    cfg = setup(world)
    assert say(cfg, push("s-2", agent_id="h1"))[0] == 2
    assert say(cfg, push("s-2"))[0] == 2


def test_a_rule_in_front_is_never_brought(world, say):
    cfg = setup(world, front=["a"])
    assert say(cfg, push()) == (0, "", "")


def test_a_prompt_gets_the_start_of_a_long_rule_and_the_next_call_the_rest(world, say):
    cfg = setup(world, rules={"long": MEDIUM}, moments=[{"name": "ask", "prompt": r"\bdeploy\b", "rules": ["long"]}])
    rc, out, _ = say(cfg, {"hook_event_name": "UserPromptSubmit", "prompt": "deploy now", "session_id": "p-1"})
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert rc == 0 and len(ctx) <= 9_000
    # nothing was refused by the prompt, so the log stays empty
    assert log_rows(world) == ""
    rc, _, err = say(cfg, call("ls", "p-1"))
    assert rc == 2 and err.startswith("Blocked:")
    assert "".join(body for _, body, *_ in slices(ctx) + slices(err)) == MEDIUM


def test_a_refusal_logs_the_moment_the_rule_and_the_name_but_no_word_of_the_command(world, say):
    cfg = setup(world)
    transcript = world / "t.jsonl"
    transcript.write_text(json.dumps({"customTitle": "release-work"}) + "\n")
    rc, _, _ = say(cfg, push(command="git push origin hushbranch", transcript_path=str(transcript)))
    assert rc == 2
    text = log_rows(world)
    rows = [json.loads(line) for line in text.splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert {"at", "moments", "rules"} <= row.keys()
    assert row["name"] == "release-work"
    assert "push" in json.dumps(row["moments"]) and "a" in row["rules"]
    assert "hushbranch" not in text and "origin" not in text


def test_a_refusal_without_a_custom_title_has_no_name(world, say):
    cfg = setup(world)
    assert say(cfg, push())[0] == 2
    rows = [json.loads(line) for line in log_rows(world).splitlines()]
    assert len(rows) == 1 and "name" not in rows[0]


def test_a_call_that_passes_leaves_no_log_line(world, say):
    cfg = setup(world)
    assert say(cfg, call("ls")) == (0, "", "")
    assert log_rows(world) == ""


def test_broken_settings_refuse_once_then_are_unjudged_and_each_logs(world, say):
    cfg = setup(world)
    cfg.write_text("{ broken")
    rc1, _, err1 = say(cfg, push(), "--whole", str(world / "all.md"))
    assert rc1 == 2 and "settings.json" in err1 and "all.md" in err1
    n1 = len(log_rows(world).splitlines())
    rc2, _, _ = say(cfg, push(), "--whole", str(world / "all.md"))
    n2 = len(log_rows(world).splitlines())
    rc3, _, _ = say(cfg, push(), "--whole", str(world / "all.md"))
    n3 = len(log_rows(world).splitlines())
    assert isinstance(rc2, ending.Unjudged) and rc2 == 0
    assert isinstance(rc3, ending.Unjudged) and rc3 == 0
    assert n1 >= 1 and n2 > n1 and n3 > n2


def test_a_missing_rules_file_names_the_whole_file_and_is_unjudged(world, say):
    cfg = setup(world)
    (world / "rules.json").unlink()
    rc1, _, err1 = say(cfg, push())
    assert rc1 == 2 and "all.md" in err1
    rc2, _, _ = say(cfg, push())
    rc3, _, _ = say(cfg, push())
    assert isinstance(rc2, ending.Unjudged) and rc2 == 0
    assert isinstance(rc3, ending.Unjudged) and rc3 == 0


def test_broken_settings_without_whole_refuse_once_without_read_words(world, say):
    cfg = setup(world)
    cfg.write_text("{ broken")
    rc1, _, err1 = say(cfg, push())
    assert rc1 == 2 and "settings.json" in err1
    assert "Read " not in err1 and "follow it" not in err1
    assert err1.splitlines()[-1].endswith("may be sent again as it is.")
    rc2, out2, err2 = say(cfg, push())
    assert isinstance(rc2, ending.Unjudged) and rc2 == 0


def test_two_moments_on_one_push_with_the_first_lacking_rules(world, say):
    moments = [{"name": "first", "bare": r"\bgit push\b"},
               {"name": "second", "bare": r"\bgit push\b", "rules": ["a"]}]
    cfg = setup(world, moments=moments)
    rc1, _, err1 = say(cfg, push())
    assert rc1 == 2
    assert "=== rule a ===" in err1 and "Use the sandbox." in err1
    assert say(cfg, push()) == (0, "", "")
    rc2, out2, err2 = say(cfg, {}, "--try", json.dumps(push(session="s-2")))
    assert rc2 == 0
    assert out2 == "first: no rule\nsecond: a\nWould bring now: a\n"


def test_a_long_rule_replaced_by_a_short_one_is_given_whole(world, say):
    moments = [{"name": "push", "bare": r"\bgit push\b", "rules": ["a"]},
               {"name": "ls", "bare": r"\bls\b", "rules": ["a"]}]
    cfg = setup(world, rules={"a": LONG}, moments=moments)
    rc1, _, _ = say(cfg, push())
    assert rc1 == 2
    cfg = setup(world, rules={"a": "Use the sandbox."}, moments=moments)
    rc2, _, err2 = say(cfg, call("ls"))
    assert rc2 == 2 and "Use the sandbox." in err2
    assert say(cfg, call("ls")) == (0, "", "")


def test_without_a_config_and_no_default_file_nothing_is_said(world, say):
    assert say(None, push()) == (0, "", "")


def test_a_missing_rule_file_is_named_and_the_other_rule_still_comes(world, say):
    cfg = setup(world, rules={"a": "Use the sandbox."},
                moments=[{"name": "push", "bare": r"\bgit push\b", "rules": ["a", "b"]}])
    rc, _, err = say(cfg, push())
    assert rc == 2
    assert "all.md" in err
    assert "=== rule a ===" in err and "Use the sandbox." in err


def test_an_unrecordable_refusal_is_not_refused_and_names_the_rule(world, say):
    cfg = setup(world)
    (world / "state").write_text("x")
    for _ in range(3):
        rc, out, err = say(cfg, push())
        assert rc == 0
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert re.search(r"\ba\b", ctx)


def test_try_prints_the_moment_and_the_rule_and_leaves_no_file(world, say, capsys):
    cfg = setup(world)
    before = set(world.rglob("*"))
    rc = rule_at_act.main(["--config", str(cfg), "--try", json.dumps(push())])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == "push: a\nWould bring now: a\n"
    assert set(world.rglob("*")) == before
    assert say(cfg, push())[0] == 2


def test_try_with_a_call_that_is_no_moment_brings_nothing(world, capsys):
    cfg = setup(world)
    rc = rule_at_act.main(["--config", str(cfg), "--try", json.dumps(call("ls"))])
    assert rc == 0
    assert capsys.readouterr().out == "Would bring nothing now.\n"


def check(capsys, cfg, whole="all.md"):
    argv = ["--config", str(cfg), "--check"]
    if whole is not None:
        argv += ["--whole", str(cfg.parent / whole)]
    rc = rule_at_act.main(argv)
    said = capsys.readouterr()
    return rc, said.out + said.err


def test_check_passes_good_settings(world, capsys):
    cfg = setup(world)
    assert check(capsys, cfg)[0] == 0


def test_check_without_whole_fails_and_names_it(world, capsys):
    cfg = setup(world)
    rc, text = check(capsys, cfg, whole=None)
    assert rc == 1 and "--whole" in text


def test_check_with_a_missing_whole_file_names_that_file(world, capsys):
    cfg = setup(world)
    rc, text = check(capsys, cfg, whole="missing.md")
    assert rc == 1 and "missing.md" in text


def test_check_with_a_missing_settings_whole_names_that_file(world, capsys):
    cfg = setup(world)
    cfg.write_text(json.dumps({"rules": str(world / "rules.json"), "whole": str(world / "gone.md"),
                               "front": [], "moments": MOMENTS}))
    rc, text = check(capsys, cfg, whole="all.md")
    assert rc == 1 and "gone.md" in text


def test_check_names_a_rule_without_a_moment(world, capsys):
    cfg = setup(world, rules={"a": "Use the sandbox.", "orphan": "Unused."})
    rc, text = check(capsys, cfg)
    assert rc == 1 and "orphan" in text


def test_check_names_a_moment_without_a_rule(world, capsys):
    cfg = setup(world, moments=[{"name": "push", "bare": r"\bgit push\b", "rules": ["ghost"]}])
    rc, text = check(capsys, cfg)
    assert rc == 1 and "ghost" in text


def test_check_names_a_broken_pattern(world, capsys):
    cfg = setup(world, moments=[{"name": "push", "bare": "(", "rules": ["a"]}])
    rc, text = check(capsys, cfg)
    assert rc == 1 and "push" in text


def test_a_push_is_refused_with_no_process(world, say, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("no process")
    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(os, "fork", boom)
    cfg = setup(world)
    rc, _, err = say(cfg, push())
    assert rc == 2 and err.startswith("Blocked:")


def test_the_fastest_of_five_file_matches_takes_under_50_ms(world, monkeypatch, capsys):
    rules = {f"r{i}": f"Rule {i} text." for i in range(200)}
    moments = [{"name": f"m{i}", "bare": rf"\bunused{i}\b", "rules": [f"r{i}"]} for i in range(39)]
    moments.append({"name": "files", "files": r"notes\.txt$", "rules": ["r199"]})
    cfg = setup(world, rules=rules, moments=moments)
    timings = []
    for i in range(5):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call("echo x > notes.txt", f"t-{i}"))))
        start = time.process_time()
        rc = rule_at_act.main(["--config", str(cfg)])
        timings.append(time.process_time() - start)
        capsys.readouterr()
        assert rc == 2
    assert min(timings) < 0.05


# The slow modules that this hook can do without. argparse, ast and subprocess come with the modules it shares with other hooks.
HEAVY = {"dataclasses", "inspect", "shutil", "tempfile", "claude_ops.hooks.helper_acts",
         "claude_ops.hooks.protected_checkouts"}


def test_a_real_call_loads_no_heavy_module(world):
    # What makes a hook slow is what it loads, and that is the same on a busy machine. A time is not.
    import sys

    cfg = setup(world)
    transcript = world / "transcript.jsonl"
    # Each refusal reads the transcript too, so the real call must carry one.
    transcript.write_text("\n".join(json.dumps(row) for row in [
        {"type": "user", "message": "git push origin main"},
        {"type": "custom-title", "customTitle": "push-demo"},
    ]) + "\n")
    src = os.path.dirname(os.path.dirname(os.path.dirname(rule_at_act.__file__)))
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "from claude_ops.hooks import rule_at_act\n"
        "rc = rule_at_act.main(sys.argv[1:])\n"
        "print(rc, *sorted(set(sys.modules) - before))\n"
    )
    run = subprocess.run([sys.executable, "-S", "-c", code, "--config", str(cfg)], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": src},
                         input=json.dumps(push("t-1", transcript_path=str(transcript))))
    assert run.returncode == 0, run.stderr
    rc, *loaded = run.stdout.split()
    assert rc == "2" and "Blocked:" in run.stderr
    assert "claude_ops.hooks.rule_moments" in loaded
    assert not HEAVY & set(loaded), sorted(HEAVY & set(loaded))


def said_in(path, *messages):
    """A transcript with one line for each tool call, the way Claude Code writes it: (message id, call id)."""
    path.write_text("".join(json.dumps({"type": "assistant", "message": {"id": m, "content": [
        {"type": "tool_use", "id": c, "name": "Bash", "input": {}}]}}) + "\n" for m, c in messages))
    return str(path)


def test_a_second_call_of_the_same_message_is_refused_too(world, say):
    cfg = setup(world)
    seen = {"transcript_path": said_in(world / "t.jsonl", ("m1", "c1"), ("m1", "c2"))}
    assert say(cfg, push(tool_use_id="c1", **seen))[0] == 2
    rc, _, err = say(cfg, push(tool_use_id="c2", **seen))
    assert rc == 2 and err.startswith("Blocked:") and "same message" in err and "(a)" in err
    # another call of that message that needs no rule goes on
    assert say(cfg, call("ls", tool_use_id="c2", **seen))[0] == 0


def test_the_next_message_passes_at_once(world, say):
    cfg = setup(world)
    seen = {"transcript_path": said_in(world / "t.jsonl", ("m1", "c1"), ("m2", "c2"))}
    assert say(cfg, push(tool_use_id="c1", **seen))[0] == 2
    assert say(cfg, push(tool_use_id="c2", **seen)) == (0, "", "")


def test_the_same_message_counts_long_after_the_first_refusal(world, say, monkeypatch):
    # the first calls of a message can run for minutes before the last one starts
    cfg = setup(world)
    seen = {"transcript_path": said_in(world / "t.jsonl", ("m1", "c1"), ("m1", "c2"))}
    assert say(cfg, push(tool_use_id="c1", **seen))[0] == 2
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 600)
    assert say(cfg, push(tool_use_id="c2", **seen))[0] == 2


def test_without_a_transcript_only_a_call_right_after_counts_as_the_same_message(world, say, monkeypatch):
    cfg = setup(world)
    assert say(cfg, push(tool_use_id="c1"))[0] == 2
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 0.5)
    assert say(cfg, push(tool_use_id="c2"))[0] == 2
    monkeypatch.setattr(time, "time", lambda: now + 3)
    assert say(cfg, push(tool_use_id="c2")) == (0, "", "")


def test_the_chain_refuses_the_first_time_and_passes_the_second(world):
    cfg = setup(world)
    step = {"module": "claude_ops.hooks.rule_at_act", "args": ["--config", str(cfg)]}
    raw = json.dumps(push())
    rc, _, err = chain.chain(raw, [step], str(world / "chain"))
    assert rc == 2 and err.startswith("Blocked:")
    rc, _, _ = chain.chain(raw, [step], str(world / "chain"))
    assert rc == 0

def test_a_changed_rule_stops_the_call_again(world, say):
    cfg = setup(world)
    assert say(cfg, push())[0] == 2
    assert say(cfg, push())[0] == 0
    (world / "rules.json").write_text(json.dumps({"a": "Use the sandbox, and say so."}))
    rc, _, err = say(cfg, push())
    assert rc == 2 and "Use the sandbox, and say so." in err
    assert say(cfg, push())[0] == 0


READ = "Run the whole test suite in a clean checkout before every release."


def with_skill(folder, text=READ):
    path = folder / "skill.jsonl"
    content = [{"type": "text", "text": "Base directory for this skill: /skills/release\n\n" + text}]
    rows = [{"type": "user", "isMeta": True, "isSidechain": False, "uuid": "1", "parentUuid": None,
             "message": {"role": "user", "content": content}},
            {"type": "assistant", "isSidechain": False, "uuid": "2", "parentUuid": "1",
             "message": {"id": "m-later", "content": []}}]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return str(path)


def test_a_rule_an_opened_skill_holds_does_not_stop_the_call(world, say):
    cfg = setup(world, rules={"a": READ})
    assert say(cfg, push(transcript_path=with_skill(world))) == (0, "", "")
    rows = [json.loads(row) for row in log_rows(world).splitlines()]
    assert [(r["moments"], r["seen"]) for r in rows] == [(["push"], ["a"])]
    # it is recorded, so it does not come when the transcript can no longer be read
    assert say(cfg, push()) == (0, "", "")


def test_only_the_rules_no_skill_holds_come(world, say):
    cfg = setup(world, rules={"a": READ, "b": "Tell the person what was released."},
                moments=[{"name": "push", "bare": r"\bgit push\b", "rules": ["a", "b"]}])
    rc, _, err = say(cfg, push(transcript_path=with_skill(world)))
    assert rc == 2 and "=== rule b ===" in err and "=== rule a ===" not in err


def test_a_prompt_brings_its_rule_also_when_an_opened_skill_holds_it(world, say):
    cfg = setup(world, rules={"a": READ}, moments=[{"name": "ask", "prompt": "release", "rules": ["a"]}])
    asked = {"hook_event_name": "UserPromptSubmit", "prompt": "release it", "session_id": "s-1",
             "transcript_path": with_skill(world)}
    _, tried, _ = say(cfg, {}, "--try", json.dumps(asked))
    assert "Would bring now: a" in tried
    rc, out, _ = say(cfg, asked)
    assert rc == 0 and READ in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert '"seen"' not in log_rows(world)


def test_when_the_seen_rule_cannot_be_recorded_it_comes(world, say, monkeypatch):
    cfg = setup(world, rules={"a": READ})

    def boom(*args):
        raise OSError("disk full")

    monkeypatch.setattr(rule_at_act.rule_given, "seen", boom)
    rc, _, err = say(cfg, push(transcript_path=with_skill(world)))
    assert rc == 2 and READ in err


def test_try_leaves_out_what_an_opened_skill_holds_and_writes_nothing(world, say):
    cfg = setup(world, rules={"a": READ})
    path = with_skill(world)
    before = set(world.rglob("*"))
    rc, out, _ = say(cfg, {}, "--try", json.dumps(push(transcript_path=path)))
    assert rc == 0 and "Would bring nothing now." in out
    assert set(world.rglob("*")) == before


def test_after_a_compaction_that_put_no_skill_back_the_rule_comes(world, say):
    cfg = setup(world, rules={"a": READ})
    path = with_skill(world)
    assert say(cfg, push(transcript_path=path)) == (0, "", "")
    assert say(cfg, {"hook_event_name": "SessionStart", "source": "compact", "session_id": "s-1"}) == (0, "", "")
    with open(path, "a") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False, "uuid": "b",
                            "parentUuid": None}) + "\n")
        f.write(json.dumps({"type": "assistant", "isSidechain": False, "uuid": "3", "parentUuid": "b",
                            "message": {"id": "m-new", "content": []}}) + "\n")
    rc, _, err = say(cfg, push(transcript_path=path))
    assert rc == 2 and READ in err


def test_a_rule_that_cannot_be_read_leaves_one_fault_for_a_call(world, say):
    cfg = setup(world, rules={"a": {"file": str(world / "none.md")}})
    assert say(cfg, push(transcript_path=with_skill(world)))[0] == 2
    assert [json.loads(row).get("rule") for row in log_rows(world).splitlines() if '"fault"' in row] == ["a"]
