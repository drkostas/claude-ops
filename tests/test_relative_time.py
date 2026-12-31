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
