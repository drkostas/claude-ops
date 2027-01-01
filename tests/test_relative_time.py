"""The relative-time hook: a word such as "today" or "an hour ago" with no date in its sentence is refused in
the text a configured tool or command carries, and a dated word, a word in code or quotes, a placeholder the
tool fills in and a word inside a longer name go through."""
import datetime as dt
import io
import json

import pytest

from claude_ops import cli
from claude_ops.hooks import chain
from claude_ops.hooks import relative_time as rt

TODAY = dt.date(2026, 3, 9)
CONFIG = {"tools": {"mcp__notes__add": ["text", "subject"]},
          "commands": [{"program": "notes.sh", "flags": ["--text"]}],
          "messages": True,
          "placeholders": ["{today}", "{when}"],
          "remedy": "Or write {today}, which the notes tool fills in.",
          "allow": [r"\bthe today view\b"]}


def cfg(**more):
    return rt.Config({**CONFIG, **more})


def found(text, **more):
    return rt.found(text, cfg(**more))


def mcp(text, key="text", tool="mcp__notes__add"):
    return {"tool_name": tool, "tool_input": {key: text, "when": "today"}, "cwd": "/"}


def bash(command, cwd="/"):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


@pytest.mark.parametrize("text, words", [
    ("The queue emptied an hour ago.", ["an hour ago"]),
    ("The deploy broke at 15:48 today.", ["today"]),
    ("I shipped it this morning, and it read green.", ["this morning"]),
    ("Yesterday's run was red.", ["Yesterday"]),
    ("It waits until tonight.", ["tonight"]),
    ("Checked 5m ago and 2 h ago.", ["5m ago", "2 h ago"]),
    ("a few minutes ago it moved", ["a few minutes ago"]),
    ("a couple of days ago", ["a couple of days ago"]),
    ("it lands next week", ["next week"]),
    ("Earlier TODAY the list was empty.", ["TODAY"]),
    # a phrase wrapped over two lines, as a commit message wraps, is still the phrase
    ("seen this\nmorning", ["this morning"]),
    ("seen this  morning", ["this morning"]),
    # ⛔ a date in the NEXT sentence does not date this one
    ("It broke today. On 9 Mar the batch runs.", ["today"]),
    ("It broke today; 9 Mar is the next run", ["today"]),
    ("It broke today\n9 Mar is the next run", ["today"]),
])
def test_a_relative_word_with_no_date_is_found(text, words):
    assert found(text) == words


@pytest.mark.parametrize("text", [
    # a date beside it, before or after, in any of the three shapes
    "The deploy broke at 15:48 today (9 Mar).",
    "On 9 Mar, this morning, it shipped.",
    "yesterday (2026-03-08) it was red",
    "It ran Mar 8, yesterday.",
    "today, 9 March 2026, the list was empty",
    # a date in code beside it still dates it
    "today (`2026-03-09`) the list was empty",
    # quoted, as written somewhere else
    "The 3 Mar report said \"today\" and meant the 3rd.",
    "the note read 'an hour ago' when it was written",
    # code
    "`today`",
    "```\nran today\n```",
    "    indented today",
    # a placeholder the tool fills in, and the placeholder in the same sentence dates the word
    "Read at {now}.",
    "{today}",
    "Read {when}, an hour ago the queue was empty.",
    # "now" is no relative word here, and neither is a word inside a longer name
    "now it reads green",
    "run_today and todays_count and yesterday_rows",
    "the not-today flag",
    # an allow pattern
    "Open the today view.",
    # nothing ago that is an amount of time
    "long ago",
])
def test_what_is_left_alone(text):
    assert found(text) == []


def test_the_words_and_ago_come_from_the_configuration():
    assert found("it shipped today", words=["this morning"]) == []
    assert found("it shipped this morning", words=["this morning"]) == ["this morning"]
    assert found("an hour ago", ago=False) == []
    assert found("today", words=[]) == []
    assert rt.found("today it shipped", rt.Config({"tools": {"t": ["x"]}})) == ["today"]   # the defaults


def test_check_refuses_with_the_word_and_the_date():
    c = cfg()
    why = rt.check(mcp("The queue emptied an hour ago."), c, today=TODAY)
    assert why.startswith('"an hour ago" is true only on the day it is written, and this text is read later. '
                          "Write the date it means (today is Mon 9 Mar 2026)")
    assert why.endswith("Or write {today}, which the notes tool fills in.")
    assert "\n" not in why
    assert rt.check(mcp("ran today", key="when"), c, today=TODAY) is None           # `when` is never read
    assert rt.check(mcp("ran today", key="subject"), c, today=TODAY) is not None
    why = rt.check(bash("notes.sh add --text 'ran today, red yesterday, red today'"), c, today=TODAY)
    assert why.startswith('"today" and "yesterday" are true only on the day they are written')
    assert rt.check(mcp("ran today"), rt.Config(), today=TODAY) is None             # no configuration, no check
    assert "Or write" not in rt.check(mcp("ran today"), cfg(remedy=""), today=TODAY)


def test_a_commit_message_and_a_pull_request_body(tmp_path):
    msg = tmp_path / "msg.txt"
    msg.write_text("Fix the reader\n\nThe queue was empty this morning.\n")
    c = cfg()
    assert rt.check(bash(f"git -C {tmp_path} commit -F {msg}", tmp_path), c, today=TODAY) is not None
    msg.write_text("Fix the reader\n\nThe queue was empty on the morning of 9 Mar.\n")
    assert rt.check(bash(f"git -C {tmp_path} commit -F {msg}", tmp_path), c, today=TODAY) is None
    assert rt.check(bash("gh pr create --title t --body 'empty since yesterday'", tmp_path), c, today=TODAY)
    assert rt.check(bash("gh pr create --title t --body 'empty since yesterday'", tmp_path), cfg(messages=False),
                    today=TODAY) is None


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "relative-time.json"
    path.write_text(json.dumps(CONFIG))
    return path


def test_main_reads_the_config_and_says_blocked(config, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp("an hour ago it ran"))))
    assert rt.main(["--config", str(config)]) == 2
    assert capsys.readouterr().err.startswith("Blocked: ")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp("on 9 Mar, an hour before noon, it ran"))))
    assert rt.main(["--config", str(config)]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert rt.main(["--config", str(config)]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp("an hour ago it ran"))))
    assert rt.main(["--config", str(config.parent / "missing.json")]) == 0
    monkeypatch.setenv(rt.CONFIG_ENV, str(config))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(mcp("an hour ago it ran"))))
    assert rt.main([]) == 2


def test_the_cli_and_the_chain_offer_the_hook(config, monkeypatch):
    assert any(h.get("matcher") == "Bash|Write|Edit|MultiEdit|mcp__.*"
               and h["hooks"][0]["command"] == "claude-ops hook relative-time"
               for h in cli.HOOKS["PreToolUse"])
    monkeypatch.setenv(rt.CONFIG_ENV, str(config))
    call = json.dumps(mcp("an hour ago it ran"))
    monkeypatch.setattr("sys.stdin", io.StringIO(call))
    assert cli.main(["hook", "relative-time"]) == 2
    rc, out, err = chain.run_module("claude_ops.hooks.relative_time", ["--config", str(config)], call)
    assert rc == 2 and err.startswith("Blocked:") and out == ""
    rc, out, err = chain.run_module("claude_ops.hooks.relative_time", ["--config", str(config)],
                                    json.dumps(mcp("nothing timed")))
    assert rc == 0 and err == ""


def test_a_text_built_in_a_variable_is_read_and_an_unread_part_is_named(tmp_path, monkeypatch, capsys):
    def call(command):
        return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"}
    assert rt.check(call('T="it broke today"; notes.sh add --text "$T"'), cfg(), TODAY)
    assert rt.check(call('T="it broke on 9 Mar"; notes.sh add --text "$T"'), cfg(), TODAY) is None
    path = tmp_path / "c.json"
    path.write_text(json.dumps(CONFIG))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call('notes.sh add --text "$(tail -1 log)"'))))
    assert rt.main(["--config", str(path)]) == 0
    assert "$(tail -1 log)" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]


# --- --stamp: the day of writing goes at the end of the text ------------------------------------------------

LINE = "(Written on 9 Mar 2026.)"


def stamp(given, tool="mcp__notes__add", **more):
    payload = {"tool_name": tool, "tool_input": given, "cwd": "/"}
    answer = rt.stamped(payload, cfg(**{"stamp_fields": {"mcp__notes__add": ["text"]}, **more}), TODAY)
    return json.loads(answer)["hookSpecificOutput"] if answer else None


def test_the_day_of_writing_goes_at_the_end_of_the_text_and_nothing_else_changes():
    given = {"text": "It broke today.\nAn hour ago it ran.\n", "subject": "The deploy", "when": "2026-04-01", "n": [1, {"a": None}]}
    out = stamp(given)
    assert out["updatedInput"] == {**given, "text": f"It broke today.\nAn hour ago it ran.\n\n{LINE}"}
    assert LINE in out["additionalContext"] and "text" in out["additionalContext"]
    assert "permissionDecision" not in out


def test_a_line_that_is_there_already_dates_nothing():
    # a message quoted at the end of another brings the line of its own day along
    quoted = "It broke today.\n\nYou wrote:\nThe queue is empty.\n\n(Written on 1 Mar 2026.)"
    assert found(quoted) == ["today"]
    assert stamp({"text": quoted})["updatedInput"]["text"] == f"{quoted}\n\n{LINE}"
    assert found(f"It broke today.\n\n{LINE}") == ["today"]


@pytest.mark.parametrize("given, more", [
    ({"text": "all is well", "subject": "Done today"}, {}),                     # the word is in another field
    ({"text": "It broke today", "subject": "Done today"}, {}),                  # one field of two
    ({"text": "It broke today"}, {"stamp_fields": {}}),
    ({"text": "It broke today"}, {"stamp_fields": {"mcp__notes__other": ["text"]}}),   # named for another tool
    ({"text": ["It broke today"]}, {}),                                         # a list is not a text
    ({"text": "It broke on 9 Mar"}, {}),                                        # nothing was refused
])
def test_anything_else_is_not_stamped(given, more):
    assert stamp(given, **more) is None


@pytest.mark.parametrize("tool, given", [
    ("Bash", {"command": "notes.sh --text 'it broke today'", "text": "it broke today"}),
    ("Bash", {"command": "git commit -m 'it broke today'"}),
    ("Write", {"file_path": "/n/a.md", "content": "it broke today", "text": "it broke today"}),
    ("mcp__other__add", {"text": "it broke today"}),
])
def test_only_a_configured_tool_is_stamped(tool, given):
    assert stamp(given, tool=tool) is None


def run_main(monkeypatch, capsys, path, payload, *flags):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = rt.main(["--config", str(path), *flags])
    got = capsys.readouterr()
    return code, got.out, got.err


def test_main_stamps_with_the_flag_alone_and_a_fault_refuses(tmp_path, monkeypatch, capsys):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({**CONFIG, "stamp_fields": {"mcp__notes__add": ["text"]}}))
    payload = mcp("It broke today")
    assert run_main(monkeypatch, capsys, path, payload)[0] == 2
    code, out, err = run_main(monkeypatch, capsys, path, payload, "--stamp")
    assert code == 0 and not err and "(Written on " in json.loads(out)["hookSpecificOutput"]["updatedInput"]["text"]
    code, out, err = run_main(monkeypatch, capsys, path, mcp("Done today", key="subject"), "--stamp")
    assert code == 2 and not out and err.startswith("Blocked:")
    monkeypatch.setattr(rt.ending, "faulted", lambda: True)
    assert run_main(monkeypatch, capsys, path, payload, "--stamp")[0] == 2
    monkeypatch.setattr(rt.ending, "faulted", lambda: False)
    monkeypatch.setattr(rt, "stamped", lambda *a: 1 / 0)
    assert run_main(monkeypatch, capsys, path, payload, "--stamp")[0] == 2


def test_the_chain_passes_the_stamped_call_on(tmp_path, monkeypatch):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({**CONFIG, "stamp_fields": {"mcp__notes__add": ["text"]}}))
    step = {"module": "claude_ops.hooks.relative_time", "args": ["--config", str(path), "--stamp"]}
    code, out, err = chain.chain(json.dumps(mcp("It broke today")), [step])
    assert code == 0 and "(Written on " in json.loads(out)["hookSpecificOutput"]["updatedInput"]["text"], (out, err)
