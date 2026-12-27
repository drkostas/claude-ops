"""used_since: the folders a session's tool calls worked in since the last time it was asked."""
import json

import pytest

from claude_ops import worktree


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / "worktrees"


def call(tool, cwd="", **given):
    record = {"message": {"content": [{"type": "tool_use", "name": tool, "input": given}]}}
    return json.dumps({**record, "cwd": str(cwd)} if cwd else record) + "\n"


def names(answer):
    return [p.name for p in answer[0]]


def test_a_command_a_write_and_the_folder_of_the_call_each_count(root, tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(call("Bash", command=f"cd {root}/one && python3 - <<E\nopen('a','w')\nE")
                 + call("Bash", command="sed -i '' s/a/b/ ~/worktrees/two/src/a.py; W=$HOME/worktrees/three")
                 + call("Edit", file_path=f"{root}/four/src/deep/a.py")
                 + call("Bash", cwd=root / "five" / "src", command="make")
                 + call("Write", file_path=str(tmp_path / "project" / "docs" / "n.md")))
    got, at = worktree.used_since(t, worktrees=root)
    assert got == sorted([*(root / n for n in ("one", "two", "three", "four", "five")), tmp_path / "project" / "docs"])
    assert at == t.stat().st_size


def test_a_folder_only_spoken_of_or_beside_the_worktrees_does_not_count(root, tmp_path):
    t = tmp_path / "t.jsonl"
    result = {"type": "tool_result", "tool_use_id": "x", "content": f'"tool_use" cd {root}/output'}
    t.write_text(json.dumps({"cwd": str(root / "idle"), "message": {"content": f'"tool_use" in {root}/words'}}) + "\n"
                 + json.dumps({"cwd": str(root / "idle"), "message": {"content": [result]}}) + "\n"
                 + call("Read", file_path=f"{root}/read/a.py")
                 + call("Bash", command=f"ls {root}-old/near {root}/.. {root}"))
    assert names(worktree.used_since(t, worktrees=root)) == []


def test_only_what_was_added_since_is_answered_and_a_half_line_waits(root, tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(call("Bash", command=f"cd {root}/one"))
    _, at = worktree.used_since(t, worktrees=root)
    assert worktree.used_since(t, at, worktrees=root) == ([], at)
    line = call("Bash", command=f"cd {root}/two")
    with t.open("a") as f:
        f.write(line[:20])
    assert worktree.used_since(t, at, worktrees=root) == ([], at)
    with t.open("a") as f:
        f.write(line[20:])
    assert names(worktree.used_since(t, at, worktrees=root)) == ["two"]
    assert names(worktree.used_since(t, at, worktrees=root)) == ["two"], "a caller that kept no new place is answered again"


def test_a_first_look_reads_the_end_and_a_new_transcript_is_read_anew(root, tmp_path, monkeypatch):
    t = tmp_path / "t.jsonl"
    last = call("Bash", command=f"cd {root}/last")
    t.write_text(call("Bash", command=f"cd {root}/old") + last)
    monkeypatch.setattr(worktree, "FIRST_READ", len(last) + 5)
    assert names(worktree.used_since(t, worktrees=root)) == ["last"]
    monkeypatch.setattr(worktree, "FIRST_READ", len(last))
    assert names(worktree.used_since(t, worktrees=root)) == ["last"], "a read that begins at a line keeps that line"
    assert names(worktree.used_since(t, 10 ** 9, worktrees=root)) == ["last"]


def test_a_transcript_that_cannot_be_read_answers_nothing(root, tmp_path):
    assert worktree.used_since(tmp_path / "missing.jsonl", 5, worktrees=root) == ([], 0)
