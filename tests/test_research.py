"""A research kept as a tree: the session's own words in one file, everything else from the helpers' transcripts."""
import json

import pytest

from claude_ops import cli, research
from claude_ops.research import Refused, read, say

T0 = 1_800_000_000.0


def stamp(s):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(T0 + s, timezone.utc).isoformat().replace("+00:00", "Z")


def said(s, id, text=None, tool=None, stop=None, new=10, cached=100, **more):
    content = ([{"type": "text", "text": text}] if text else []) + ([{"type": "tool_use", "id": tool, "name": "Read"}] if tool else [])
    return {"type": "assistant", "timestamp": stamp(s), "message": {
        "id": id, "model": "small-1", "stop_reason": stop, "content": content,
        "usage": {"input_tokens": 1, "cache_creation_input_tokens": new, "cache_read_input_tokens": cached, "output_tokens": 5}}} | more


def asked(s, text="go"):
    return {"type": "user", "timestamp": stamp(s), "message": {"content": text}}


@pytest.fixture
def root(tmp_path):
    return tmp_path / "projects"


def helper(root, agent, *lines, deep="", tail=""):
    d = root / "-path-to" / "chat" / "subagents" / deep
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"agent-{agent}.jsonl"
    f.write_text("".join(json.dumps(x) + "\n" for x in lines) + tail)
    return f


def done(root, agent, answer="The answer.\nWith two lines."):
    return helper(root, agent, asked(0), said(60, "m1", tool="t1"), said(60, "m1", tool="t2"), asked(90), said(120, "m2", answer, stop="end_turn"))


@pytest.fixture
def tree(tmp_path):
    folder = tmp_path / "tree"
    say(folder, "new", question="Which | way?", decides="what we build", layers=2)
    say(folder, "path", id="1", question="What is measured?", view="Scientist")
    return folder


def test_a_message_written_as_two_lines_counts_once(root):
    got = research.measure(done(root, "aaaaaa1"), now=T0 + 130)
    assert (got["state"], got["steps"], got["new_tokens"], got["cached_tokens"]) == ("finished", 2, 32, 200)
    assert got["minutes"] == 2.0 and got["model"] == "small-1" and got["answer"].startswith("The answer.")


@pytest.mark.parametrize("lines, tail, after, state", [
    ([asked(0), said(5, "m1", tool="t")], "", 60, "running"),
    ([asked(0), said(5, "m1", tool="t")], '{"type": "assis', 60, "running"),
    ([asked(0), said(5, "m1", tool="t")], "", 1806, "silent"),
    ([asked(0), said(5, "m1", "x", isApiErrorMessage=True)], "", 9999, "failed"),
    ([asked(0), said(5, "m1", tool="t"), asked(6, "[Request interrupted by user]")], "", 9, "stopped"),
    ([asked(0), said(5, "m1", "half", stop="end_turn"), asked(9, "go on")], "", 20, "running"),
])
def test_how_a_helper_stands(root, lines, tail, after, state):
    got = research.measure(helper(root, "aaaaaa1", *lines, tail=tail), now=T0 + after)
    assert got["state"] == state and got["answer"] == ""


def test_an_answer_in_a_fixed_form_ends_the_helper_once_it_is_taken(root):
    call = said(5, "m1")
    call["message"]["content"] = [{"type": "tool_use", "id": "t1", "name": "StructuredOutput", "input": {"found": 3}}]

    def result(error):
        return {"type": "user", "timestamp": stamp(6), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": error, "content": "x"}]}}

    got = research.measure(helper(root, "aaaaaa1", asked(0), call, result(False)), now=T0 + 9999)
    assert got["state"] == "finished" and '"found": 3' in got["answer"]
    refused = research.measure(helper(root, "bbbbbb2", asked(0), call, result(True)), now=T0 + 60)
    assert (refused["state"], refused["answer"]) == ("running", "")


def test_a_long_pause_is_no_work(root):
    f = helper(root, "aaaaaa1", asked(0), said(600, "m1", tool="t"), asked(1201), said(1261, "m2", "x", stop="end_turn"))
    assert research.measure(f)["minutes"] == 11.0


def test_a_path_from_its_start_to_its_note(tree, root):
    assert read(tree, root)["paths"]["1"]["did"] == {"state": "waiting"}
    done(root, "aaaaaa1", "Forty per cent.")
    say(tree, "helper", root, id="1", agent="aaaaaa1")
    assert "finished, its note is not saved yet" in (tree / "tree.md").read_text()
    say(tree, "end", root, id="1", said="It is forty per cent.")
    assert (tree / "notes/1.md").read_text() == "# What is measured?\n\nForty per cent.\n"
    for f in root.rglob("*.jsonl"):
        f.unlink()                       # Claude Code deletes old transcripts, and the figures stay
    p = read(tree, root)["paths"]["1"]
    assert p["did"]["new_tokens"] == 32 and research.state_words(p) == "done" and "answer" not in p["did"]


def test_a_workflows_helper_is_found_one_folder_deeper(tree, root):
    helper(root, "aaaaaa1", asked(0), said(5, "m1", "x", stop="end_turn"), deep="workflows/run")
    say(tree, "helper", root, id="1", agent="aaaaaa1")
    assert read(tree, root)["paths"]["1"]["did"]["state"] == "finished"


def test_a_transcript_that_is_gone_is_unknown_and_never_finished(tree, root):
    say(tree, "helper", root, id="1", agent="aaaaaa1")
    assert read(tree, root)["paths"]["1"]["did"] == {"state": "unknown"}
    with pytest.raises(Refused, match="unknown"):
        say(tree, "end", root, id="1", said="x")


def test_a_second_helper_adds_its_cost_and_gives_the_state(tree, root):
    done(root, "aaaaaa1")
    helper(root, "bbbbbb2", asked(200), said(210, "m1", tool="t"))
    say(tree, "helper", root, id="1", agent="aaaaaa1")
    say(tree, "end", root, id="1", said="first try")
    say(tree, "helper", root, id="1", agent="bbbbbb2")
    did = read(tree, root, now=T0 + 220)["paths"]["1"]["did"]
    assert (did["state"], did["new_tokens"], did["steps"]) == ("running", 48, 3)


def test_a_path_can_be_ended_again_with_better_words(tree, root):
    done(root, "aaaaaa1")
    say(tree, "helper", root, id="1", agent="aaaaaa1")
    for said_ in ("first words", "better words"):
        say(tree, "end", root, id="1", said=said_)
    assert read(tree, root)["paths"]["1"]["said"] == "better words"


def test_one_command_walks_the_disk_once_at_most(tree, root, monkeypatch):
    walks, reads = [], []
    find, measure = research.find, research.measure
    monkeypatch.setattr(research, "find", lambda agents, r: walks.append(sorted(agents)) or find(agents, r))
    monkeypatch.setattr(research, "measure", lambda f, now=None: reads.append(f.name) or measure(f, now))
    for i in "234":
        say(tree, "path", root, id=i, question="x")
        say(tree, "helper", root, id=i, agent=f"aaaaaa{i}")          # its transcript is not written yet
    for i in "234":
        done(root, f"aaaaaa{i}")
    walks.clear(), reads.clear()
    say(tree, "lead", root, id="1", question="x")
    assert walks == [["aaaaaa2", "aaaaaa3", "aaaaaa4"]] and len(reads) == 3
    walks.clear(), reads.clear()
    say(tree, "end", root, id="2", said="x")
    assert len([w for w in walks if w]) == 1 and len(reads) == 3


def test_a_transcript_whose_place_is_written_down_needs_no_walk(tree, root, monkeypatch):
    done(root, "aaaaaa1")
    say(tree, "helper", root, id="1", agent="aaaaaa1")
    find = research.find
    monkeypatch.setattr(research, "find", lambda agents, r: pytest.fail(f"walked for {agents}") if agents else {})
    assert read(tree, root)["paths"]["1"]["did"]["state"] == "finished"
    monkeypatch.setattr(research, "find", find)
    (root / "-path-to").rename(root / "-path-moved")                  # the session went to another folder
    assert read(tree, root)["paths"]["1"]["did"]["state"] == "finished"


def test_leads_become_paths_with_all_their_parents(tree, root):
    say(tree, "path", id="2", question="Who built it?")
    assert [say(tree, "lead", id=i, question=q)["lead"] for i, q in (("1", "a"), ("2", "b"), ("2", "c"), ("2", "d"))] == ["L1", "L2", "L3", "L4"]
    say(tree, "path", id="3", question="Both", parents=["1"], leads=["L1", "L2"])
    say(tree, "drop", lead="L3", why="changes nothing")
    got = read(tree, root)
    assert got["paths"]["3"]["parents"] == ["1", "2"] and got["paths"]["3"]["layer"] == 2
    assert got["open_leads"] == ["L4"] and got["leads"]["L1"]["path"] == "3"
    say(tree, "join", lead="L4", id="1", why="the same question")
    assert read(tree, root)["open_leads"] == []
    with pytest.raises(Refused, match="decided already"):
        say(tree, "drop", lead="L1", why="x")


def test_a_cut_path_says_that_its_helper_still_runs(tree, root):
    helper(root, "aaaaaa1", asked(0), said(5, "m1", tool="t"))
    say(tree, "helper", root, now=T0 + 10, id="1", agent="aaaaaa1")
    say(tree, "cut", root, now=T0 + 10, id="1", why="leads nowhere")
    assert "cut, and its helper still runs (leads nowhere)" in (tree / "tree.md").read_text()
    say(tree, "back", root, now=T0 + 10, id="1", why="a new source")
    assert read(tree, root, now=T0 + 10)["paths"]["1"]["cut"] is None


@pytest.mark.parametrize("do, x, why", [
    ("path", {"id": "1", "question": "again"}, "there already"),
    ("path", {"id": "../up", "question": "x"}, "no name"),
    ("path", {"id": "2", "question": " "}, "the question"),
    ("path", {"id": "2", "question": "x", "parents": ["9"]}, "no path 9"),
    ("path", {"id": "2", "question": "x", "leads": ["L9"]}, "no lead L9"),
    ("helper", {"id": "1", "agent": "*"}, "not the id"),
    ("end", {"id": "1", "said": "x"}, "waiting"),
    ("drop", {"lead": "L1", "why": "x"}, "no lead"),
    ("back", {"id": "1", "why": "x"}, "not cut"),
    ("new", {"question": "x", "decides": "y"}, "already"),
])
def test_a_refusal_writes_nothing(tree, do, x, why):
    before = (tree / "research.jsonl").read_bytes()
    with pytest.raises(Refused, match=why):
        say(tree, do, **x)
    assert (tree / "research.jsonl").read_bytes() == before


def test_a_tree_somebody_wrote_by_hand_is_left_alone(tmp_path):
    (tmp_path / "tree.md").write_text("# mine\n")
    with pytest.raises(Refused, match="somebody else"):
        say(tmp_path, "new", question="x", decides="y")
    assert (tmp_path / "tree.md").read_text() == "# mine\n" and not (tmp_path / "research.jsonl").exists()


def test_a_bar_in_a_question_does_not_break_the_table(tree):
    say(tree, "path", id="2", question="a | b\nc")
    row = next(r for r in (tree / "tree.md").read_text().splitlines() if r.startswith("| 2 "))
    assert "a \\| b c" in row and row.replace("\\|", "").count("|") == 11


def test_the_command(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(research.paths, "PROJECTS", tmp_path / "none")
    f = str(tmp_path / "t")
    assert cli.main(["research", "new", f, "Which way?", "--decides", "the plan"]) in (0, None)
    assert research.main(["path", f, "1", "What?", "--view", "Doubter"]) == 0
    assert research.main(["lead", f, "1", "And then?"]) == 0
    assert "lead L1" in capsys.readouterr().out
    assert research.main(["show", f, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["open_leads"] == ["L1"]
    assert research.main(["show", str(tmp_path / "no")]) == 2
    assert not (tmp_path / "no").exists()
