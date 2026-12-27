import io
import json

import pytest

from claude_ops.hooks import ask_what_you_need as ask
from claude_ops.hooks import context_monitor as cm


def turn(text, asked=False):
    recs = [{"type": "user", "message": {"content": "do it"}}]
    if asked:
        recs.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "AskUserQuestion"}]}})
        recs.append({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}})
    recs.append({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
    return recs


REPORT = "### What I did\nstuff\n\n### What I need from you\nPick red or blue.\n\n### What's next\nmore"


def test_section_is_found_in_any_heading_style():
    assert ask.section_text(REPORT) == "Pick red or blue."
    assert ask.section_text("**What I need from you**\nA key.") == "A key."
    assert ask.section_text("What I need from you:\nA key.\n---\nend") == "A key."
    assert ask.section_text("no such section") is None


def test_blocks_an_unasked_request_only():
    assert "Pick red or blue" in ask.check(turn(REPORT))
    assert ask.check(turn(REPORT, asked=True)) is None
    assert ask.check(turn(REPORT.replace("Pick red or blue.", "Nothing, going on with X."))) is None
    assert ask.check(turn("plain answer")) is None


def test_a_tool_result_is_not_the_user_speaking():
    recs = turn(REPORT, asked=True)
    # the AskUserQuestion happened after the user's message, before a tool result, so it counts
    assert ask.check(recs) is None


def test_custom_heading():
    text = "## Open questions\nWhich port?"
    assert ask.check(turn(text)) is None
    assert ask.check(turn(text), heading="Open questions") is not None


def test_ask_main_fails_open_and_respects_stop_hook_active(monkeypatch, tmp_path, capsys):
    import io
    t = tmp_path / "t.jsonl"
    t.write_text("".join(json.dumps(r) + "\n" for r in turn(REPORT)))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t)})))
    assert ask.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["hookEventName"] == "Stop"
    assert "Pick red or blue" in out["hookSpecificOutput"]["additionalContext"]
    assert "decision" not in out  # feedback, never a blocking error
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t), "stop_hook_active": True})))
    assert ask.main() == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert ask.main() == 0
    assert capsys.readouterr().out == ""


def setup_monitor(tmp_path, monkeypatch, threshold=100):
    monkeypatch.setattr(cm, "STATE", tmp_path / "state")
    monkeypatch.setattr(cm, "THRESHOLD", threshold)
    t = tmp_path / "t.jsonl"
    t.write_text("".join(json.dumps({"message": {"content": "word " * 50}}) + "\n" for _ in range(20)))
    return {"transcript_path": str(t), "session_id": "s1"}, t


def test_small_transcripts_make_no_api_call(tmp_path, monkeypatch):
    ev, _ = setup_monitor(tmp_path, monkeypatch, threshold=10**9)
    assert cm.check(ev, counter=lambda t: 1 / 0) is None


def test_warns_once_then_again_after_a_compaction(tmp_path, monkeypatch):
    ev, t = setup_monitor(tmp_path, monkeypatch)
    out = cm.check(ev, counter=lambda text: 5000)
    assert "5,000" in out["hookSpecificOutput"]["additionalContext"]
    assert cm.check(ev, counter=lambda text: 5000) is None  # once
    cm.mark(ev)
    assert (tmp_path / "state" / "s1.compact-offset").read_text() == str(t.stat().st_size)
    assert cm.check(ev, counter=lambda text: 1 / 0) is None  # nothing live after the mark
    with t.open("a") as f:
        f.write("".join(json.dumps({"message": {"content": "new " * 50}}) + "\n" for _ in range(20)))
    seen = []
    assert cm.check(ev, counter=lambda text: seen.append(text) or 5000) is not None
    assert "word" not in seen[0] and "new" in seen[0]  # only what came after the compaction


def test_below_threshold_and_a_failed_count_stay_quiet(tmp_path, monkeypatch):
    ev, _ = setup_monitor(tmp_path, monkeypatch)
    assert cm.check(ev, counter=lambda t: 10) is None
    assert cm.check(ev, counter=lambda t: (_ for _ in ()).throw(OSError("offline"))) is None


def test_compact_prompt_is_included(tmp_path, monkeypatch):
    p = tmp_path / "prompt.md"
    p.write_text("KEEP EVERYTHING")
    monkeypatch.setattr(cm, "PROMPT_FILE", str(p))
    assert "KEEP EVERYTHING" in cm.nudge(900_000)


def asked_with(text, tool):
    recs = [{"type": "user", "message": {"content": "do it"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": tool}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}]
    return recs


def test_another_configured_ask_tool_counts_and_is_named_in_the_words():
    tools = ("mcp__tickets__ask", "AskUserQuestion")
    assert ask.check(asked_with(REPORT, "mcp__tickets__ask"), tools=tools) is None
    assert ask.check(asked_with(REPORT, "AskUserQuestion"), tools=tools) is None
    why = ask.check(turn(REPORT), tools=tools)
    assert why and "call mcp__tickets__ask this turn" in why and "Call mcp__tickets__ask now" in why
    assert ask.check(asked_with(REPORT, "mcp__tickets__ask")) is not None, "by default only AskUserQuestion counts"


# A "Nothing" section that says a question waits must name that question's id.
def nothing_report(line):
    return f"### What I did\nstuff\n\n### What I need from you\n{line}\n\n### What's next\nmore"


def script(tmp_path, text, code=0):
    f = tmp_path / "open.sh"
    f.write_text(f"#!/bin/sh\nprintf '%s' '{text}'\nexit {code}\n")
    f.chmod(0o755)
    return str(f)


def test_waiting_line_with_no_id_is_held(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    why = ask.check(turn(nothing_report("Nothing new. Your question is on your phone.")))
    assert why and "names no question id" in why
    for phrase in ("Nothing new. The three idea questions are on your list.",
                   "Nothing new. A question is awaiting your answer.",
                   "None. It waits for you."):
        assert ask.check(turn(nothing_report(phrase))), phrase


def test_waiting_line_with_an_id_passes_when_no_command_is_set(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    assert ask.check(turn(nothing_report("Nothing new. Your question 253265f8 is on your phone."))) is None


@pytest.mark.parametrize("line", [
    "No question from me waits on your phone.",
    "No question of mine waits for you.",
    "Nothing from me waits on your phone.",
    "Nothing is waiting for your answer.",
    "None of my questions is waiting on your phone.",
    "I have no open questions on your phone.",
    "No question from me waits for you on your phone.",
])
def test_a_line_that_denies_a_waiting_question_passes(monkeypatch, line):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    assert ask.check(turn(nothing_report("Nothing. " + line))) is None
    assert ask.check(turn("Done.\n\nYou do not need to do anything. " + line),
                     no_decision="You do not need to do anything") is None


@pytest.mark.parametrize("line", [
    "Nothing new, your answer waits on your phone.",
    "Nothing new. Your answer waits on your phone.",
    "Nothing beyond the two questions on your phone.",
    "Nothing else is on your phone.",
    "No answer yet to one question on your phone.",
    "No hurry, the question is on your phone.",
    "No question from me waits for you. Your answer to another one waits on your phone.",
])
def test_a_line_that_starts_with_no_and_announces_a_question_is_held(monkeypatch, line):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    assert "names no question id" in ask.check(turn(nothing_report("Nothing. " + line)))


@pytest.mark.parametrize("line, held", [
    ("On Monday 4 March at 10:00 the paint question comes back to your phone.", False),
    ("Tomorrow the paint question goes to your phone.", False),
    ("The paint question is back on your phone.", True),
    ("The paint question comes to your phone.", True),
    ("The shop opens on Monday. The paint question comes back to your phone.", True),
    ("On Monday the paint question went to your phone.", True),
    ("On Monday the plan comes back to your phone. The paint question waits on your phone.", True),
])
def test_a_question_that_comes_on_a_named_later_day_does_not_wait_now(monkeypatch, line, held):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    assert bool(ask.check(turn(nothing_report("Nothing. " + line)))) is held


@pytest.mark.parametrize("line, held", [
    ("I write to you when the box works on your phone.", False),
    ("You hear from me once the new app is on your phone.", False),
    ("Nothing more happens until the mail appears on your phone.", False),
    ("The restart is on your phone.", True),
    ("The question waits until Monday on your phone.", True),
    ("I asked once and the plan is on your phone.", True),
    ("When you have a minute, the plan is on your phone.", True),
    ("I go on when the answer to the question is on your phone.", True),
])
def test_a_thing_that_is_not_there_yet_is_no_waiting_question(monkeypatch, line, held):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    assert bool(ask.check(turn(nothing_report("Nothing. " + line)))) is held


def test_near_misses_that_say_nothing_is_waiting_stay_untouched(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    for line in ("Nothing new. The team will put the plan to you.",
                 "Nothing. Going on with the build.",
                 "Nothing new. Phone support has been called."):
        assert ask.check(turn(nothing_report(line))) is None, line


def test_an_id_must_be_eight_hex_with_a_digit(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    # a plain word of eight hex letters, a 7-character token and a 9-character token are not ids
    for line in ("Nothing new. The question deadbeef is on your phone.",
                 "Nothing new. The question 253265f is on your phone.",
                 "Nothing new. The question 253265f81 is on your phone."):
        assert ask.check(turn(nothing_report(line))), line


def test_an_id_that_is_not_open_is_held(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_OPS_ASK_OPEN_COMMAND", script(tmp_path, "921f9119\n0a1b2c3d4"))
    why = ask.check(turn(nothing_report("Nothing new. Question 253265f8 is on your phone.")))
    assert why and "253265f8" in why and "not among the open" in why
    assert ask.check(turn(nothing_report("Nothing new. Question 921f9119 is on your phone."))) is None


def test_a_full_length_id_in_the_list_matches_the_short_one(monkeypatch, tmp_path):
    full = "253265f8-7c13-48dc-a9b9-67b40748eb47"
    monkeypatch.setenv("CLAUDE_OPS_ASK_OPEN_COMMAND", script(tmp_path, full))
    assert "253265f8" in ask.open_ids()
    assert ask.check(turn(nothing_report("Nothing new. Question 253265f8 is on your phone."))) is None


def test_two_ids_pass_when_one_is_open(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_OPS_ASK_OPEN_COMMAND", script(tmp_path, "921f9119"))
    assert ask.check(turn(nothing_report("Nothing new. 253265f8 and 921f9119 are on your phone."))) is None


def test_a_command_that_cannot_answer_lets_the_turn_end(monkeypatch, tmp_path):
    line = "Nothing new. Question 253265f8 is on your phone."
    for cmd in (script(tmp_path, "921f9119", code=3), script(tmp_path, "no ids here"),
                str(tmp_path / "missing-command"), "   "):
        monkeypatch.setenv("CLAUDE_OPS_ASK_OPEN_COMMAND", cmd)
        assert ask.open_ids() is None
        assert ask.check(turn(nothing_report(line))) is None, cmd


def test_a_slow_command_lets_the_turn_end(monkeypatch, tmp_path):
    f = tmp_path / "slow.sh"
    f.write_text("#!/bin/sh\nsleep 5\nprintf 921f9119\n")
    f.chmod(0o755)
    monkeypatch.setattr(ask, "OPEN_COMMAND_SECONDS", 0.2)
    monkeypatch.setenv("CLAUDE_OPS_ASK_OPEN_COMMAND", str(f))
    assert ask.open_ids() is None


def test_the_check_can_be_turned_off_or_reworded(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    line = "Nothing new. Your question is on your phone."
    monkeypatch.setenv("CLAUDE_OPS_ASK_WAITING", "off")
    assert ask.check(turn(nothing_report(line))) is None
    monkeypatch.setenv("CLAUDE_OPS_ASK_WAITING", r"in your inbox")
    assert ask.check(turn(nothing_report(line))) is None
    assert ask.check(turn(nothing_report("Nothing new. It sits in your inbox."))) is not None
    monkeypatch.setenv("CLAUDE_OPS_ASK_WAITING", "(")  # a broken pattern checks nothing
    assert ask.check(turn(nothing_report(line))) is None


def test_a_waiting_line_is_not_held_when_the_question_was_asked_this_turn(monkeypatch):
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    assert ask.check(turn(nothing_report("Nothing new. Your question is on your phone."), asked=True)) is None


def test_main_holds_a_waiting_line_once(monkeypatch, tmp_path, capsys):
    import io
    monkeypatch.delenv("CLAUDE_OPS_ASK_OPEN_COMMAND", raising=False)
    t = tmp_path / "t.jsonl"
    t.write_text("".join(json.dumps(r) + "\n" for r in turn(nothing_report("Nothing new. It is on your phone."))))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t)})))
    assert ask.main() == 0
    assert "names no question id" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t), "stop_hook_active": True})))
    assert ask.main() == 0
    assert capsys.readouterr().out == ""


# A report without headings: how a paragraph opens says whether a decision is asked for.
OPENINGS = {"decide": "You need to decide", "no_decision": "You do not need to do anything"}
TOLD = "**The build is live.** It went out at noon.\n\n{}\n\nI raised 5e186818 about the slow step."


def test_a_paragraph_that_asks_for_a_decision_is_held_unless_it_was_asked():
    text = TOLD.format("**You need to decide which port the server takes.** 80 is free,\nand 8080 is not.")
    why = ask.check(turn(text), **OPENINGS)
    assert why and "a paragraph that starts with 'You need to decide'" in why
    assert "which port the server takes" in why and "and 8080 is not" in why and "5e186818" not in why
    assert "start the paragraph with 'You do not need to do anything' and name the question's id" in why
    assert ask.check(turn(text, asked=True), **OPENINGS) is None
    assert ask.check(turn(text)) is None, "without the setting no opening is looked for"


def test_a_paragraph_that_says_nothing_is_asked_goes_through():
    for line in ("You do not need to do anything.", "You do not need to do anything. The next step starts by itself.",
                 "You need to decide nothing."):
        assert ask.check(turn(TOLD.format(line)), **OPENINGS) is None, line


def test_an_opening_counts_only_where_a_line_starts_with_it():
    for text in ('The rule says that a report ends with "You need to decide" when something is asked.',
                 "You need to decided nothing here, it is a typing error.",
                 "```\nYou need to decide which port the server takes.\n```\nThat is the example."):
        assert ask.check(turn(text), **OPENINGS) is None, text
    assert ask.check(turn("- You need to decide which port the server takes."), **OPENINGS)
    assert ask.check(turn("```\nport 80\n```\nYou need to decide which port the server takes."), **OPENINGS)


def test_a_paragraph_that_says_a_question_waits_names_it(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_OPS_ASK_OPEN_COMMAND", script(tmp_path, "921f9119"))
    waits = "You do not need to do anything new. Your question {} on your phone."
    why = ask.check(turn(TOLD.format(waits.format("is"))), **OPENINGS)
    assert why and "names no question id" in why and "paragraph that starts with 'You do not need to do anything'" in why
    why = ask.check(turn(TOLD.format(waits.format("253265f8 is"))), **OPENINGS)
    assert why and "not among the open" in why
    assert ask.check(turn(TOLD.format(waits.format("921f9119 is"))), **OPENINGS) is None


def test_both_forms_are_read_while_the_openings_are_set():
    assert "Pick red or blue" in ask.check(turn(REPORT), **OPENINGS)
    both = nothing_report("Nothing.") + "\n\nYou need to decide which port the server takes."
    assert "which port" in ask.check(turn(both), **OPENINGS)
    assert ask.check(turn(both)) is None


def test_the_openings_are_read_from_the_environment(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    t = tmp_path / "t.jsonl"
    t.write_text("".join(json.dumps(r) + "\n" for r in turn(TOLD.format("You need to decide which port."))))
    env = {**os.environ, "PYTHONPATH": str(Path(ask.__file__).parents[2])}
    for name in ("CLAUDE_OPS_ASK_DECIDE", "CLAUDE_OPS_ASK_NO_DECISION"):
        env.pop(name, None)

    def answer(**more):
        return subprocess.run([sys.executable, "-m", "claude_ops.hooks.ask_what_you_need"], env={**env, **more}, text=True,
                              input=json.dumps({"transcript_path": str(t)}), capture_output=True, check=True, timeout=60).stdout
    assert answer() == ""
    assert "which port" in answer(CLAUDE_OPS_ASK_DECIDE="You need to decide")


def test_ask_reads_the_last_turn_of_the_file_past_a_half_written_line(tmp_path, monkeypatch, capsys):
    asks = {"type": "assistant", "message": {"content": [{"type": "text", "text": "## What I need from you\n\nWhich port?"}]}}
    done = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}
    said = {"type": "user", "message": {"content": "go"}}

    def answer(*records, tail=""):
        t = tmp_path / "t.jsonl"
        t.write_text("".join(json.dumps(r) + "\n" for r in records) + tail)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t)})))
        assert ask.main() == 0
        return capsys.readouterr().out
    assert answer(said, asks, said, done) == ""
    assert "Which port?" in answer(said, done, said, asks)
    assert "Which port?" in answer(said, done, said, asks, tail='{"type": "assis')


def test_ask_reads_a_final_text_that_is_not_in_the_file_yet(tmp_path, monkeypatch, capsys):
    t = tmp_path / "t.jsonl"

    def answer(said, *records):
        t.write_text("".join(json.dumps(r) + "\n" for r in ({"type": "user", "message": {"content": "go"}}, *records)))
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": str(t), "last_assistant_message": said})))
        assert ask.main() == 0
        return capsys.readouterr().out
    asked = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": ask.ASK_TOOLS[0], "input": {}}]}}
    assert "Which port?" in answer("## What I need from you\n\nWhich port?")
    assert answer("## What I need from you\n\nWhich port?", asked) == ""
    assert answer("All done.") == ""
