"""Instructions that stay loaded: the copy, the start line, what the hook adds, and that nobody is left without them."""
import datetime as dt
import io
import json
import os
import re
import shlex
import shutil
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
    said = json.loads(out) if out else None
    return {**said.pop("hookSpecificOutput", {}), **said} if said else None


def test_the_copy_holds_every_line_and_the_settings_leave_the_file_out(tmp_path, rules):
    k = kept(tmp_path, rules, leave_out=["/x/OLD.md"])
    assert rules.read_text().rstrip() in Path(k.file).read_text() and str(rules) in Path(k.file).read_text()
    s = json.loads(Path(k.settings).read_text())
    assert s["claudeMdExcludes"] == [str(rules), "/x/OLD.md"] and set(s["hooks"]) == {"SessionStart", "SubagentStart", "SubagentStop", "PreToolUse"}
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
    assert str(tmp_path / "kept" / "changed") in said and len(said) < kr.MOST and "Another rule" not in said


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

SCRIPT = '''export const meta = {
  name: 'two', // a brace in a comment }
  description: "with a } and a ' in it",
  phases: [{ title: 'Do' }],
}
phase('Do')
const text = args ? args.word : 'none'
const r = await parallel([() => agent('look at ' + text), () => agent('search', {agentType: 'Explore', label: 'own'}), () => agent()])
return r
'''
#: what Claude Code gives a script, as far as these tests need it. It prints what every helper was asked
RUN = '''const calls = []; const agent = async (p, o) => { calls.push([p ?? null, o ?? null]); return 'x' }
const parallel = a => Promise.all(a.map(f => f())), phase = () => {}, args = %s;
(async () => { const back = await (async () => { %s })(); console.log(JSON.stringify([calls, back])) })()'''


def flow(k, rules, monkeypatch, capsys, **tool_input):
    out = says(k, rules, monkeypatch, capsys, hook_event_name="PreToolUse", tool_name="Workflow", cwd=str(rules.parent), tool_input=tool_input)
    assert not out or "permissionDecision" not in out       # whoever is asked about a workflow is still asked
    return out and out["updatedInput"]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run a workflow's script")
@pytest.mark.parametrize("given, word", [({"args": {"word": "this"}}, "this"), ({}, "none")])
def test_every_helper_of_a_workflow_has_the_rules_before_its_task(tmp_path, rules, monkeypatch, capsys, given, word):
    k = kept(tmp_path, rules)
    new = flow(k, rules, monkeypatch, capsys, script=SCRIPT, title="kept", **given)
    # Claude Code repeats `args` to the session, and the session opens the script to change it, where long lines are cut
    assert new["title"] == "kept" and new.get("args") == given.get("args")
    assert [("Never push to main" in x) for x in new["script"].splitlines()] == [False] * (len(new["script"].splitlines()) - 1) + [True]
    js = RUN % (json.dumps(new.get("args")) if "args" in new else "undefined", new["script"].replace("export const", "const", 1))
    calls, back = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    first, explore, empty = calls
    assert first[0].startswith("<rules>\n") and rules.read_text() in first[0] and first[0].endswith(f"\n\nYour task:\nlook at {word}")
    assert first[1] == {"label": f"look at {word}"} and explore == ["search", {"agentType": "Explore", "label": "own"}]
    assert empty == [None, None] and back == ["x"] * 3
    # an error names the line that the author wrote
    assert [i for i, x in enumerate(new["script"].splitlines()) if "phase('Do')" in x] == [5]


def test_a_script_in_a_file_is_read_and_one_from_an_earlier_run_is_not_changed_twice(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    write(rules.parent / "flow.js", SCRIPT)
    new = flow(k, rules, monkeypatch, capsys, scriptPath="flow.js", args=[1])
    assert "scriptPath" not in new and new["script"].count("const __agent") == 1 and new["args"] == [1]
    earlier = str(write(rules.parent / "earlier.js", new["script"]))
    write(rules, rules.read_text() + "- A new rule.\n")
    again = flow(k, rules, monkeypatch, capsys, scriptPath=earlier)["script"]
    assert again.count("const __agent") == again.count("function __before") == 1 and "A new rule." in again
    assert again.splitlines()[:-1] == new["script"].splitlines()[:-1]
    # a run that goes on keeps the text it had, or every helper would run again
    assert flow(k, rules, monkeypatch, capsys, scriptPath=earlier, resumeFromRunId="wf_abcdef") is None


@pytest.mark.parametrize("given", [{"name": "saved"}, {"scriptPath": "nowhere.js"}, {"script": "return 1"}, {"script": "export const meta = {name: 'x'"},
                                   {"script": "export const meta = {name: 'x'}\nconst agent = 1"},
                                   {"script": "export const meta = {name: 'x'}\n//" + "x" * hook.LONGEST}])
def test_a_workflow_whose_script_cannot_be_changed_is_left_as_it_is(tmp_path, rules, monkeypatch, capsys, given):
    assert flow(kept(tmp_path, rules), rules, monkeypatch, capsys, **given) is None


def ends(k, rules, monkeypatch, capsys, entries, kind="workflow-subagent"):
    path = write(rules.parent / "agent.jsonl", "".join(json.dumps(e) + "\n" for e in entries) + '{"type": "us')
    return says(k, rules, monkeypatch, capsys, hook_event_name="SubagentStop", agent_type=kind, agent_transcript_path=str(path))


def user(content):
    return {"type": "user", "message": {"role": "user", "content": content}}


def test_a_helper_cannot_end_before_it_has_read_the_rules_whole(tmp_path, rules, monkeypatch, capsys):
    write(rules, "".join(f"Rule {i} of the person.\n" for i in range(100)) + "x" * 5000 + "\n")
    k = kept(tmp_path, rules)
    lines = rules.read_text().splitlines()
    part = user([{"type": "tool_result", "content": [{"type": "text", "text": "\n".join(f"{i}\t{x[:2000]}" for i, x in enumerate(lines[:90]))}]}])
    whole = user([{"type": "tool_result", "content": "\n".join(f"{i}\t{x[:2000]}" for i, x in enumerate(lines))}])
    # what it wrote itself is not what it was given
    own = {"type": "assistant", "message": {"content": [{"type": "text", "text": rules.read_text()}]}}
    out = ends(k, rules, monkeypatch, capsys, [user("Do it."), own, part])
    assert out["decision"] == "block" and str(rules) in out["reason"]
    assert ends(k, rules, monkeypatch, capsys, [user("Do it."), whole]) is None
    assert ends(k, rules, monkeypatch, capsys, [user(f"<rules>\n{rules.read_text()}</rules>\n\nYour task:\nDo it.")]) is None
    assert ends(k, rules, monkeypatch, capsys, [user("Do it.")], kind="Explore") is None
    # Claude Code's own helper of a compaction has no kind, and its transcript is not there
    for path in (tmp_path / "gone.jsonl", rules.parent / "agent.jsonl"):
        assert says(k, rules, monkeypatch, capsys, hook_event_name="SubagentStop", agent_type="", agent_transcript_path=str(path)) is None
    with pytest.raises(FileNotFoundError):
        says(k, rules, monkeypatch, capsys, hook_event_name="SubagentStop", agent_type="general-purpose", agent_transcript_path="/nowhere")
    # a kind that cannot read a file ends at last, and the person hears it
    asked = [user(out["reason"])] * hook.TRIES
    assert ends(k, rules, monkeypatch, capsys, asked[1:])["decision"] == "block"
    assert "without reading" in ends(k, rules, monkeypatch, capsys, asked)["systemMessage"]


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


def test_extra_settings_reach_both_settings_files(tmp_path, rules):
    k = kept(tmp_path, rules, more={"model": "some-model"})
    assert json.loads(Path(k.settings).read_text())["model"] == "some-model"
    assert json.loads(Path(k.ultracode).read_text())["model"] == "some-model"


def test_hooks_of_more_are_appended_after_the_built_in_ones(tmp_path, rules):
    extra = {"hooks": [{"type": "command", "command": "echo extra", "timeout": 5}]}
    stop = [{"hooks": [{"type": "command", "command": "echo stop"}]}]
    k = kept(tmp_path, rules, more={"hooks": {"SessionStart": [extra], "Stop": stop}})
    hooks = json.loads(Path(k.settings).read_text())["hooks"]
    assert len(hooks["SessionStart"]) == 2 and hooks["SessionStart"][1] == extra
    assert hooks["Stop"] == stop and set(hooks) == {"SessionStart", "SubagentStart", "SubagentStop", "PreToolUse", "Stop"}


def test_claude_md_excludes_of_more_are_joined_to_the_built_in_list(tmp_path, rules):
    k = kept(tmp_path, rules, more={"claudeMdExcludes": ["/x/OTHER.md"]})
    assert json.loads(Path(k.settings).read_text())["claudeMdExcludes"] == [str(rules), "/x/OTHER.md"]


def test_two_different_more_give_two_settings_files_and_one_copy(tmp_path, rules):
    a = kept(tmp_path, rules, more={"model": "a"})
    b = kept(tmp_path, rules, more={"model": "b"})
    assert a.settings != b.settings and a.ultracode != b.ultracode and a.file == b.file
    assert Path(a.file).read_text() == Path(kept(tmp_path, rules).file).read_text()


def test_no_more_gives_the_settings_as_before(tmp_path, rules):
    k = kept(tmp_path, rules)
    plain = kr.settings_of(Path(k.file), [rules])
    assert kr.settings_of(Path(k.file), [rules], more=None) == plain
    assert json.loads(Path(k.settings).read_text()) == plain


# ---------------------------------------------------------------- a change too long to add: the file, and the wait for it

def big(tmp_path, rules, monkeypatch, capsys, source="compact", extra="- Rule number {}.\n"):
    rules.write_text(rules.read_text() + "".join(f"- An old habit, number {i}.\n" for i in range(100)))    # so the whole text is longer than the list
    k = kept(tmp_path, rules)
    rules.write_text(rules.read_text() + "".join(extra.format(i) for i in range(600)))
    said = says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source=source, session_id="s-1")
    file, since, _ = kr.owed(tmp_path / "kept", "s-1")
    return k, Path(file), said["additionalContext"], tmp_path / "t.jsonl"


def record(*results, call="now", sidechain=False, kind="tool_result", at="2099-01-01T00:00:00Z", boundary=False):
    """A transcript: a boundary, then for each text a call and its result, then the call that is made now."""
    out = [{"type": "system", "subtype": "compact_boundary", "timestamp": at}] if boundary else []
    for i, text in enumerate(results):
        out.append({"type": "assistant", "timestamp": at, "message": {"id": f"m{i}", "content": [{"type": "tool_use", "id": f"u{i}"}]}})
        part = {"type": "tool_result", "tool_use_id": f"u{i}", "content": [{"type": "text", "text": text}]} if kind == "tool_result" else {"type": "text", "text": text}
        out.append({"type": "user", "timestamp": at, "isSidechain": sidechain, "message": {"content": [part]}})
    out.append({"type": "assistant", "timestamp": at, "message": {"id": "mn", "content": [{"type": "tool_use", "id": call}]}})
    return "".join(json.dumps(x) + "\n" for x in out)


def numbered(text):
    return "".join(f"{i}\t{ln}\n" for i, ln in enumerate(text.splitlines(), 1))


def acts(k, rules, monkeypatch, capsys, transcript, tool="Edit", given=None, **more):
    monkeypatch.setattr(hook.time, "sleep", lambda _s: None)
    return says(k, rules, monkeypatch, capsys, hook_event_name="PreToolUse", tool_name=tool, tool_input=given or {},
                session_id="s-1", tool_use_id="now", transcript_path=str(transcript), cwd=str(rules.parent), **more)


def denied(said):
    return bool(said) and said.get("permissionDecision") == "deny"


def test_a_change_too_long_to_add_goes_to_one_file_with_only_the_changed_lines(tmp_path, rules, monkeypatch, capsys):
    k, file, said, _ = big(tmp_path, rules, monkeypatch, capsys)
    assert str(file) in said and str(rules) not in said and len(said) < 1000
    assert "Rule number 599" in file.read_text() and "Answer in whole sentences" not in file.read_text()


@pytest.mark.parametrize("more, whole", [(-1, False), (0, False), (1, True)])
def test_a_list_longer_than_the_new_text_gives_the_new_text_whole(tmp_path, rules, monkeypatch, capsys, more, whole):
    same = "# Rules\n\n" + "- Keep this one.\n" * 40
    new = same + ("- A new rule" + "n" * 400 + ".\n") * 30
    def old(n): return same + "- " + "o" * n + "\n"
    def over(n):                                       # by how many letters the list is longer than the new text
        k = kr.keep([write(rules, old(n))], tmp_path / f"try-{n}", today=DAY)
        write(rules, new)
        return len(kr._lines_since(k.file, [rules])) - len(kr.text_of([rules]))
    n = 1 - over(1)
    assert n > 0 and over(n + more) == more
    k = kept(tmp_path, write(rules, old(n + more)))
    write(rules, new)
    said = says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s-1")["additionalContext"]
    file = Path(kr.owed(tmp_path / "kept", "s-1")[0])
    assert str(file) in said and ("in place of the older one" in said) is whole and "every call that changes something is refused" in said
    assert ("- Keep this one." in file.read_text()) is whole and ("o" * 50 not in file.read_text()) is whole and "A new rule" in file.read_text()
    assert file.stat().st_size <= len(kr.text_of([rules])) + len(file.read_text().splitlines())
    t = tmp_path / "t.jsonl"
    t.write_text(record(boundary=True))
    assert denied(acts(k, rules, monkeypatch, capsys, t))
    t.write_text(record(numbered(file.read_text()), boundary=True))
    assert acts(k, rules, monkeypatch, capsys, t) is None and kr.owed(tmp_path / "kept", "s-1") is None


def test_a_way_out_is_not_refused_while_a_file_is_owed_and_pays_nothing(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    out = {"session_id": "s-1", "tool_use_id": "now", "transcript_path": str(t), "cwd": str(tmp_path), "hook_event_name": "PreToolUse",
           "tool_input": {}}
    monkeypatch.setattr(hook.time, "sleep", lambda _s: None)
    def ask(tool): return hook.answer({**out, "tool_name": tool}, k.file, [str(rules)], [], ["mcp__ops__ask_restart"])
    assert ask("mcp__ops__ask_restart") is None
    assert kr.owed(tmp_path / "kept", "s-1")[0] == str(file) and kr.owed(tmp_path / "kept", "s-1")[2] == []
    assert denied(ask("mcp__ops__ask_restart_all")) and denied(ask("Edit"))


def test_the_ways_out_stand_in_the_hook_of_the_settings(tmp_path, rules):
    line = json.loads(Path(kept(tmp_path, rules, ways_out=["mcp__ops__ask_restart"]).settings).read_text())["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
    assert line.endswith("--way-out mcp__ops__ask_restart") and "--way-out" not in Path(kept(tmp_path, rules).settings).read_text()


def test_a_change_of_exactly_the_limit_is_added_and_nothing_is_owed(tmp_path, rules, monkeypatch, capsys):
    k, before = kept(tmp_path, rules), rules.read_text()
    room = kr.MOST - len(kr.changed(k.file, [write(rules, before + "x\n")])) + 1
    write(rules, before + "x" * room + "\n")
    says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s-1")
    assert kr.owed(tmp_path / "kept", "s-1") is None


def test_a_changing_call_waits_for_the_whole_file_and_then_goes_on(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    refusal = acts(k, rules, monkeypatch, capsys, t)
    assert denied(refusal) and str(file) in refusal["permissionDecisionReason"]
    t.write_text(record(numbered(file.read_text()), boundary=True))
    assert acts(k, rules, monkeypatch, capsys, t) is None and kr.owed(tmp_path / "kept", "s-1") is None


def test_two_parts_of_the_file_count_together(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    lines = file.read_text().splitlines(keepends=True)
    t.write_text(record("".join(lines[:300]), "".join(lines[300:]), boundary=True))
    assert acts(k, rules, monkeypatch, capsys, t) is None


def test_a_very_long_line_is_cut_and_still_counts(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys, extra="- " + "word " * 300 + "{}\n")
    assert max(len(ln) for ln in file.read_text().splitlines()) <= kr.WIDE
    t.write_text(record(numbered(file.read_text()), boundary=True))
    assert acts(k, rules, monkeypatch, capsys, t) is None


@pytest.mark.parametrize("near", ["one line missing", "inside a longer line", "only said, not shown", "a helper's", "before the compaction",
                                  "older than the start", "in the same message"])
def test_what_looks_like_a_reading_and_is_not_one(tmp_path, rules, monkeypatch, capsys, near):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    whole = file.read_text()
    body = {"one line missing": lambda: record(whole.replace("+- Rule number 7.\n", ""), boundary=True),
            "inside a longer line": lambda: record("".join(f"> {ln} more\n" for ln in whole.splitlines()), boundary=True),
            "only said, not shown": lambda: record(whole, kind="text", boundary=True),
            "a helper's": lambda: record(whole, sidechain=True, boundary=True),
            "before the compaction": lambda: record(whole) + record(boundary=True),
            "older than the start": lambda: record(whole, at="2000-01-01T00:00:00Z"),
            "in the same message": lambda: record(whole, boundary=True).replace('"id": "mn"', '"id": "m0"')}[near]()
    t.write_text(body)
    assert denied(acts(k, rules, monkeypatch, capsys, t))


def test_a_result_that_reaches_the_record_late_still_counts(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    refusal, note = hook.gate({"session_id": "s-1", "tool_name": "Edit", "tool_use_id": "now", "transcript_path": str(t)},
                              tmp_path / "kept", sleep=lambda _s: t.write_text(record(file.read_text(), boundary=True)))
    assert refusal is None and note is None


@pytest.mark.parametrize("tool, given", [("Read", {}), ("Grep", {}), ("WebSearch", {}), ("ToolSearch", {}), ("Skill", {}),
                                         ("Bash", {"command": "git status"}), ("Bash", {"command": "cd /tmp && grep -r x . 2>/dev/null"}),
                                         ("Bash", {"command": "cat a | head -5"}), ("mcp__notes__list_items", {}),
                                         ("Agent", {"subagent_type": "Explore", "prompt": "look"})])
def test_reading_is_never_refused(tmp_path, rules, monkeypatch, capsys, tool, given):
    k, _, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    assert not denied(acts(k, rules, monkeypatch, capsys, t, tool=tool, given=given))


@pytest.mark.parametrize("tool, given", [("Write", {}), ("Bash", {"command": "grep x f > g"}), ("Bash", {"command": "sed -i s/a/b/ f"}),
                                         ("Bash", {"command": "cat $(rm x)"}), ("Bash", {"command": "git push"}),
                                         ("Bash", {"command": "find . -delete"}), ("Bash", {"command": "ls; touch x"}),
                                         ("mcp__notes__mark_read", {}), ("SendMessage", {}),
                                         ("Agent", {"subagent_type": "general-purpose", "prompt": "do"}),
                                         ("CronCreate", {"prompt": "x"})])
def test_a_call_that_changes_something_waits(tmp_path, rules, monkeypatch, capsys, tool, given):
    k, _, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    assert denied(acts(k, rules, monkeypatch, capsys, t, tool=tool, given=given))


def test_a_scheduled_prompt_is_never_rewritten(tmp_path, rules, monkeypatch, capsys):
    k = kept(tmp_path, rules)
    assert says(k, rules, monkeypatch, capsys, hook_event_name="PreToolUse", tool_name="CronCreate", tool_input={"prompt": "x"},
                session_id="s-2") is None


def test_a_helper_has_the_new_files_already_and_is_not_held(tmp_path, rules, monkeypatch, capsys):
    k, _, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    assert not denied(acts(k, rules, monkeypatch, capsys, t, agent_id="a1"))


def test_after_three_tries_the_call_goes_on_and_the_person_is_told(tmp_path, rules, monkeypatch, capsys):
    k, _, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    clock = [1000.0]
    monkeypatch.setattr(hook.time, "time", lambda: clock[0])
    for _wave in range(hook.WAVES):
        for _call in range(5):                       # calls made together are one try
            assert denied(acts(k, rules, monkeypatch, capsys, t))
        clock[0] += 60
    out = acts(k, rules, monkeypatch, capsys, t)
    assert "without having shown" in out["systemMessage"] and kr.owed(tmp_path / "kept", "s-1") is None


@pytest.mark.parametrize("fault", ["no transcript", "no file", "broken note"])
def test_a_fault_of_the_check_lets_the_call_go_on_and_says_so(tmp_path, rules, monkeypatch, capsys, fault):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    if fault == "no file":
        file.unlink()
    if fault == "broken note":
        (tmp_path / "kept" / "owed" / "s-1").write_text("{")
    out = acts(k, rules, monkeypatch, capsys, t)
    assert not denied(out) and "could not run" in out["systemMessage"]


def test_each_compaction_owes_again_and_a_resume_counts_what_was_read(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(file.read_text(), boundary=True))
    assert acts(k, rules, monkeypatch, capsys, t) is None
    says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="resume", session_id="s-1")
    assert acts(k, rules, monkeypatch, capsys, t) is None        # the reading since the last compaction still holds
    says(k, rules, monkeypatch, capsys, hook_event_name="SessionStart", source="compact", session_id="s-1")
    t.write_text(record(boundary=True))
    assert denied(acts(k, rules, monkeypatch, capsys, t))


def test_the_settings_send_changing_tools_to_the_hook_and_never_block_on_a_fault(tmp_path, rules):
    k = kept(tmp_path, rules)
    entries = json.loads(Path(k.settings).read_text())["hooks"]["PreToolUse"]
    assert [e["matcher"] for e in entries] == ["Agent|Task|Workflow", kr.ACTS] and "onFailure" not in Path(k.settings).read_text()
    assert all(re.search(kr.ACTS, t) for t in ("Bash", "Edit", "mcp__a__b")) and not re.search(kr.ACTS, "Read")


def test_a_message_that_waited_and_is_written_after_the_result_hides_nothing(tmp_path, rules, monkeypatch, capsys):
    k, file, _, t = big(tmp_path, rules, monkeypatch, capsys)
    queued = json.dumps({"type": "user", "timestamp": "2000-01-01T00:00:00Z", "message": {"content": "hello"}}) + "\n"
    t.write_text(record(file.read_text(), boundary=True) + queued)
    assert acts(k, rules, monkeypatch, capsys, t) is None


def test_the_person_is_told_also_when_the_call_that_goes_on_starts_a_helper(tmp_path, rules, monkeypatch, capsys):
    k, _, _, t = big(tmp_path, rules, monkeypatch, capsys)
    t.write_text(record(boundary=True))
    clock = [1000.0]
    monkeypatch.setattr(hook.time, "time", lambda: clock[0])
    given = {"subagent_type": "general-purpose", "prompt": "do"}
    for _wave in range(hook.WAVES):
        assert denied(acts(k, rules, monkeypatch, capsys, t, tool="Agent", given=given))
        clock[0] += 60
    out = acts(k, rules, monkeypatch, capsys, t, tool="Agent", given=given)
    assert "without having shown" in out["systemMessage"] and "<rules>" in out["updatedInput"]["prompt"]


def test_a_refusal_after_the_debt_is_settled_leaves_no_broken_note(tmp_path):
    kr.refused(tmp_path, "s-1", 1.0)
    assert kr.owed(tmp_path, "s-1") is None
