"""Instructions that stay loaded: the copy, the start line, what the hook adds, and that nobody is left without them."""
import datetime as dt
import io
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

import claude_ops
from claude_ops import chat, kept_rules as kr, update
from claude_ops.hooks import kept_rules as hook

DAY = dt.date(2026, 3, 2)


@pytest.fixture
def rules(tmp_path):
    p = tmp_path / "CLAUDE.md"
    p.write_text("# Rules\n\n- Answer in whole sentences.\n- Never push to main.\n")
    return p


def write(path, text):
    path.write_text(text)
    return path


def kept(tmp_path, rules, **more):
    return kr.keep([rules], tmp_path / "kept", **{"today": DAY, **more})


def says(k, rules, monkeypatch, capsys, skip=(), **payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    argv = ["--copy", k.file, "--source", str(rules)] + [w for s in skip for w in ("--skip", s)]
    assert hook.main(argv) == 0
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"] if out else None


def test_the_copy_holds_every_line_and_the_settings_leave_the_file_out(tmp_path, rules):
    k = kept(tmp_path, rules, leave_out=["/x/OLD.md"])
    assert rules.read_text().rstrip() in Path(k.file).read_text() and str(rules) in Path(k.file).read_text()
    s = json.loads(Path(k.settings).read_text())
    assert s["claudeMdExcludes"] == [str(rules), "/x/OLD.md"] and set(s["hooks"]) == {"SessionStart", "SubagentStart", "PreToolUse"}
    assert json.loads(Path(k.ultracode).read_text()) == {**s, "ultracode": True}


def test_every_start_of_a_day_shares_one_copy_and_the_next_day_has_the_new_text(tmp_path, rules):
    first = kept(tmp_path, rules)
    rules.write_text(rules.read_text() + "- A new rule.\n")
    assert kept(tmp_path, rules) == first
    after = kept(tmp_path, rules, today=DAY + dt.timedelta(days=1))
    assert after.file != first.file and "A new rule" in Path(after.file).read_text() and Path(first.file).is_file()


def test_a_change_too_long_for_the_hook_makes_a_new_copy_the_same_day(tmp_path, rules):
    first, before = kept(tmp_path, rules), rules.read_text()
    assert kr.fits(first.file, [rules])
    rules.write_text(before + "- Another rule.\n" * 900)
    assert not kr.fits(first.file, [rules])
    second = kept(tmp_path, rules)
    assert second.file != first.file and "Another rule" in Path(second.file).read_text() and Path(first.file).is_file()
    rules.write_text(rules.read_text() + "- One more.\n")
    assert kept(tmp_path, rules).file == second.file          # a short change shares the newest one that it fits
    rules.write_text(before)
    assert kept(tmp_path, rules).file == first.file           # and taken back, the first one holds again


def test_the_limit_is_the_one_at_which_the_hook_stops_telling_the_lines(tmp_path, rules):
    k, before = kept(tmp_path, rules), rules.read_text()
    room = kr.MOST - len(kr.changed(k.file, [write(rules, before + "x\n")])) + 1
    assert kr.fits(k.file, [write(rules, before + "x" * room + "\n")]) and "xxx" in kr.changed(k.file, [rules])
    assert not kr.fits(k.file, [write(rules, before + "x" * (room + 1) + "\n")]) and "xxx" not in kr.changed(k.file, [rules])
    Path(k.file).unlink()
    assert not kr.fits(k.file, [write(rules, before)])


def test_another_set_of_files_is_another_copy(tmp_path, rules):
    more = tmp_path / "tools.md"
    more.write_text("Tools.\n")
    k = kr.keep([rules, more], tmp_path / "kept", today=DAY)
    assert k.file != kept(tmp_path, rules).file and "Tools." in Path(k.file).read_text()


@pytest.mark.parametrize("wrong", ["missing", "empty", "none"])
def test_no_copy_is_made_of_instructions_that_are_not_there(tmp_path, rules, wrong):
    if wrong == "missing":
        rules.unlink()
    elif wrong == "empty":
        rules.write_text("\n")
    with pytest.raises((OSError, ValueError)):
        kr.keep([] if wrong == "none" else [rules], tmp_path / "kept", today=DAY)


def test_the_start_and_the_resume_line_carry_it(tmp_path, rules):
    k = kept(tmp_path, rules)
    more = f"--settings {k.settings} --append-system-prompt-file {k.file} --exclude-dynamic-system-prompt-sections"
    assert chat.claude_command("a", None, remote_control=False, model="opus", kept=k) == f"claude -n a --model opus {more}"
    assert chat.resume_command("a", "ID", None, remote_control=False, effort="high", kept=k) == f"claude --resume ID -n a --effort high {more}"
    assert k.ultracode in chat.resume_command("a", "ID", None, ultracode=True, kept=k)
    for build in (lambda: chat.claude_command("a", None, settings="/s", kept=k), lambda: chat.resume_command("a", "ID", None, settings="/s", kept=k)):
        with pytest.raises(ValueError):
            build()


def test_a_restart_keeps_the_copy_with_its_settings_the_model_and_ultracode(tmp_path, rules):
    k = kept(tmp_path, rules)
    line = chat.claude_command("a", None, remote_control=False, model="opus", kept=k)
    again = shlex.split(update.resume_line(line, "ID", model="sonnet", effort="low"))
    assert again[again.index(kr.FILE_FLAG) + 1] == k.file and again[again.index("--settings") + 1] == k.settings
    assert kr.SHARE_FLAG in again and again[again.index("--model") + 1] == "sonnet" and again[again.index("--effort") + 1] == "low"
    on = update.resume_line(line, "ID", ultracode=True)
    assert k.ultracode in on and k.settings not in on and on.count("--settings") == 1
    assert k.settings in update.resume_line(on, "ID", ultracode=False) and k.ultracode in update.resume_line(on, "ID")


def test_another_settings_file_beside_an_added_prompt_names_its_own_model():
    line = update.resume_line("claude --settings /x/local.json --append-system-prompt-file /y/own.md", "ID", model="opus", effort="high", ultracode=True)
    assert line == "claude --settings /x/local.json --append-system-prompt-file /y/own.md --resume ID"


@pytest.mark.parametrize("gone", ["file", "settings"])
def test_a_chat_whose_copy_is_gone_starts_again_and_reads_the_files(tmp_path, rules, gone):
    k = kept(tmp_path, rules)
    line = chat.claude_command("a", None, remote_control=False, kept=k)
    mark = tmp_path / "kept" / "loaded" / "ID"
    mark.parent.mkdir()
    mark.write_text(k.file)
    assert update.resume_line(line, "ID") and kr.loaded(tmp_path / "kept", "ID") == k.file      # it keeps its copy, so the mark is true
    Path(getattr(k, gone)).unlink()
    assert update.resume_line(line, "ID", model="opus") == "claude -n a --model opus --resume ID"
    assert kr.loaded(tmp_path / "kept", "ID") is None                                           # and now nothing says it has one


def test_a_mark_that_cannot_be_taken_away_does_not_stop_the_restart(tmp_path, rules, monkeypatch):
    k = kept(tmp_path, rules)
    line = chat.claude_command("a", None, remote_control=False, kept=k)
    Path(k.file).unlink()

    def refused(*_):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(kr, "forget", refused)
    assert update.resume_line(line, "ID") == "claude -n a --resume ID"


def test_a_session_whose_own_copy_is_gone_is_told_to_read_the_files(tmp_path, rules, monkeypatch, capsys):
    old = kept(tmp_path, rules)
    start = lambda k, source: says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source=source, session_id="s-1")  # noqa: E731
    assert start(old, "startup") is None
    rules.write_text(rules.read_text() + "- Never delete a photo.\n")
    new = kept(tmp_path, rules, today=DAY + dt.timedelta(days=1))
    Path(old.file).unlink()
    said = start(new, "resume")["additionalContext"]
    assert f"Read {rules} whole" in said and "cannot be told" in said


@pytest.mark.parametrize("gone", ["file", "settings"])
def test_a_chat_whose_copy_is_gone_keeps_ultracode_when_nobody_knows(tmp_path, rules, gone):
    k = kept(tmp_path, rules)
    line = update.resume_line(chat.claude_command("a", None, remote_control=False, kept=k), "ID", ultracode=True)
    on = Path(kr.with_ultracode(k.settings, True))
    assert str(on) in line and kr.has_ultracode(on) and not kr.has_ultracode(k.settings)
    (on if gone == "settings" else Path(k.file)).unlink()
    assert chat.ULTRACODE_SETTINGS in shlex.split(update.resume_line(line, "ID"))
    assert chat.ULTRACODE_SETTINGS not in shlex.split(update.resume_line(line, "ID", ultracode=False))


def test_an_included_file_that_nobody_named_is_refused(tmp_path, rules):
    more, deep = tmp_path / "MORE.md", tmp_path / "deep dir" / "x.md"
    deep.parent.mkdir()
    deep.write_text("- Never delete a photo.\n")
    more.write_text("- See @deep\\ dir/x.md.\n")
    rules.write_text("@MORE.md\n\nAsk @human or @types/node, me@example.org\n\n`@CLAUDE.md` and ``a ` @MORE.md``\n\n```\n@deep/x.md\n```\n")
    assert kr.includes(rules) == [more] and kr.includes(more) == [deep]
    with pytest.raises(ValueError, match="MORE.md"):
        kept(tmp_path, rules)
    with pytest.raises(ValueError, match="x.md"):
        kr.keep([rules, more], tmp_path / "kept", today=DAY)
    assert "photo" in Path(kr.keep([rules, more, deep], tmp_path / "kept", today=DAY).file).read_text()
    assert kept(tmp_path, rules, leave_out=[more]).file


def test_a_changed_line_that_begins_with_dashes_or_pluses_is_told(tmp_path, rules):
    rules.write_text("- One.\n--dry-run first, always\n---\n- Two.\n")
    k = kept(tmp_path, rules)
    rules.write_text("- One.\n- Two.\n++new rule\n")
    assert kr.changed(k.file, [rules]).splitlines()[1:] == ["---dry-run first, always", "----", "+++new rule"]


@pytest.mark.parametrize("source, marked", [("startup", True), ("clear", True), ("compact", True), ("resume", False)])
def test_a_conversation_counts_as_having_it_only_when_the_prompt_was_built(tmp_path, rules, monkeypatch, capsys, source, marked):
    k = kept(tmp_path, rules)
    assert says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source=source, session_id="s-1") is None
    assert (kr.loaded(tmp_path / "kept", "s-1") == k.file) is marked and kr.loaded(tmp_path / "kept", "s-2") is None
    kr.forget(tmp_path / "kept", "s-1")
    kr.forget(tmp_path / "kept", "s-1")
    assert kr.loaded(tmp_path / "kept", "s-1") is None


def test_a_resumed_conversation_hears_what_changed_since_its_own_copy(tmp_path, rules, monkeypatch, capsys):
    old = kept(tmp_path, rules)
    start = lambda k, source: says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source=source, session_id="s-1")  # noqa: E731
    assert start(old, "compact") is None and start(old, "resume") is None
    rules.write_text(rules.read_text() + "- Never delete a photo.\n")
    new = kept(tmp_path, rules, today=DAY + dt.timedelta(days=1))                   # the next day's start line names a new copy
    assert "+- Never delete a photo." in start(new, "resume")["additionalContext"]
    assert kr.loaded(tmp_path / "kept", "s-1") == old.file                          # and its prompt is still the old one
    assert start(new, "compact") is None and start(new, "resume") is None and kr.loaded(tmp_path / "kept", "s-1") == new.file
    kr.forget(tmp_path / "kept", "s-1")
    rules.write_text("- Another.\n")
    assert start(new, "resume") is None                                             # it has no copy, so nothing is said


def test_a_helper_and_a_strange_id_mark_nothing(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s-1", agent_id="x")
    says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="../s-1")
    assert not (tmp_path / "kept" / "loaded").exists() and not (tmp_path / "kept" / "s-1").exists()


def test_after_a_compaction_the_changed_lines_are_added_and_nothing_else(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    rules.write_text(rules.read_text().replace("- Never push to main.", "- Never push to main or to release."))
    said = says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s")["additionalContext"]
    assert "-- Never push to main.\n+- Never push to main or to release." in said and "whole sentences" not in said


def test_a_change_too_long_for_a_hook_names_the_file_to_read(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    rules.write_text("- Another rule.\n" * 900)
    said = says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s")["additionalContext"]
    assert str(rules) in said and len(said) < kr.MOST and "Another rule" not in said


def test_files_that_went_away_are_said_and_the_helper_gets_the_copy(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    rules.unlink()
    assert "cannot be told" in says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s")["additionalContext"]
    out = says(k, rules, monkeypatch, capsys, hook_event_name="PreToolUse", tool_name="Agent", tool_input={"prompt": "Do it."})
    assert "Never push to main." in out["updatedInput"]["prompt"]
    assert k.file in says(k, rules, monkeypatch, capsys, hook_event_name="SubagentStart", agent_type="workflow-subagent")["additionalContext"]


def test_a_helper_gets_the_rules_of_now_before_its_task_and_keeps_the_rest(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    rules.write_text(rules.read_text() + "- A new rule.\n")
    given = {"prompt": "Do it.", "subagent_type": "general-purpose", "model": "opus"}
    new = says(k, rules, monkeypatch, capsys, hook_event_name="PreToolUse", tool_name="Agent", tool_input=given)["updatedInput"]
    assert new["prompt"].startswith("<rules>\n") and "A new rule." in new["prompt"] and new["prompt"].endswith("Your task:\nDo it.")
    assert {**new, "prompt": 0} == {**given, "prompt": 0}


@pytest.mark.parametrize("kind", ["Explore", "Plan", "fork", "reader"])
def test_a_kind_that_never_had_them_is_left_alone(tmp_path, rules, monkeypatch, capsys, kind):
    k = kept(tmp_path, rules)
    for more in ({"hook_event_name": "PreToolUse", "tool_input": {"prompt": "x", "subagent_type": kind}},
                 {"hook_event_name": "SubagentStart", "agent_type": kind}):
        assert says(k, rules, monkeypatch, capsys, skip=["reader"], **more) is None


def test_the_command_in_the_settings_file_runs(tmp_path, rules):
    src = str(Path(claude_ops.__file__).parents[1])
    k = kept(tmp_path, rules, pythonpath=src)
    line = json.loads(Path(k.settings).read_text())["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    here = tmp_path / "project"                      # a file of the project never runs in the hook's place
    here.mkdir()
    for name in ("json.py", "claude_ops.py"):
        (here / name).write_text("raise SystemExit('a file of the project ran')\n")
    r = subprocess.run(["/bin/sh", "-c", line], input=json.dumps({"hook_event_name": "SessionStart", "source": "clear", "session_id": "s"}),
                       capture_output=True, text=True, env={k2: v for k2, v in os.environ.items() if k2 != "PYTHONPATH"}, timeout=60, cwd=here)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "") and kr.loaded(tmp_path / "kept", "s") == k.file
    assert re.fullmatch(r"2026-03-02-[0-9a-f]{6}-[0-9a-f]{12}\.md", Path(k.file).name)


def test_a_hook_that_cannot_work_is_loud(tmp_path, monkeypatch):
    """A helper without its instructions must not look like one that has them."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"hook_event_name": "PreToolUse", "tool_input": {"prompt": "x"}})))
    with pytest.raises(OSError):
        hook.main(["--copy", str(tmp_path / "gone.md"), "--source", str(tmp_path / "gone too.md")])
