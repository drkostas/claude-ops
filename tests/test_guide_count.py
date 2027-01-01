"""The hook that counts, for each act of a described kind, whether its guide was shown. It never refuses."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_ops.hooks import ending, guide_count, guide_shown
from test_guide_shown import GUIDE, Talk, earlier, numbered, payload, slow_talk

SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture(autouse=True)
def unhurried(monkeypatch):
    monkeypatch.setattr(guide_shown, "LIMIT", 30.0)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(tmp_path / "state"))
    (tmp_path / "charts.md").write_text(GUIDE)
    (tmp_path / "rules.json").write_text(json.dumps({"charts": {"file": "charts.md"}}))
    (tmp_path / "settings.json").write_text(json.dumps({"rules": "rules.json", "moments": [
        {"name": "chart", "command": r"\bmake chart\b", "unless": {"command": "--dry-run"}, "rules": ["charts"]}]}))
    return tmp_path


def run(home, sent, monkeypatch, capsys, *words):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(sent)))
    rc = guide_count.main(["--config", str(home / "settings.json"), *words])
    out = capsys.readouterr()
    assert (rc, out.out, out.err) == (0, "", "")


def lines(home):
    path = home / "state" / "guide-count.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def count(home, talk, monkeypatch, capsys, command="make chart", **more):
    sent = payload(talk.save(), **more)
    sent["tool_input"] = {"command": command}
    run(home, sent, monkeypatch, capsys)
    return lines(home)


def test_a_missing_guide_would_hold(home, monkeypatch, capsys):
    t = Talk(home)
    t.add(type="custom-title", customTitle="drawing")
    t.add(type="assistant", message={"id": "m0", "role": "assistant", "content": [],
                                     "usage": {"input_tokens": 5, "cache_read_input_tokens": 100,
                                               "cache_creation_input_tokens": 20}})
    t.act()
    [line] = count(home, t, monkeypatch, capsys)
    assert {k: line[k] for k in ("name", "moment", "guide", "state", "shown", "needed", "would", "why", "helper", "prompt")} == {
        "name": "drawing", "moment": "chart", "guide": "charts", "state": "none", "shown": 0, "needed": 5,
        "would": "hold", "why": "missing", "helper": False, "prompt": 125}
    assert line["at"] and line["ms"] >= 0


def test_part_of_a_guide_would_hold(home, monkeypatch, capsys):
    t = Talk(home)
    t.read("c1", "m1", "# Charts")
    t.act()
    [line] = count(home, t, monkeypatch, capsys)
    assert (line["state"], line["would"], line["why"]) == ("part", "hold", "missing")


def test_a_whole_guide_would_run(home, monkeypatch, capsys):
    t = Talk(home)
    t.read("c1", "m1", numbered(GUIDE))
    t.act()
    [line] = count(home, t, monkeypatch, capsys)
    assert (line["state"], line["would"], line["why"]) == ("whole", "run", "whole")


@pytest.mark.parametrize("minutes, would, why", [(14, "run", "row"), (16, "hold", "missing")])
def test_an_act_soon_after_the_last_of_its_kind_would_run(home, monkeypatch, capsys, minutes, would, why):
    t = Talk(home)
    earlier(t, minutes * 60)
    t.act()
    [line] = count(home, t, monkeypatch, capsys)
    assert (line["would"], line["why"]) == (would, why)


def test_a_refused_act_does_not_begin_a_row(home, monkeypatch, capsys):
    t = Talk(home)
    earlier(t, 60, error=True, text="PreToolUse:Bash hook error: Blocked: not yet.")
    t.act()
    assert count(home, t, monkeypatch, capsys)[0]["would"] == "hold"


def test_what_cannot_be_seen_would_run(home, monkeypatch, capsys):
    sent = payload(home / "none.jsonl")
    run(home, sent, monkeypatch, capsys)
    [line] = lines(home)
    assert (line["state"], line["would"], line["why"]) == ("unknown", "run", "unknown")


def test_a_slow_look_is_written_down_as_slow(home, monkeypatch, capsys):
    monkeypatch.setattr(guide_shown, "LIMIT", 0.002)
    [line] = count(home, slow_talk(home), monkeypatch, capsys)
    assert (line["state"], line["reason"], line["would"], line["why"]) == ("unknown", "slow", "run", "unknown")


def test_unless_holds_so_nothing_is_counted(home, monkeypatch, capsys):
    t = Talk(home)
    t.act()
    assert count(home, t, monkeypatch, capsys, command="make chart --dry-run") == []


def test_the_helper_is_said(home, monkeypatch, capsys):
    helper = Talk(home / "s-1", "subagents/agent-a1.jsonl", sidechain=True)
    helper.act()
    helper.save()
    [line] = count(home, Talk(home), monkeypatch, capsys, agent_id="a1")
    assert line["helper"] is True


def test_no_text_of_the_call_or_the_conversation_is_kept(home, monkeypatch, capsys):
    t = Talk(home)
    t.add(type="user", message={"role": "user", "content": "quokka-in-talk"})
    t.act()
    count(home, t, monkeypatch, capsys, command="make chart quokka-in-call /path/to/quokka-path")
    assert "quokka" not in (home / "state" / "guide-count.jsonl").read_text()


def test_a_call_outside_every_moment_does_not_import_the_reader(home):
    code = ("import io, json, sys\n"
            "from claude_ops.hooks import guide_count\n"
            "sys.stdin = io.StringIO(json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'ls'}, 'cwd': '/'}))\n"
            f"rc = guide_count.main(['--config', {str(home / 'settings.json')!r}])\n"
            "print(rc, 'claude_ops.hooks.guide_shown' in sys.modules)\n")
    got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": SRC})
    assert got.stdout.strip() == "0 False", got.stderr
    assert lines(home) == []


def test_two_calls_at_the_same_time_each_write_one_whole_line(home):
    t = Talk(home)
    t.act()
    sent = json.dumps(payload(t.save()))
    procs = [subprocess.Popen([sys.executable, "-m", "claude_ops.hooks.guide_count", "--config",
                               str(home / "settings.json")], stdin=subprocess.PIPE,
                              env={**os.environ, "PYTHONPATH": SRC}) for _ in range(8)]
    for p in procs:
        p.stdin.write(sent.encode())
        p.stdin.close()
    assert [p.wait() for p in procs] == [0] * 8
    assert len(lines(home)) == 8


def test_try_prints_and_writes_nothing(home, capsys):
    t = Talk(home)
    t.act()
    sent = json.dumps(payload(t.save()))
    assert guide_count.main(["--config", str(home / "settings.json"), "--try", sent]) == 0
    assert json.loads(capsys.readouterr().out)["would"] == "hold"
    assert lines(home) == []


def test_check_names_what_is_wrong(home, capsys):
    assert guide_count.main(["--config", str(home / "settings.json"), "--check"]) == 0
    capsys.readouterr()
    (home / "charts.md").unlink()
    assert guide_count.main(["--config", str(home / "settings.json"), "--check"]) == 1
    assert "charts" in capsys.readouterr().out


def test_sum_counts_each_guide_and_each_session(home, capsys):
    (home / "state").mkdir()
    base = {"name": "drawing", "moment": "chart", "guide": "charts", "helper": False}
    rows = [base | {"at": "2020-01-01T00:00:00+00:00", "state": "none", "would": "hold", "why": "missing", "ms": 900},
            base | {"at": "2030-01-01T00:00:00+00:00", "state": "none", "would": "hold", "why": "missing", "ms": 7},
            base | {"at": "2030-01-01T00:00:01+00:00", "state": "whole", "would": "run", "why": "whole", "ms": 3},
            base | {"at": "2030-01-01T00:00:02+00:00", "state": "part", "would": "run", "why": "row", "ms": 4},
            base | {"at": "2030-01-01T00:00:03+00:00", "state": "unknown", "reason": "slow", "would": "run", "why": "unknown", "ms": 5},
            base | {"at": "2030-01-01T00:00:04+00:00", "state": "none", "reason": "slow", "would": "run", "why": "unknown", "ms": 6},
            base | {"at": "2030-01-01T00:00:00+00:00", "guide": "maps", "state": "none", "would": "hold", "why": "missing", "ms": 7}]
    (home / "state" / "guide-count.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "broken\n")
    assert guide_count.main(["--sum", "--since", "2029-01-01T00:00:00+00:00"]) == 0
    table = [line.split() for line in capsys.readouterr().out.splitlines() if line.strip()]
    head = next(line for line in table if line[0] == "guide")
    row = next(line for line in table if line[0] == "charts")
    assert dict(zip(head, row)) == {"guide": "charts", "acts": "5", "whole": "1", "part": "1", "none": "2",
                                    "unknown": "1", "slow": "1", "held": "1", "rows": "1", "unsure": "1", "slowest_ms": "7"}
    assert ["drawing", "1"] in table


def test_a_misspelled_option_never_refuses(home, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})))
    assert guide_count.main(["--confg", str(home / "settings.json")]) == 0


@pytest.mark.parametrize("text", ['{"rules": [],,}', '["rules"]', ""], ids=["a comma too many", "a list", "empty"])
def test_settings_that_cannot_be_read_are_said_and_refuse_nothing(home, monkeypatch, capsys, text):
    (home / "settings.json").write_text(text)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload(home / "t.jsonl"))))
    rc = guide_count.main(["--config", str(home / "settings.json")])
    assert isinstance(rc, ending.Unjudged) and "settings" in rc.why
    assert capsys.readouterr().out == ""


def test_a_misspelled_option_in_a_hook_prints_no_usage_text(home, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})))
    rc = guide_count.main(["--confg", str(home / "settings.json")])
    assert isinstance(rc, ending.Unjudged) and "options" in rc.why
    said = capsys.readouterr()
    assert (said.out, "usage:" in said.err) == ("", False)


def test_a_misspelled_option_by_hand_still_says_how_to_call_it(home, monkeypatch, capsys):
    typed = io.StringIO("{}")
    typed.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", typed)
    guide_count.main(["--chek"])
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("word", ["--sum", "--check", "--try"])
def test_a_script_that_asks_for_something_learns_which_option_was_wrong(home, monkeypatch, capsys, word):
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    guide_count.main([word, "--sinc", "x"])
    assert "--sinc" in capsys.readouterr().err
