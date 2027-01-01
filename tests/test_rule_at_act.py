"""rule_at_act: the rules a call must have read before it goes on, given once per session and refused until then."""
import io
import json
import os
import random
import re
import string
import subprocess
import time
from datetime import datetime, timezone

import pytest

from claude_ops.hooks import chain, ending, rule_at_act, rule_given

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
    path = world / "t.jsonl"
    seen = {"transcript_path": said_in(path, ("m1", "c1"), ("m2", "c2"))}
    rc, _, err = say(cfg, push(tool_use_id="c1", **seen))
    assert rc == 2
    # the session got the words of the refusal, which is what makes them count as given
    with path.open("a") as f:
        f.write(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "c1", "is_error": True, "content": err}]}}) + "\n")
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


TWO = {"a": "Use the sandbox.", "b": "Tell the person what was released."}
BOTH = [{"name": "push", "bare": r"\bgit push\b", "rules": ["a", "b"]}]
OTHER = "PreToolUse:Bash hook error: Blocked: another check does not let this command run."


def add(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def reply(path, call_id, content):
    block = {"type": "tool_result", "tool_use_id": call_id, "is_error": True, "content": content}
    add(path, {"type": "user", "message": {"role": "user", "content": [block]}})


def act(say, cfg, path, call_id, command="git push origin main", message=None, **extra):
    """One call of the session: its line in the conversation file, then the hook."""
    agent = extra.get("agent_id")
    own = path.parent / "s-1" / "subagents" / f"agent-{agent}.jsonl" if agent else path
    if path.exists() or not agent:
        add(own, {"type": "assistant", "message": {"id": message or f"m-{call_id}", "content": [
            {"type": "tool_use", "id": call_id, "name": "Bash", "input": {}}]}})
    return say(cfg, call(command, tool_use_id=call_id, transcript_path=str(path), **extra))


def later(monkeypatch, seconds):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + seconds)


@pytest.mark.parametrize("blocks", [False, True], ids=["a_string", "blocks"])
@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "shown"])
def test_rules_come_again_only_when_the_answer_did_not_show_them(world, say, hidden, blocks):
    cfg = setup(world, rules=TWO, moments=BOTH)
    path = world / "c.jsonl"
    rc, _, err = act(say, cfg, path, "c1")
    assert rc == 2
    words = OTHER if hidden else "PreToolUse:Bash hook error: " + err
    reply(path, "c1", [{"type": "text", "text": words}] if blocks else words)
    rc, _, err = act(say, cfg, path, "c2")
    if hidden:
        assert rc == 2 and "=== rule a ===" in err and "=== rule b ===" in err
        assert '"lost": ["a", "b"]' in log_rows(world)
    else:
        assert (rc, err) == (0, "")
        assert '"lost"' not in log_rows(world)


def test_lost_rules_come_with_a_call_of_no_moment(world, say):
    cfg = setup(world, rules=TWO, moments=BOTH)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    reply(path, "c1", OTHER)
    rc, _, err = act(say, cfg, path, "c2", "ls")
    assert rc == 2 and "=== rule a ===" in err and "=== rule b ===" in err and "Moments:" not in err


def test_only_the_rule_the_answer_lacks_comes(world, say):
    cfg = setup(world, rules=TWO, moments=BOTH)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    reply(path, "c1", "Blocked: cut short.\n=== rule a ===\nUse the sandbox.\n")
    rc, _, err = act(say, cfg, path, "c2")
    assert rc == 2 and "=== rule b ===" in err and "=== rule a ===" not in err


def test_a_hidden_second_part_starts_the_rule_over(world, say):
    cfg = setup(world, rules={"a": LONG})
    path = world / "c.jsonl"
    seen_letters = set()
    for number, hidden in enumerate([False, True, False, False, False], 1):
        rc, _, err = act(say, cfg, path, f"c{number}")
        assert rc == 2
        if number == 3:
            assert "part 1 of 3" in err and slices(err)[0][2] == 1
        reply(path, f"c{number}", OTHER if hidden else err)
        if not hidden:
            for _, body, start, end, _ in slices(err):
                assert body == LONG[start - 1:end]
                seen_letters.update(range(start - 1, end))
    assert seen_letters == set(range(len(LONG)))
    assert act(say, cfg, path, "c6")[0] == 0


def test_without_an_answer_nothing_is_settled_until_it_is_late(world, say, monkeypatch):
    cfg = setup(world)
    path = world / "c.jsonl"
    assert act(say, cfg, path, "c1", message="m1")[0] == 2
    record = world / "state" / "s-1.rules"
    before = record.read_bytes()
    rc, _, err = act(say, cfg, path, "c2", message="m1")
    assert rc == 2 and "same message" in err
    assert record.read_bytes() == before
    later(monkeypatch, rule_at_act.rule_given.RECENT + 1)
    rc, _, err = act(say, cfg, path, "c3")
    assert rc == 2 and "=== rule a ===" in err


def test_a_second_call_that_sees_the_hidden_answer_gets_the_rule_itself(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    assert act(say, cfg, path, "c1", message="m1")[0] == 2
    reply(path, "c1", OTHER)
    rc, _, err = act(say, cfg, path, "c2", message="m1")
    assert rc == 2 and "=== rule a ===" in err


def test_a_helper_is_looked_up_in_its_own_file(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    path.touch()
    rc, _, err = act(say, cfg, path, "c1", agent_id="h1")
    assert rc == 2
    # the file of the session would say shown, but it is not the helper's
    reply(path, "c1", err)
    reply(path.parent / "s-1" / "subagents" / "agent-h1.jsonl", "c1", OTHER)
    rc, _, err = act(say, cfg, path, "c2", agent_id="h1")
    assert rc == 2 and "=== rule a ===" in err


def cut(words):
    """A refusal of the hook whose rules were cut off."""
    return words[:words.index("=== rule")]


def lose(say, cfg, path, times):
    for number in range(1, times + 1):
        rc, _, err = act(say, cfg, path, f"c{number}")
        assert rc == 2 and "=== rule a ===" in err
        reply(path, f"c{number}", cut(err))


def test_a_rule_lost_five_times_no_longer_refuses_and_comes_as_context(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    lose(say, cfg, path, 5)
    rc, out, err = act(say, cfg, path, "c6")
    assert (rc, err) == (0, "")
    assert "Use the sandbox." in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    # once more, because another hook may have refused the sixth call and thrown the words away
    rc, out, _ = act(say, cfg, path, "c7")
    assert rc == 0 and "Use the sandbox." in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert act(say, cfg, path, "c8") == (0, "", "")
    assert log_rows(world).count("a rule was lost 5 times") == 1


def test_a_rule_lost_five_times_waits_while_another_rule_refuses(world, say):
    moments = [*MOMENTS, {"name": "tag", "bare": r"\bgit tag\b", "rules": ["b"]}]
    cfg = setup(world, rules=TWO, moments=moments)
    path = world / "c.jsonl"
    lose(say, cfg, path, 5)
    rc, out, err = act(say, cfg, path, "c6", "git tag v1")
    assert rc == 2 and out == "" and "=== rule b ===" in err and "=== rule a ===" not in err
    reply(path, "c6", err)
    rc, out, _ = act(say, cfg, path, "c7")
    assert rc == 0 and "Use the sandbox." in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_try_shows_a_lost_rule_and_writes_nothing(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    reply(path, "c1", OTHER)
    record = world / "state" / "s-1.rules"
    before = record.read_bytes(), log_rows(world)
    rc, out, _ = say(cfg, {}, "--try", json.dumps(call("ls", transcript_path=str(path))))
    assert rc == 0 and out == "Would bring now: a\n"
    assert (record.read_bytes(), log_rows(world)) == before


def test_the_command_itself_brings_a_hidden_rule_again(world):
    cfg = setup(world)
    path = world / "c.jsonl"
    src = os.path.dirname(os.path.dirname(os.path.dirname(rule_at_act.__file__)))

    def run(call_id):
        add(path, {"type": "assistant", "message": {"id": f"m-{call_id}", "content": [
            {"type": "tool_use", "id": call_id, "name": "Bash", "input": {}}]}})
        done = subprocess.run([os.sys.executable, "-m", "claude_ops.hooks.rule_at_act", "--config", str(cfg)],
                              capture_output=True, text=True, env={**os.environ, "PYTHONPATH": src}, timeout=30, check=False,
                              input=json.dumps(push(tool_use_id=call_id, transcript_path=str(path))))
        return done.returncode, done.stderr

    rc, err = run("c1")
    assert rc == 2 and "=== rule a ===" in err
    reply(path, "c1", OTHER)
    rc, err = run("c2")
    assert rc == 2 and "=== rule a ===" in err
    reply(path, "c2", "PreToolUse:Bash hook error: " + err)
    assert run("c3") == (0, "")


def state(world, agent=None):
    return (world / "state" / (f"s-1.{agent}.rules" if agent else "s-1.rules")).read_text()


@pytest.mark.parametrize("who", [{}, {"agent_id": "h1"}], ids=["session", "helper"])
@pytest.mark.parametrize("case", ["shown", "lost", "same_message", "not_known"])
def test_the_four_cases_of_a_sent_rule(world, say, case, who):
    cfg = setup(world)
    path = world / "c.jsonl"
    path.touch()
    own = path.parent / "s-1" / "subagents" / "agent-h1.jsonl" if who else path
    rc, _, sent = act(say, cfg, path, "c1", message="m1", **who)
    assert rc == 2
    if case in ("shown", "lost"):
        reply(own, "c1", sent if case == "shown" else OTHER)
    rc, _, err = act(say, cfg, path, "c2", message="m1" if case == "same_message" else "m2", **who)
    record = state(world, who.get("agent_id"))
    if case == "shown":
        assert (rc, err) == (0, "") and '"shown": "c1"' in record
    elif case == "lost":
        assert rc == 2 and "=== rule a ===" in err and '"lost"' in record
    elif case == "same_message":
        assert rc == 2 and "same message" in err and '"shown"' not in record and '"unknown"' not in record
    else:
        assert rc == 2 and "=== rule a ===" in err and '"unknown": {"call": "c1", "rules": ["a"]}' in record


def test_a_helper_whose_file_is_not_found_gets_the_rule_again(world, say, monkeypatch):
    cfg = setup(world)
    path = world / "c.jsonl"
    path.touch()
    rc, _, sent = say(cfg, push(tool_use_id="c1", transcript_path=str(path), agent_id="h1"))
    assert rc == 2
    reply(path, "c1", sent)         # the file of the session, which says nothing about a helper
    later(monkeypatch, rule_at_act.rule_given.AT_ONCE + 1)
    rc, _, err = say(cfg, push(tool_use_id="c2", transcript_path=str(path), agent_id="h1"))
    assert rc == 2 and "=== rule a ===" in err


def test_a_call_that_needs_no_rule_passes_and_leaves_the_delivery_open(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    _, _, sent = act(say, cfg, path, "c1")
    before = state(world)
    assert act(say, cfg, path, "c2", "ls") == (0, "", "")
    assert state(world) == before
    reply(path, "c1", sent)
    assert act(say, cfg, path, "c3") == (0, "", "")
    assert '"shown": "c1"' in state(world)


def test_the_third_time_an_unknown_rule_passes_with_one_fault(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    for number in (1, 2, 3):
        rc, _, err = act(say, cfg, path, f"c{number}")
        assert rc == 2 and "=== rule a ===" in err
    assert act(say, cfg, path, "c4") == (0, "", "")
    record = state(world)
    # it is never looked at again, also when an answer without the heading appears now
    for number in (1, 2, 3):
        reply(path, f"c{number}", OTHER)
    assert act(say, cfg, path, "c5") == (0, "", "")
    assert state(world) == record
    assert log_rows(world).count("it cannot be seen whether the rules were shown") == 1


def test_a_long_rule_comes_whole_although_no_answer_ever_appears(world, say):
    cfg = setup(world, rules={"a": LONG})
    path = world / "c.jsonl"
    letters = set()
    for number in range(1, 12):
        rc, _, err = act(say, cfg, path, f"c{number}")
        for _, body, start, end, _ in slices(err):
            letters.update(range(start - 1, end))
        if rc == 0:
            break
    assert rc == 0 and letters == set(range(len(LONG)))


def test_an_unknown_second_part_comes_again_not_the_first(world, say):
    cfg = setup(world, rules={"a": LONG})
    path = world / "c.jsonl"
    _, _, first = act(say, cfg, path, "c1")
    reply(path, "c1", first)
    _, _, second = act(say, cfg, path, "c2")
    _, _, again = act(say, cfg, path, "c3")
    assert slices(again) == slices(second)


@pytest.mark.parametrize("answered", [["c1"], ["c2"], ["c1", "c2"]])
def test_an_answer_that_comes_late_brings_the_rule_once_more_at_most(world, say, answered):
    cfg = setup(world)
    path = world / "c.jsonl"
    _, _, first = act(say, cfg, path, "c1")
    rc, _, second = act(say, cfg, path, "c2")       # the answer to c1 is not in the file yet
    assert rc == 2
    for call_id in answered:
        reply(path, call_id, first if call_id == "c1" else second)
    assert act(say, cfg, path, "c3") == (0, "", "")
    assert act(say, cfg, path, "c4") == (0, "", "")
    assert log_rows(world).count('"rules": ["a"]') == 2


def prompted(say, cfg, path):
    """A prompt that brings the rule, and the words it was given."""
    rc, out, _ = say(cfg, {"hook_event_name": "UserPromptSubmit", "prompt": "deploy", "session_id": "s-1",
                           "transcript_path": str(path)})
    assert rc == 0
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def stamp(seconds):
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def attached(path, words, seconds=1):
    add(path, {"type": "attachment", "timestamp": stamp(seconds),
               "attachment": {"type": "hook_additional_context", "content": [words]}})


def spoke(path, seconds):
    add(path, {"type": "assistant", "timestamp": stamp(seconds), "message": {"id": "m-own", "content": []}})


ASKED = [{"name": "ask", "prompt": "deploy", "rules": ["a"]}, *MOMENTS]


@pytest.mark.parametrize("case", ["shown", "shown_before_the_answer", "lost", "too_old", "not_known"])
def test_the_rules_of_a_prompt_are_looked_for_too(world, say, case):
    cfg = setup(world, moments=ASKED)
    path = world / "c.jsonl"
    path.touch()
    spoke(path, -60)
    words = prompted(say, cfg, path)
    assert '"prompt": true' in state(world)
    if case.startswith("shown"):
        attached(path, words, -2)
    elif case == "too_old":
        attached(path, words, -60)
    elif case == "lost":
        attached(path, OTHER)
    if case in ("shown", "lost", "too_old"):
        spoke(path, 2)
    rc, _, err = act(say, cfg, path, "c1")
    record = state(world)
    if case.startswith("shown"):
        assert (rc, err) == (0, "") and '"shown": "prompt ' in record
    else:
        assert rc == 2 and "=== rule a ===" in err
        assert ('"unknown"' if case == "not_known" else '"lost"') in record
        # no line of the prompt, or one without our words, is the kind that has the higher limit
        assert ('"hidden": true' in record) == (case != "not_known")


def test_a_rule_taken_back_is_not_counted_again_before_it_is_sent(world, say, monkeypatch):
    cfg = setup(world, rules=TWO, moments=BOTH)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    check = rule_at_act.rule_given.check_shown
    note = rule_at_act.rule_given.note({"session_id": "s-1"})
    later(monkeypatch, rule_at_act.rule_given.AT_ONCE + 1)
    for _ in range(4):      # nothing is sent between these looks
        check(note, call(transcript_path=str(path), tool_use_id="c9"), ["a"])
    assert state(world).count('"unknown"') == 1 and '"unseen"' not in state(world)


def context(out):
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_a_cut_answer_does_not_count_as_shown(world, say):
    cfg = setup(world, rules={"a": MEDIUM})
    path = world / "c.jsonl"
    _, _, err = act(say, cfg, path, "c1")
    reply(path, "c1", err[:2000] + "\n... [truncated]")
    rc, _, err = act(say, cfg, path, "c2")
    assert rc == 2 and slices(err)[0][1] == MEDIUM


def test_other_words_below_the_right_heading_do_not_count(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    reply(path, "c1", "Blocked: another check quotes an old file.\n=== rule a ===\nUse the real system.\n")
    rc, _, err = act(say, cfg, path, "c2")
    assert rc == 2 and "Use the sandbox." in err


def test_words_with_other_line_breaks_are_the_same_words(world, say):
    cfg = setup(world, rules={"a": "Use the sandbox,\nand say so."})
    path = world / "c.jsonl"
    _, _, err = act(say, cfg, path, "c1")
    reply(path, "c1", err.replace("and say", "\r\n   and   say"))
    assert act(say, cfg, path, "c2") == (0, "", "")


def test_a_delivery_that_does_not_name_its_pieces_stays_given(world, say, monkeypatch):
    cfg = setup(world)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    record = world / "state" / "s-1.rules"
    rows = [json.loads(row) for row in record.read_text().splitlines()]
    assert any(row.pop("pieces", None) for row in rows)
    record.write_text("".join(json.dumps(row) + "\n" for row in rows))

    looks = []
    monkeypatch.setattr(rule_at_act.rule_given, "_answers", lambda *args: looks.append(args))
    assert act(say, cfg, path, "c2") == (0, "", "")
    assert looks == []


def test_the_part_of_one_prompt_is_not_shown_by_the_part_of_another(world, say):
    cfg = setup(world, rules={"a": MEDIUM}, moments=ASKED)
    path = world / "c.jsonl"
    path.touch()
    prompted(say, cfg, path)                                  # its words never appear
    time.sleep(0.01)
    for _ in range(2):
        attached(path, prompted(say, cfg, path))
    time.sleep(0.01)
    rc, _, err = act(say, cfg, path, "c1")
    # the first letters come again, and this call has room for the whole rule
    assert rc == 2 and slices(err)[0][1] == MEDIUM


def test_no_letter_is_taken_as_seen_from_another_piece(world, say):
    # the same rule goes out in other pieces after a loss, beside another rule that takes a part of the room
    texts = {"x": MEDIUM[:8000], "b": LONG[:40_000]}
    moments = [{"name": "both", "bare": r"\bgit push\b", "rules": ["x", "b"]},
               {"name": "one", "bare": r"\bgit tag\b", "rules": ["b"]},
               {"name": "other", "bare": r"\bmake x\b", "rules": ["x"]}]
    cfg = setup(world, rules=texts, moments=moments)
    path = world / "c.jsonl"
    seen_letters = set()

    def note_shown(words):
        for ident, _, start, end, _ in slices(words):
            if ident == "b":
                seen_letters.update(range(start - 1, end))

    act(say, cfg, path, "c0", "make x")
    act(say, cfg, path, "c1", "git tag", message="m1")
    _, _, late = act(say, cfg, path, "c2", "git tag", message="m1")
    _, _, err = act(say, cfg, path, "c3")
    reply(path, "c3", err)
    note_shown(err)
    act(say, cfg, path, "c4")
    for hidden in ("c0", "c1", "c4"):
        reply(path, hidden, OTHER)
    reply(path, "c2", late)
    note_shown(late)
    for number in range(5, 12):
        rc, _, err = act(say, cfg, path, f"c{number}")
        if rc == 0:
            break
        note_shown(err)
        reply(path, f"c{number}", err)
    assert rc == 0 and seen_letters == set(range(40_000))


def between_the_looks(monkeypatch, do):
    """Run `do(look)` each time after the conversation file was read, before the record is written."""
    given = rule_at_act.rule_given
    real = given._answers
    looks = []

    def read(*args):
        got = real(*args)
        monkeypatch.setattr(given, "_answers", real)
        looks.append(None)
        do(len(looks))
        monkeypatch.setattr(given, "_answers", read)
        return got

    monkeypatch.setattr(given, "_answers", read)
    return looks


def test_a_call_does_not_pass_because_another_one_was_quicker(world, say, monkeypatch, capsys):
    moments = [*MOMENTS, {"name": "tag", "bare": r"\bgit tag\b", "rules": ["b"]}]
    cfg = setup(world, rules=TWO, moments=moments)
    path = world / "c.jsonl"
    assert act(say, cfg, path, "c1", "git push && git tag v1")[0] == 2
    for ident in ("c2", "c3"):
        add(path, {"type": "assistant", "message": {"id": "m2", "content": [
            {"type": "tool_use", "id": ident, "name": "Bash", "input": {}}]}})

    def other_call(look):
        if look == 1:
            say(cfg, call("git tag v1", tool_use_id="c3", transcript_path=str(path)))

    between_the_looks(monkeypatch, other_call)
    rc, _, err = say(cfg, push(tool_use_id="c2", transcript_path=str(path)))
    assert rc == 2 and "=== rule a ===" in err


@pytest.mark.parametrize("last", ["written", "emptied"])
def test_a_record_that_keeps_growing_is_looked_at_four_times(world, say, monkeypatch, last):
    cfg = setup(world)
    path = world / "c.jsonl"
    act(say, cfg, path, "c1")
    reply(path, "c1", OTHER)
    given = rule_at_act.rule_given
    note = given.note({"session_id": "s-1"})

    def grow(look):
        if look <= given.AGAIN:
            with note.open("a") as f:
                f.write(json.dumps({"part": 1, "of": 1}) + "\n")
        elif last == "emptied":
            given.forget(note)
        else:
            with note.open("a") as f:
                f.write(json.dumps({"part": 1, "of": 1}) + "\n")

    looks = between_the_looks(monkeypatch, grow)
    got = given.check_shown(note, call(transcript_path=str(path), tool_use_id="c2"), ["a"])
    assert len(looks) == 4
    assert got == (["a"] if last == "written" else [])
    assert (note.read_text() == "") == (last == "emptied")


def lose_five(say, cfg, path):
    lose(say, cfg, path, 4)
    rc, _, err = act(say, cfg, path, "c5", message="m5")
    assert rc == 2
    reply(path, "c5", cut(err))


def test_a_second_call_that_sees_the_fifth_loss_is_not_refused(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    lose_five(say, cfg, path)
    rc, out, err = act(say, cfg, path, "c6", message="m5")
    assert (rc, err) == (0, "") and "Use the sandbox." in context(out)


def test_worn_out_rules_too_long_for_added_context_are_only_named(world, say):
    cfg = setup(world, rules={"a": LONG})
    path = world / "c.jsonl"
    for number in range(1, 6):
        rc, _, err = act(say, cfg, path, f"c{number}")
        assert rc == 2
        reply(path, f"c{number}", cut(err))
    for ident in ("c6", "c7"):
        rc, out, _ = act(say, cfg, path, ident)
        assert rc == 0 and len(context(out)) < 1000
        assert "The rules a belong" in context(out) and "all.md" in context(out)
    assert act(say, cfg, path, "c8") == (0, "", "")


def unknown_then_resent(say, cfg, path):
    """A rule sent to c1 and again to c2, with no answer for either. The words of both."""
    _, _, first = act(say, cfg, path, "c1")
    rc, _, second = act(say, cfg, path, "c2")
    assert rc == 2
    return first, second


def test_a_late_hidden_answer_leaves_the_newer_delivery_to_be_looked_at(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    unknown_then_resent(say, cfg, path)
    reply(path, "c1", OTHER)
    assert act(say, cfg, path, "c3", "ls") == (0, "", "")
    reply(path, "c2", OTHER)
    rc, _, err = act(say, cfg, path, "c4", "ls")
    assert rc == 2 and "=== rule a ===" in err


def test_an_unknown_first_part_is_counted_from_one_again(world, say):
    cfg = setup(world, rules={"a": LONG})
    _, second = unknown_then_resent(say, cfg, world / "c.jsonl")
    assert "part 1 of 3" in second


@pytest.mark.parametrize("first_shows", ["a_shown", "nothing"])
def test_what_one_answer_showed_is_not_lost_through_another(world, say, first_shows):
    moments = [*MOMENTS, {"name": "tag", "bare": r"\bgit tag\b", "rules": ["a", "b"]}]
    cfg = setup(world, rules=TWO, moments=moments)
    path = world / "c.jsonl"
    _, _, first = act(say, cfg, path, "c1")
    rc, _, second = act(say, cfg, path, "c2", "git tag v1")
    assert rc == 2 and "=== rule a ===" in second and "=== rule b ===" in second
    if first_shows == "a_shown":
        # c2 shows only b or nothing, but c1 has shown a
        reply(path, "c1", first)
        reply(path, "c2", OTHER)
        rc, _, err = act(say, cfg, path, "c3", "ls")
        assert rc == 2 and "=== rule b ===" in err and "=== rule a ===" not in err
    else:
        # c2 shows only a, and then the hidden answer of c1 appears: a was seen, so nothing of it is lost
        reply(path, "c2", second[:second.index("=== rule b ===")])
        act(say, cfg, path, "c3", "ls")
        reply(path, "c1", OTHER)
        act(say, cfg, path, "c4", "ls")
        lost = [json.loads(row)["lost"] for row in log_rows(world).splitlines() if '"lost"' in row]
        assert lost == [["b"]]


def refused_by_another(say, cfg, path, times):
    """Calls that this hook and another one both refuse, so that the session sees only the other's words."""
    for number in range(1, times + 1):
        rc, _, err = act(say, cfg, path, f"o{number}")
        assert rc == 2 and "=== rule a ===" in err
        reply(path, f"o{number}", OTHER)


def test_after_seven_straight_refusals_by_another_hook_the_rule_is_still_read_first(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    refused_by_another(say, cfg, path, 7)
    rc, _, err = act(say, cfg, path, "c8")
    assert rc == 2 and "Use the sandbox." in err
    reply(path, "c8", err)
    assert act(say, cfg, path, "c9") == (0, "", "")


def test_twenty_refusals_by_another_hook_are_the_end(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    refused_by_another(say, cfg, path, 20)
    rc, out, err = act(say, cfg, path, "c21")
    assert (rc, err) == (0, "") and "Use the sandbox." in context(out)
    assert log_rows(world).count("a rule was lost 20 times") == 1


def test_two_sends_within_one_message_count_as_one(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    lose(say, cfg, path, 5)
    for ident in ("d1", "d2"):
        add(path, {"type": "assistant", "message": {"id": "m-same", "content": [
            {"type": "tool_use", "id": ident, "name": "Bash", "input": {}}]}})
    for ident in ("d1", "d2"):
        rc, out, _ = say(cfg, push(tool_use_id=ident, transcript_path=str(path)))
        assert rc == 0 and "Use the sandbox." in context(out)
    for ident in ("d1", "d2"):
        reply(path, ident, OTHER)
    rc, out, _ = act(say, cfg, path, "d3")
    assert rc == 0 and "Use the sandbox." in context(out)
    assert act(say, cfg, path, "d4") == (0, "", "")


def test_two_sends_of_one_message_at_the_same_moment_count_as_one(world, say, monkeypatch):
    cfg = setup(world)
    path = world / "c.jsonl"
    lose(say, cfg, path, 5)
    for ident in ("d1", "d2"):
        add(path, {"type": "assistant", "message": {"id": "m-same", "content": [
            {"type": "tool_use", "id": ident, "name": "Bash", "input": {}}]}})
    real, seen = rule_given._know, []

    def other_call_first(data):
        # the other call of the message sends after this one has read the record and before it has the lock
        known = real(data)
        if known.lost and not known.context and not seen:
            seen.append(True)
            assert "Use the sandbox." in context(say(cfg, push(tool_use_id="d1", transcript_path=str(path)))[1])
        return known

    give_up = rule_given.give_up

    def watched(*args):
        monkeypatch.setattr(rule_given, "_know", other_call_first)
        try:
            return give_up(*args)
        finally:
            monkeypatch.setattr(rule_given, "_know", real)

    monkeypatch.setattr(rule_given, "give_up", watched)
    assert "Use the sandbox." in context(say(cfg, push(tool_use_id="d2", transcript_path=str(path)))[1])
    monkeypatch.setattr(rule_given, "give_up", give_up)
    for ident in ("d1", "d2"):
        reply(path, ident, OTHER)
    assert seen and "Use the sandbox." in context(act(say, cfg, path, "d3")[1])


def test_a_worn_out_rule_with_new_words_goes_out_twice_again(world, say):
    cfg = setup(world)
    path = world / "c.jsonl"
    lose(say, cfg, path, 5)
    for ident in ("c6", "c7"):
        assert "Use the sandbox." in context(act(say, cfg, path, ident)[1])
    (world / "rules.json").write_text(json.dumps({"a": "Use the sandbox, and say so."}))
    for ident in ("c8", "c9"):
        rc, out, _ = act(say, cfg, path, ident)
        assert rc == 0 and "and say so." in context(out)
    assert act(say, cfg, path, "c10") == (0, "", "")
