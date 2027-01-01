"""The two checks at a first edit: the history of the lines, and the claim of the file."""
import io
import json
import os
import subprocess

import pytest

from claude_ops.hooks import first_edit_flows, flows

REPO = "example-org/service"
CLAIM = "mcp__tracker__claim"


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=folder, check=True,
                   capture_output=True)


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A checkout where old.py was changed twice and then renamed to new.py, with one file git does not track."""
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(tmp_path / "notes"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    (repo / "old.py").write_text("".join(f"line_{n} = {n}\n" for n in range(30)))
    (repo / "other.py").write_text("a = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first version")
    (repo / "old.py").write_text((repo / "old.py").read_text().replace("line_3 = 3", "line_3 = 33"))
    git(repo, "commit", "-qam", "raise the third limit")
    (repo / "old.py").write_text((repo / "old.py").read_text().replace("line_20 = 20", "line_20 = 200"))
    git(repo, "commit", "-qam", "raise the twentieth limit")
    git(repo, "mv", "old.py", "new.py")
    git(repo, "commit", "-qm", "rename")
    (repo / "loose.py").write_text("x = 1\n")
    (tmp_path / "talk.jsonl").write_text("")
    return tmp_path


def edit(old="line_3 = 33", file="new.py"):
    return "Edit", {"file_path": "{repo}/" + file, "old_string": old, "new_string": "z"}


def said(name, text):
    block = {"type": "tool_use", "name": name, "input": {"uri": text}}
    return json.dumps({"type": "assistant", "message": {"content": [block]}}) + "\n"


def run(place, call, monkeypatch, capsys, history="holds", claim="holds", session="s1", agent=None, repos=(REPO,),
        **more):
    """The edit as the frame sees it: before it runs, and after it when it was not refused."""
    tool, given = call
    given = {k: v.replace("{repo}", str(place / "repo")) if isinstance(v, str) else v for k, v in given.items()}
    module = "claude_ops.hooks.first_edit_flows"
    config = {"log": str(place / "log.jsonl"), "flows": {
        "claim": {"function": f"{module}:claim", "mode": claim, "seconds": 10,
                  "settings": {"claim_tool": CLAIM, "repositories": list(repos)}},
        "history": {"function": f"{module}:history", "mode": history, "events": ["PostToolUse"], "seconds": 10}}}
    for spec in config["flows"].values():
        spec.update(more)
    payload = {"tool_name": tool, "tool_input": given, "cwd": str(place), "session_id": session,
               "transcript_path": str(place / "talk.jsonl"), **({"agent_id": agent} if agent else {})}
    refusals, _, _ = flows.judge(config, {**payload, "hook_event_name": "PreToolUse"})
    if refusals:
        return 2, "", "\n".join(refusals)
    added, _, _ = flows.judge(config, {**payload, "hook_event_name": "PostToolUse"})
    return 0, "\n".join(added), ""


def log(place):
    # the frame writes one file for each day
    return [(r["flow"], r["result"]) for p in sorted(place.glob("log-????-??-??.jsonl"))
            for r in map(json.loads, p.read_text().splitlines())]


#: calls whose first edit the history check answers: (the call, what is shown, what is not)
SHOWN = {
    "the lines of an edit, over a rename": (edit(), ["raise the third limit", "first version"], ["twentieth"]),
    "several edits": (("MultiEdit", {"file_path": "{repo}/new.py", "edits": [
        {"old_string": "line_3 = 33", "new_string": "a"}, {"old_string": "line_20 = 200", "new_string": "b"}]}),
        ["third limit", "twentieth limit"], []),
    "a whole file written again": (("Write", {"file_path": "{repo}/new.py", "content": "x"}),
                                   ["rename", "third limit"], []),
}
#: near misses that show nothing
NOT_SHOWN = {
    "a file git does not track": edit("x = 1", "loose.py"),
    "a new file": ("Write", {"file_path": "{repo}/fresh.py", "content": "x"}),
    "a file outside any checkout": ("Write", {"file_path": "{repo}/../talk.jsonl", "content": "x"}),
    "a read": ("Read", {"file_path": "{repo}/new.py"}),
}


@pytest.mark.parametrize("case", SHOWN)
def test_the_history_is_added_and_nothing_is_refused(case, place, monkeypatch, capsys):
    call, there, absent = SHOWN[case]
    rc, context, err = run(place, call, monkeypatch, capsys, claim="off")
    assert (rc, err) == (0, "")
    assert all(t in context for t in there) and not any(t in context for t in absent)
    assert log(place) == [("history", "held")]


@pytest.mark.parametrize("case", NOT_SHOWN)
def test_no_history_for_a_near_miss(case, place, monkeypatch, capsys):
    assert run(place, NOT_SHOWN[case], monkeypatch, capsys, claim="off") == (0, "", "")
    assert log(place) == []


def test_lines_that_are_not_committed_yet_give_the_history_of_the_file(place, monkeypatch, capsys):
    (place / "repo" / "new.py").write_text("brand = 'new'\n")
    rc, context, _ = run(place, edit("brand = 'new'"), monkeypatch, capsys, claim="off")
    assert rc == 0 and "this file" in context and "rename" in context


def test_once_for_a_file_and_a_conversation(place, monkeypatch, capsys):
    assert run(place, edit(), monkeypatch, capsys, claim="off")[1]
    assert not run(place, edit("line_20 = 200"), monkeypatch, capsys, claim="off")[1]
    assert run(place, edit(), monkeypatch, capsys, claim="off", session="s2")[1]
    assert run(place, edit(), monkeypatch, capsys, claim="off", agent="a1")[1]


HELD = {"an edit": edit(), "several edits": SHOWN["several edits"][0],
        "a whole file": SHOWN["a whole file written again"][0]}


@pytest.mark.parametrize("case", HELD)
def test_an_unclaimed_file_is_refused_once(case, place, monkeypatch, capsys):
    rc, context, err = run(place, HELD[case], monkeypatch, capsys)
    assert (rc, context) == (2, "")
    assert CLAIM in err and f"file://{REPO}/new.py" in err
    rc, context, err = run(place, HELD[case], monkeypatch, capsys)
    assert (rc, err) == (0, "") and context
    assert log(place) == [("claim", "held"), ("history", "held")]


#: conversations in which new.py counts as claimed, and near misses in which it does not
CLAIMED = {"by its file": said(CLAIM, f"file://{REPO}/new.py"),
           "by a function of it": said(CLAIM, f"function://{REPO}/new.py#load"),
           "in a sentence": said(CLAIM, f"I change {REPO}/new.py.")}
NOT_CLAIMED = {"another file": said(CLAIM, f"file://{REPO}/other.py"),
               "a longer name": said(CLAIM, f"file://{REPO}/new.pyi"),
               "another repository": said(CLAIM, "file://example-org/website/new.py"),
               "another tool": said("mcp__tracker__note", f"file://{REPO}/new.py"),
               "words only": json.dumps({"message": {"content": f"{CLAIM} {REPO}/new.py"}}) + "\n"}


@pytest.mark.parametrize("case", CLAIMED)
def test_a_claimed_file_passes(case, place, monkeypatch, capsys):
    (place / "talk.jsonl").write_text(CLAIMED[case])
    assert run(place, edit(), monkeypatch, capsys, history="off") == (0, "", "")
    assert log(place) == [("claim", "passed")]


@pytest.mark.parametrize("case", NOT_CLAIMED)
def test_a_near_claim_does_not_pass(case, place, monkeypatch, capsys):
    (place / "talk.jsonl").write_text(NOT_CLAIMED[case])
    assert run(place, edit(), monkeypatch, capsys, history="off")[0] == 2


def test_a_helper_has_its_own_claim_and_its_starters(place, monkeypatch, capsys):
    folder = place / "talk" / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-a1.jsonl").write_text(said(CLAIM, f"file://{REPO}/new.py"))
    assert run(place, edit(), monkeypatch, capsys, history="off", agent="a1")[0] == 0
    (place / "talk.jsonl").write_text(said(CLAIM, f"file://{REPO}/new.py"))
    assert run(place, edit(), monkeypatch, capsys, history="off", agent="a2")[0] == 0


def test_a_repository_that_is_not_named_is_left_alone(place, monkeypatch, capsys):
    assert run(place, edit(), monkeypatch, capsys, history="off", repos=["example-org/website"]) == (0, "", "")
    assert log(place) == []


def test_counting_changes_nothing_and_logs_no_text(place, monkeypatch, capsys):
    assert run(place, edit(), monkeypatch, capsys, history="counts", claim="counts") == (0, "", "")
    assert log(place) == [("claim", "would_hold"), ("history", "would_hold")]
    assert "new.py" not in "".join(p.read_text() for p in place.glob("log-*.jsonl"))


BROKEN = {"no time left": {"seconds": 0.000001}, "no conversation file": {}}


@pytest.mark.parametrize("case", BROKEN)
def test_a_broken_flow_lets_the_edit_go_on(case, place, monkeypatch, capsys):
    os.remove(place / "talk.jsonl")
    assert run(place, edit(), monkeypatch, capsys, history="off", **BROKEN[case])[0] == 0
    assert log(place) == [("claim", "broken")]


def test_a_text_that_stands_twice_gives_the_history_of_the_file(place, monkeypatch, capsys):
    new = place / "repo" / "new.py"
    new.write_text(new.read_text() + "line_3 = 33\n")
    git(place / "repo", "commit", "-qam", "say the third limit twice")
    _, context, _ = run(place, edit(), monkeypatch, capsys, claim="off")
    assert "this file" in context and "rename" in context
    tool, given = edit()
    _, context, _ = run(place, (tool, {**given, "replace_all": True}), monkeypatch, capsys, claim="off", session="s2")
    assert "the lines this edit changed" in context


def test_a_workflow_helper_has_its_own_claim(place, monkeypatch, capsys):
    folder = place / "talk" / "subagents" / "workflows" / "run-1"
    folder.mkdir(parents=True)
    (folder / "agent-a1.jsonl").write_text(said(CLAIM, f"file://{REPO}/new.py"))
    assert run(place, edit(), monkeypatch, capsys, history="off", agent="a1")[0] == 0
    assert log(place) == [("claim", "passed")]


def test_a_history_git_did_not_give_is_asked_for_twice(place, monkeypatch, capsys):
    real, asked = first_edit_flows._git, []

    def slow(folder, *args):
        asked.append(args)
        raise flows.Slow

    monkeypatch.setattr(first_edit_flows, "_git", slow)
    for _ in range(3):
        run(place, edit(), monkeypatch, capsys, claim="off")
    assert len(asked) == 2
    monkeypatch.setattr(first_edit_flows, "_git", real)
    assert run(place, edit(), monkeypatch, capsys, claim="off", session="s2")[1]
    monkeypatch.setattr(first_edit_flows, "_git", slow)
    run(place, edit(), monkeypatch, capsys, claim="off", session="s3")
    monkeypatch.setattr(first_edit_flows, "_git", real)
    assert run(place, edit(), monkeypatch, capsys, claim="off", session="s3")[1]
