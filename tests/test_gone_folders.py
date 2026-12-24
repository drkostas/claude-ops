"""The gone-folders hook: a call that names a folder a program removed is told so before it runs, and nothing else is."""
import io
import json
import os

import pytest

from claude_ops.hooks import chain, gone_folders as gf


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A work folder with one folder in it, and a list that names it and one that was removed."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_OPS_GONE_FOLDERS", raising=False)
    (tmp_path / "work" / "here").mkdir(parents=True)
    rows = [("work/gone", "older words"), ("work/here", "it came back"), ("work/gone", "gone is away, bring it back")]
    (tmp_path / "list.jsonl").write_text("".join(json.dumps({"path": str(tmp_path / p), "words": w}) + "\n" for p, w in rows)
                                         + '{"path": "/cut off\n')
    return tmp_path


def said(place, tool="Bash", cwd=None, **tool_input):
    return gf.check({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or place)}, ["--list", str(place / "list.jsonl")])


@pytest.mark.parametrize("command", [
    "cd {t}/work/gone && git log -1", "git -C {t}/work/gone status", 'cat "{t}/work/gone/notes.md"', "ls ~/work/gone/",
    "ls $HOME/work/gone", "ls ${{HOME}}/work/gone", "cat work/gone/a.py", "cd work/here/../gone", "tool --folder={t}/work/gone",
    "(cd {t}/work/gone; ls)", "ls {t}/work/gone/*.py", "cat {t}/work/gone/$name/a.py"])
def test_a_command_that_names_the_folder_is_told_the_newest_words(place, command):
    assert said(place, command=command.format(t=place)) == "gone is away, bring it back"


@pytest.mark.parametrize("command", [
    "ls {t}/work/gone-2", "ls {t}/work/gone*", "ls {t}/work/gone$n", "ls {t}/work/here", "ls {t}/work", "echo gone", "ls {t}/work/here/new.py",
    "git -C {t}/repo worktree add {t}/work/gone fix/a"])
def test_a_neighbour_a_folder_that_is_there_and_the_way_back_are_left_alone(place, command):
    assert said(place, command=command.format(t=place)) == ""


def test_a_file_tool_and_a_session_whose_own_folder_is_gone_are_told_too(place):
    assert said(place, "Read", file_path=str(place / "work/gone/a.py")) == "gone is away, bring it back"
    assert said(place, "Read", file_path=str(place / "work/here/a.py")) == ""
    assert said(place, cwd=place / "work/gone/src", command="git status") == "gone is away, bring it back"


def test_a_folder_that_came_back_is_not_mentioned(place):
    (place / "work" / "gone").mkdir()
    assert said(place, command=f"ls {place}/work/gone/a.py") == ""


def test_no_list_and_a_list_nobody_wrote_yet_say_nothing(place, monkeypatch):
    call = {"tool_name": "Bash", "tool_input": {"command": f"ls {place}/work/gone"}, "cwd": str(place)}
    assert gf.check(call, []) == "" and gf.check(call, ["--list=" + str(place / "none.jsonl")]) == ""
    monkeypatch.setenv("CLAUDE_OPS_GONE_FOLDERS", f"{place / 'none.jsonl'}:{place / 'list.jsonl'}")
    assert gf.check(call, []) == "gone is away, bring it back"


@pytest.mark.parametrize("more, found", [(0, ["b"]), (1, ["b"]), (-1, []), (10_000, ["a", "b"])])
def test_only_the_newest_part_of_a_long_list_is_read(tmp_path, monkeypatch, more, found):
    """A part that starts exactly at a line holds it, one that starts a byte later does not, and neither trips on the half line."""
    rows = [json.dumps({"path": f"/w/{n}", "words": n}) + "\n" for n in "ab"]
    (tmp_path / "long.jsonl").write_text("".join(rows))
    monkeypatch.setattr(gf, "NEWEST", len(rows[1]) + more)
    assert sorted(gf.told(["/w/a", "/w/b"], [str(tmp_path / "long.jsonl")])) == found


def test_the_list_is_opened_only_when_a_path_is_missing(place, monkeypatch):
    opened = []
    real = open
    monkeypatch.setattr("builtins.open", lambda name, *a, **k: opened.append(str(name)) or real(name, *a, **k))
    said(place, command=f"ls {place}/work/here")
    said(place, command=f"ls {place}/work/here/*.py {place}/work/$name/a.py $name/a.py https://example.org/a/b")
    assert opened == []
    said(place, command=f"ls {place}/work/gone")
    assert opened == [str(place / "list.jsonl")]


def test_only_a_folder_the_call_names_is_looked_for_on_the_disk(place, monkeypatch):
    looked = []
    real = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: looked.append(str(p)) or real(p))
    said(place, command=f"ls {place}/work/gone")
    assert looked == [str(place / "work/gone")]


def test_at_most_three_folders_are_named(place):
    (place / "list.jsonl").write_text("".join(json.dumps({"path": f"{place}/work/g{i}", "words": f"g{i}"}) + "\n" for i in range(5)))
    assert len(said(place, command="ls " + " ".join(f"work/g{i}" for i in range(5))).splitlines()) == gf.MOST


def test_through_the_chain_the_words_reach_the_session_and_the_call_goes_on(place, capsys, monkeypatch):
    (place / "chain.json").write_text(json.dumps({"steps": [
        {"module": "claude_ops.hooks.gone_folders", "args": ["--list", str(place / "list.jsonl")], "tools": "Bash|Edit"}]}))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(place),
                                                             "tool_input": {"command": "cd work/gone"}})))
    assert chain.main(["--config", str(place / "chain.json"), "--state", str(place / "state")]) == 0
    answer = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert answer == {"hookEventName": "PreToolUse", "additionalContext": "gone is away, bring it back"}
    assert not os.path.exists(place / "state" / "gone_folders.log")
