"""The unexplained-words hook: a message to a person that uses a project's own word without saying what it is gets
refused with the word's plain meaning, or only counted, and a word that is explained, or is part of a name, goes through."""
import io
import json

import pytest

from claude_ops import cli
from claude_ops.hooks import unexplained_words as uw

GLOSSARY = {"relay": "the program that passes calls on",
            "canary": {"meaning": "the one server that gets a change first", "forms": ["canaries"],
                       "explained_by": ["first server"]},
            "blue lane": "the queue for small changes"}
CONFIG = {"tools": {"mcp__messages__send": ["subject", "text", "questions"]},
          "commands": [{"program": "send.sh", "flags": ["--text"]}], "glossary": GLOSSARY}


def names(text, **more):
    return [w.name for w in uw.found(text, uw.Config({**CONFIG, **more}))]


def call(tool="mcp__messages__send", **args):
    return {"tool_name": tool, "tool_input": args, "cwd": "/"}


@pytest.mark.parametrize("text, words", [
    ("The relay is down.", ["relay"]),
    ("RELAY down again", ["relay"]),
    ("Two canaries failed, and the relay with them.", ["canary", "relay"]),
    ("It waits in the blue\nlane.", ["blue lane"]),
    ("The relay, now fixed, works.", ["relay"]),
    ("Relay: done.", ["relay"]),
    ("It passed the relay (see below) and the relay is fast.", []),
    ('He asked about the "relay".', ["relay"]),
    ("Restart the relay.", ["relay"]),
])
def test_a_word_nobody_explained_is_named_in_the_order_it_stands(text, words):
    assert names(text) == words


@pytest.mark.parametrize("text", [
    "The relay (the program that passes calls on) is down.",
    "The relay, the program that passes calls on, is down.",
    "The relay, which passes calls on, is down.",
    "A relay is a program that passes calls on. The relay broke.",
    "The relay broke. Relay means a program that passes calls on.",
    "Relay: the program that passes calls on.",
    "The program that passes calls on (the relay) is down.",
    "The program that passes calls on (called the relay) is down.",
    "The relay \u2013 the program that passes calls on \u2013 is down.",
    "The canary broke, so the first server is off.",
])
def test_a_word_the_message_explains_goes_through(text):
    assert names(text) == []


@pytest.mark.parametrize("text", [
    "Open relay.py, ~/work/relay/notes.md or https://example.org/relay.",
    "The `relay` flag and relay-2 are names.",
    "Relayed calls and a relaying program are other words.",
    "The branch fix/relay is merged.",
])
def test_a_word_in_code_or_inside_a_name_is_left_alone(text):
    assert names(text) == []


def test_an_allowed_phrase_is_left_alone_and_only_that_phrase():
    assert names("The relay race was fun.", allow=[r"relay race"]) == []
    assert names("The relay race stopped the relay.", allow=[r"relay race"]) == ["relay"]


def test_all_texts_of_one_call_are_one_message():
    cfg = uw.Config(CONFIG)
    explained = call(subject="The relay is down", text="The relay (the program that passes calls on) stopped.")
    assert uw.unexplained(explained, cfg) == []
    nested = call(questions=[{"id": "q1", "text": "Restart the relay?", "choices": ["Yes", "No"]}])
    assert [w.name for w in uw.unexplained(nested, cfg)] == ["relay"]


def test_only_the_named_tools_arguments_and_commands_are_read():
    cfg = uw.Config(CONFIG)
    assert uw.unexplained(call(tool="mcp__other__send", text="The relay is down."), cfg) == []
    assert uw.unexplained(call(note="The relay is down."), cfg) == []
    assert uw.unexplained(call(tool="Bash", command="echo 'the relay is down'"), cfg) == []
    assert [w.name for w in uw.unexplained(call(tool="Bash", command="send.sh --text 'The relay is down.'"), cfg)] == ["relay"]


def test_a_program_with_a_subcommand_reads_only_those_calls():
    cfg = uw.Config({**CONFIG, "commands": [{"program": "send.sh tell", "flags": ["--text"]}]})

    def names_of(command):
        return [w.name for w in uw.unexplained(call(tool="Bash", command=command), cfg)]
    assert names_of("~/bin/send.sh tell --text 'The relay is down.'") == ["relay"]
    assert names_of("~/bin/send.sh note --text 'The relay is down.'") == []
    assert names_of("send.sh --text 'tell'; echo 'the relay'") == []


def run(tmp_path, monkeypatch, capsys, payload, **more):
    (tmp_path / "words.json").write_text(json.dumps({**CONFIG, **more}))
    monkeypatch.setenv("CLAUDE_OPS_UNEXPLAINED_WORDS_CONFIG", str(tmp_path / "words.json"))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return cli.main(["hook", "unexplained-words"]), capsys.readouterr()


def test_a_refusal_gives_the_plain_meaning_and_the_remedy(tmp_path, monkeypatch, capsys):
    code, out = run(tmp_path, monkeypatch, capsys, call(text="The relay is down."), remedy="The list is in words.json.")
    assert code == 2 and out.err.startswith("Blocked: ")
    assert '"relay" (the program that passes calls on)' in out.err and "The list is in words.json." in out.err


def test_counting_refuses_nothing_and_never_logs_the_text(tmp_path, monkeypatch, capsys):
    log = tmp_path / "state" / "words.jsonl"
    code, out = run(tmp_path, monkeypatch, capsys, call(text="The relay is down, dear quuxcorp."), mode="count", log=str(log))
    assert code == 0 and out.err == ""
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(x["tool"], x["words"]) for x in lines] == [("mcp__messages__send", ["relay"])] and "quuxcorp" not in log.read_text()
    code, _out = run(tmp_path, monkeypatch, capsys, call(text="All is well."), mode="count", log=str(log))
    assert code == 0 and len(log.read_text().splitlines()) == 1


def test_without_a_glossary_nothing_is_read():
    assert uw.unexplained(call(text="The relay is down."), uw.Config({**CONFIG, "glossary": {}})) == []
