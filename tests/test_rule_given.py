import json
import os
import subprocess
import sys

import pytest

from claude_ops.hooks import rule_given


@pytest.fixture(autouse=True)
def guide(tmp_path, monkeypatch):
    folder = tmp_path / "guide"
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(folder))
    return folder


def payload(session="s-1", **extra):
    return {"session_id": session, **extra}


def logged(guide):
    found = []
    for p in guide.rglob("*"):
        if p.is_file():
            found += [json.loads(line) for line in p.read_text().splitlines() if '"at"' in line]
    return found


def test_a_rule_is_given_once():
    n = rule_given.note(payload())
    first = rule_given.take(n, ["r1"], lambda i: "be brief", 2000)
    assert (first.part, first.of) == (1, 1)
    assert first.slices[0].text == "be brief"
    assert rule_given.take(n, ["r1"], lambda i: "be brief", 2000) is None


def test_another_session_gets_the_rule_too():
    n1 = rule_given.note(payload("s-1"))
    rule_given.take(n1, ["r1"], lambda i: "be brief", 2000)
    n2 = rule_given.note(payload("s-2"))
    assert rule_given.take(n2, ["r1"], lambda i: "be brief", 2000) is not None


def test_a_helper_has_its_own_file():
    s = rule_given.note(payload())
    a1 = rule_given.note(payload(agent_id="a1"))
    a2 = rule_given.note(payload(agent_id="a2"))
    assert len({s, a1, a2}) == 3
    rule_given.take(s, ["r1"], lambda i: "be brief", 2000)
    assert rule_given.take(a1, ["r1"], lambda i: "be brief", 2000) is not None
    assert rule_given.take(a2, ["r1"], lambda i: "be brief", 2000) is not None


@pytest.mark.parametrize("session", ["../x", "a/b"])
def test_an_odd_session_id_gives_no_note(session):
    assert rule_given.note(payload(session)) is None


def test_an_odd_agent_id_gives_no_note():
    assert rule_given.note(payload("s-1", agent_id="../x")) is None


def test_forget_makes_the_rule_due_again():
    n = rule_given.note(payload())
    rule_given.take(n, ["r1"], lambda i: "be brief", 2000)
    assert rule_given.due(n, ["r1"], lambda i: "be brief") == []
    rule_given.forget(n)
    assert rule_given.due(n, ["r1"], lambda i: "be brief") == ["r1"]
    assert n.is_file() and n.read_text() == ""


def test_a_long_text_comes_in_three_parts():
    n = rule_given.note(payload())
    text = "".join(str(i) for i in range(20000))[:70000]
    assert len(text) == 70000
    got = []
    for want in (1, 2, 3):
        d = rule_given.take(n, ["long"], lambda i: text, 30000)
        assert (d.part, d.of) == (want, 3)
        got += d.slices
    assert "".join(s.text for s in got) == text
    assert got[0].start == 0
    for prev, s in zip(got, got[1:]):
        assert s.start == prev.start + len(prev.text)
    assert all(s.size == 70000 for s in got)
    assert all(len(s.text) <= 29000 for s in got)
    assert all(text[s.start:s.start + len(s.text)] == s.text for s in got)
    assert rule_given.take(n, ["long"], lambda i: text, 30000) is None


@pytest.mark.parametrize("kind", ["short", "empty", "as_long_as_first"])
def test_a_changed_text_is_given_whole_after_the_parts(kind):
    n = rule_given.note(payload())
    first = rule_given.take(n, ["long"], lambda i: "x" * 70000, 30000)
    if kind == "short":
        new = "short"
    elif kind == "empty":
        new = ""
    else:
        new = "y" * len(first.slices[0].text)
    d = rule_given.take(n, [], lambda i: new, 30000)
    assert len(d.slices) == 1
    assert d.slices[0].start == 0
    assert d.slices[0].text == new
    assert rule_given.due(n, ["long"], lambda i: new) == []
    assert rule_given.take(n, [], lambda i: new, 30000) is None


def test_rules_that_fit_in_a_part_arrive_whole_and_once():
    n = rule_given.note(payload())
    texts = {"a": "a" * 20000, "b": "b" * 20000}
    da = rule_given.take(n, ["a", "b"], texts.__getitem__, 30000)
    assert (da.part, da.of) == (1, 2)
    assert [s.start for s in da.slices] == [0]
    assert da.slices[0].text == texts["a"]
    db = rule_given.take(n, [], texts.__getitem__, 30000)
    assert (db.part, db.of) == (2, 2)
    assert [s.start for s in db.slices] == [0]
    assert db.slices[0].text == texts["b"]
    assert rule_given.take(n, [], texts.__getitem__, 30000) is None
    assert rule_given.due(n, ["a", "b"], texts.__getitem__) == []


@pytest.mark.parametrize("ids", [[], ["other"]])
def test_what_is_owed_comes_with_the_next_take(ids):
    n = rule_given.note(payload())
    text = "x" * 70000
    texts = lambda i: text if i == "long" else "short"
    first = rule_given.take(n, ["long"], texts, 30000)
    assert first.of == 3
    nxt = rule_given.take(n, ids, texts, 30000)
    assert nxt.part == 2
    assert nxt.slices[0].id == "long"
    assert nxt.slices[0].start != 0


def test_take_without_ids_and_due_create_no_file():
    n = rule_given.note(payload())
    assert rule_given.take(n, [], lambda i: "", 2000) is None
    assert rule_given.due(n, ["r1"], lambda i: "be brief") == ["r1"]
    assert not n.exists()


def test_processes_at_once_each_take_their_rule():
    src = os.path.dirname(os.path.dirname(os.path.dirname(rule_given.__file__)))
    env = {**os.environ, "PYTHONPATH": src}
    code = (
        "import sys\n"
        "from claude_ops.hooks import rule_given as g\n"
        "n = g.note({'session_id': 's-1'})\n"
        "g.take(n, [sys.argv[1]], lambda i: 'text', 2000)\n"
    )
    ids = [f"r{i}" for i in range(6)]
    ps = [subprocess.Popen([sys.executable, "-c", code, rid], env=env, stderr=subprocess.PIPE, text=True)
          for rid in ids]
    errs = [p.communicate()[1] for p in ps]
    assert [p.returncode for p in ps] == [0] * 6, errs
    n = rule_given.note(payload())
    assert rule_given.due(n, ids, lambda i: "text") == []


def test_a_failed_write_leaves_the_rule_due(monkeypatch):
    n = rule_given.note(payload())
    real = rule_given.os.write

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(rule_given.os, "write", boom)
    with pytest.raises(OSError):
        rule_given.take(n, ["r1"], lambda i: "be brief", 2000)
    with pytest.raises(OSError):
        rule_given.once(n)
    monkeypatch.setattr(rule_given.os, "write", real)
    assert rule_given.due(n, ["r1"], lambda i: "be brief") == ["r1"]


def test_a_half_write_raises_and_leaves_the_file_as_it_was(monkeypatch):
    n = rule_given.note(payload())
    real = rule_given.os.write
    rule_given.take(n, ["r0"], lambda i: "a", 2000)
    before = n.read_bytes()
    monkeypatch.setattr(rule_given.os, "write", lambda fd, data: real(fd, data[: len(data) // 2]))
    with pytest.raises(OSError):
        rule_given.take(n, ["r1"], lambda i: "b", 2000)
    monkeypatch.setattr(rule_given.os, "write", real)
    assert n.read_bytes() == before
    assert rule_given.due(n, ["r1"], lambda i: "be brief") == ["r1"]


def test_a_broken_line_does_not_hide_the_lines_after_it():
    n = rule_given.note(payload())
    rule_given.take(n, ["r0"], lambda i: "a", 2000)
    with n.open("a", encoding="utf-8") as f:
        f.write("this is not a record\n")
    rule_given.take(n, ["r1"], lambda i: "b", 2000)
    assert rule_given.due(n, ["r0", "r1"], {"r0": "a", "r1": "b"}.__getitem__) == []


def test_once_is_true_the_first_time_and_false_after():
    n = rule_given.note(payload())
    assert rule_given.once(n) is True
    assert rule_given.once(n) is False


def test_old_rules_files_go_at_the_next_delivery_and_a_letter_stays(guide):
    guide.mkdir(parents=True, exist_ok=True)
    old = guide / "old.rules"
    old.write_text("x", encoding="utf-8")
    os.utime(old, (0, 0))
    letter = guide / "letter.txt"
    letter.write_text("mine", encoding="utf-8")
    os.utime(letter, (0, 0))
    n = rule_given.note(payload("new"))
    rule_given.take(n, ["r1"], lambda i: "a", 2000)
    assert not old.exists()
    assert letter.read_text(encoding="utf-8") == "mine"


def test_log_writes_at_and_the_given_keys(guide):
    rule_given.log({"session_id": "s-1"}, tool="Bash")
    records = logged(guide)
    assert len(records) == 1
    assert "at" in records[0] and records[0]["tool"] == "Bash"
    assert "name" not in records[0]


def test_log_takes_the_last_custom_title_and_never_the_command(guide, tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(
        json.dumps({"customTitle": "first"}) + "\n"
        + json.dumps({"type": "x"}) + "\n"
        + json.dumps({"customTitle": "last"}) + "\n",
        encoding="utf-8",
    )
    rule_given.log({"session_id": "s-1", "transcript_path": str(t), "command": "rm -rf /"}, tool="Bash")
    records = logged(guide)
    assert records[-1]["name"] == "last"
    raw = "".join(p.read_text() for p in guide.rglob("*") if p.is_file())
    assert "rm -rf" not in raw


def test_a_folder_that_cannot_be_made_raises_nothing(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_OPS_GUIDE_FILES", str(blocker / "sub"))
    assert rule_given.log({"session_id": "s-1"}, tool="Bash") is None

def test_a_rule_whose_words_changed_comes_again():
    n = rule_given.note(payload())
    rule_given.take(n, ["r1", "r2"], {"r1": "be brief", "r2": "be kind"}.__getitem__, 2000)
    new = {"r1": "be brief, always", "r2": "be kind"}.__getitem__
    d = rule_given.take(n, ["r1", "r2"], new, 2000)
    assert [(s.id, s.text) for s in d.slices] == [("r1", "be brief, always")]
    assert rule_given.take(n, ["r1", "r2"], new, 2000) is None


def test_a_rule_that_changes_between_its_parts_starts_over_even_at_the_same_length():
    n = rule_given.note(payload())
    rule_given.take(n, ["long"], lambda i: "x" * 70000, 30000)
    got = ""
    while d := rule_given.take(n, [], lambda i: "y" * 70000, 30000):
        got += d.slices[0].text
    assert got == "y" * 70000
