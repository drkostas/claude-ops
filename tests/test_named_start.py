"""The named-start hook: a program that starts Claude Code says who it is, why and at what price, or is refused before a
model reads anything, and a session a person types in is never judged."""
import io
import json

import pytest

from claude_ops.hooks import named_start as ns

FULL = {"CLAUDE_OPS_START_BY": "nightly-summary", "CLAUDE_OPS_START_WHY": "the summary\nof the day",
        "CLAUDE_OPS_START_PRICE": "0.2 points"}


@pytest.fixture
def start(tmp_path, monkeypatch, capsys):
    log = tmp_path / "logs" / "starts.jsonl"

    def run(entry="sdk-cli", says=FULL, **settings):
        for _key, name, _words in ns.SAYS:
            monkeypatch.delenv(name, raising=False)
        for name, text in says.items():
            monkeypatch.setenv(name, text)
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entry)
        config = tmp_path / "c.json"
        config.write_text(json.dumps({"log": str(log), **settings}))
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"hook_event_name": "UserPromptSubmit", "session_id": "s-1", "cwd": "/work", "prompt": "a private sentence"})))
        rc = ns.main(["--config", str(config)])
        return rc, capsys.readouterr().err, [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return run


def test_a_start_that_says_all_three_goes_on_and_is_written_down(start):
    rc, err, lines = start()
    assert (rc, err) == (0, "")
    assert lines[0] | {"at": ""} == {"at": "", "session": "s-1", "folder": "/work", "by": "nightly-summary",
                                     "why": "the summary of the day", "price": "0.2 points", "missing": [], "refused": False}


def test_a_start_without_a_name_is_refused_and_told_what_to_set(start):
    rc, err, lines = start(says={}, remedy="See the notes.")
    assert rc == 2 and err.startswith("Blocked: ") and err.rstrip().endswith("See the notes.")
    assert all(name in err for _key, name, _words in ns.SAYS)
    assert lines[0]["missing"] == ["by", "why", "price"] and lines[0]["refused"] is True


@pytest.mark.parametrize("name", list(FULL))
def test_each_of_the_three_is_wanted_and_blanks_are_no_answer(start, name):
    rc, err, _lines = start(says={**FULL, name: "  "})
    assert rc == 2 and name in err and not any(other in err for other in FULL if other != name)


def test_a_person_who_types_is_neither_judged_nor_written_down(start):
    assert start(entry="cli", says={}) == (0, "", [])


def test_counting_refuses_nothing_and_still_writes_the_line(start):
    rc, err, lines = start(says={}, mode="count")
    assert (rc, err) == (0, "") and lines[0]["missing"] and lines[0]["refused"] is False


def test_the_prompt_is_never_written(start):
    assert "private" not in json.dumps(start()[2]) + json.dumps(start(says={})[2])


def test_a_log_that_cannot_be_written_does_not_let_an_unnamed_start_through(start, tmp_path):
    (tmp_path / "file").write_text("")
    assert start(says={}, log=str(tmp_path / "file" / "starts.jsonl"))[0] == 2


def test_without_settings_nothing_happens(start, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(ns.CONFIG_ENV, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert ns.main([]) == 0 and not (tmp_path / "home").exists()
