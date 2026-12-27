import json

from claude_ops import worktree


def wrote(path):
    call = {"type": "tool_use", "name": "Write", "input": {"file_path": str(path)}}
    return json.dumps({"message": {"content": [call]}}) + "\n"


def test_a_cache_reads_only_what_was_added(tmp_path, monkeypatch):
    root, cache, transcript = tmp_path / "wt", tmp_path / "cache", tmp_path / "t.jsonl"
    transcript.write_text(wrote(root / "one" / "a"))
    ask = lambda: [p.name for p in worktree.made_by(transcript, worktrees=root, cache=cache)]
    assert ask() == ["one"]
    parsed = []
    real = worktree._made_in
    monkeypatch.setattr(worktree, "_made_in", lambda line, s: parsed.append(line) or real(line, s))
    assert ask() == ["one"] and parsed == []
    later = wrote(root / "two" / "b")
    with transcript.open("a") as f:
        f.write(later[:30])
    assert ask() == ["one"]
    with transcript.open("a") as f:
        f.write(later[30:])
    assert ask() == ["one", "two"] and len(parsed) == 1
    transcript.write_text(wrote(root / "three" / "c")[:-1] + "\n")
    assert ask() == ["three"]
