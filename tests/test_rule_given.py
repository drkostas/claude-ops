import builtins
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


RULE = "Run the whole test suite in a clean checkout before every release."
BASE = "Base directory for this skill: /skills/release\n\n# Releases\n\n"


def line(uuid, parent, **rec):
    return {"uuid": uuid, "parentUuid": parent, "isSidechain": False, **rec}


def opened(uuid, parent, text, **rec):
    message = {"role": "user", "content": [{"type": "text", "text": BASE + text}]}
    return line(uuid, parent, type="user", isMeta=True, message=message, **rec)


def said(uuid, parent, content="go on"):
    return line(uuid, parent, type="user", message={"role": "user", "content": content})


def compacted(uuid="b"):
    return line(uuid, None, type="system", subtype="compact_boundary")


def put_back(uuid, parent, text):
    skill = {"name": "release", "path": "/skills/release", "content": BASE + text}
    return line(uuid, parent, type="attachment", attachment={"type": "invoked_skills", "skills": [skill]})


def answered(uuid, parent, mid="m-later", **rec):
    """A line the session wrote. `mid` is the id of its message."""
    message = {"id": mid, "role": "assistant", "content": [{"type": "text", "text": "on it"}]}
    return line(uuid, parent, type="assistant", message=message, **rec)


def talk(folder, *lines, tail="", reply=True):
    """A conversation file of these lines. With `reply` the session wrote a new message after the last of them."""
    path = folder / "conversation.jsonl"
    if reply and lines:
        lines = (*lines, answered("reply", lines[-1]["uuid"]))
    path.write_text("".join(json.dumps(row) + "\n" for row in lines) + tail, encoding="utf-8")
    return str(path)


def found(path, rule=RULE, **extra):
    return rule_given.in_front(["r1"], lambda i: rule, payload(transcript_path=path, **extra))


def test_a_rule_in_an_opened_skill_is_recorded_as_given(tmp_path):
    n = rule_given.note(payload())
    p = payload(transcript_path=talk(tmp_path, said("1", None), opened("2", "1", RULE)))
    assert rule_given.seen(n, ["r1"], lambda i: RULE, p) == ["r1"]
    record = [json.loads(row) for row in n.read_text().splitlines()]
    assert [list(r) for r in record] == [["reading"], ["given"]]
    assert record[1] == {"given": {"r1": rule_given._mark(RULE)}}
    assert rule_given.take(n, ["r1"], lambda i: RULE, 2000) is None
    assert rule_given.seen(n, ["r1"], lambda i: RULE, p) == []


@pytest.mark.parametrize("content", [BASE + RULE, [{"type": "text", "text": BASE + RULE}]])
def test_the_text_of_a_skill_may_be_a_string_or_blocks(tmp_path, content):
    row = line("1", None, type="user", isMeta=True, message={"role": "user", "content": content})
    assert found(talk(tmp_path, row)) == ["r1"]


@pytest.mark.parametrize("kept, expected", [
    ("Tag it first.\n", []),
    ("Tag it first.\n" + RULE + "\n", ["r1"]),
    ("Tag it first.\n" + RULE[:45], []),
], ids=["cut_before_the_rule", "cut_after_the_rule", "cut_inside_the_rule"])
def test_a_skill_put_back_after_a_compaction_counts_for_what_it_kept(tmp_path, kept, expected):
    path = talk(tmp_path, opened("1", None, RULE), compacted(), put_back("2", "b", kept), said("3", "2"))
    assert found(path) == expected


@pytest.mark.parametrize("parent", [None, "1"], ids=["no_parent", "with_a_parent"])
def test_a_skill_opened_before_the_last_compaction_does_not_count(tmp_path, parent):
    # the compaction ends what is in front, also when its line names the one before it
    path = talk(tmp_path, opened("1", None, RULE), compacted() | {"parentUuid": parent}, said("2", "b"))
    assert found(path) == []


def test_a_skill_between_two_compactions_does_not_count(tmp_path):
    path = talk(tmp_path, compacted("b1"), opened("1", "b1", RULE), compacted("b2"), said("2", "b2"))
    assert found(path) == []


def test_the_words_count_only_in_the_text_of_a_skill(tmp_path):
    result = [{"type": "tool_result", "tool_use_id": "c1", "content": BASE + RULE}]
    meta = line("4", "3", type="user", isMeta=True, message={"role": "user", "content": RULE})
    path = talk(tmp_path, said("1", None, BASE + RULE), said("2", "1", result), meta | {"uuid": "3", "parentUuid": "2"},
                opened("4", "3", RULE) | {"isSidechain": True}, said("5", "4"))
    assert found(path) == []


def test_a_skill_on_a_branch_that_was_left_does_not_count(tmp_path):
    path = talk(tmp_path, said("1", None), opened("2", "1", RULE), said("3", "1", "another way"))
    assert found(path) == []
    assert found(talk(tmp_path, said("1", None), opened("2", "1", RULE), said("3", "2"))) == ["r1"]


def test_parents_that_form_a_circle_end(tmp_path):
    assert found(talk(tmp_path, opened("1", "2", RULE), said("2", "1"))) == ["r1"]


def test_a_helper_gets_the_rule(tmp_path):
    path = talk(tmp_path, opened("1", None, RULE))
    assert found(path) == ["r1"]
    assert found(path, agent_id="a1") == []


@pytest.mark.parametrize("kind", ["missing", "folder", "no_path", "broken_last_line", "broken_line_between", "not_an_object"])
def test_a_transcript_that_leaves_doubt_counts_for_nothing(tmp_path, kind):
    rows = (opened("1", None, RULE), said("2", "1"))
    if kind == "missing":
        path = str(tmp_path / "none.jsonl")
    elif kind == "folder":
        path = str(tmp_path)
    elif kind == "no_path":
        path = ""
    elif kind == "broken_last_line":
        path = talk(tmp_path, *rows, tail='{"uuid": "3", "parentUu')
    elif kind == "broken_line_between":
        later = "".join(json.dumps(row) + "\n" for row in (rows[1], answered("3", "2")))
        path = talk(tmp_path, rows[0], reply=False, tail="{broken\n" + later)
    else:
        path = talk(tmp_path, *rows, tail="[1]\n")
    assert found(path) == []


def test_a_rule_whose_words_changed_since_the_skill_was_read_is_not_counted(tmp_path):
    path = talk(tmp_path, opened("1", None, RULE))
    assert found(path, rule=RULE.replace("every", "each")) == []


def test_other_line_breaks_and_blanks_are_the_same_words(tmp_path):
    path = talk(tmp_path, opened("1", None, RULE.replace(" a ", "\n  a\t") + "\nThen tag it."))
    assert found(path, rule=f"  {RULE.replace(' suite ', ' suite' + chr(10))}\n") == ["r1"]


@pytest.mark.parametrize("letters, expected", [(39, []), (40, ["r1"])])
def test_a_rule_needs_forty_letters_to_count(tmp_path, letters, expected):
    rule = ("Never skip a test. " * 3)[:letters]
    assert len(rule) == letters and rule == rule.strip()
    assert found(talk(tmp_path, opened("1", None, rule)), rule=rule) == expected


@pytest.mark.parametrize("boundary", [False, True])
def test_a_read_that_does_not_reach_the_start_or_a_compaction_counts_for_nothing(tmp_path, monkeypatch, boundary):
    first = [compacted()] if boundary else [said("0", None)]
    path = talk(tmp_path, said("x", None, "y" * 3000), *first, opened("1", first[0]["uuid"], RULE), said("2", "1"))
    assert found(path) == ["r1"]
    monkeypatch.setattr(rule_given, "FRONT_BYTES", 2000)
    assert found(path) == (["r1"] if boundary else [])


def test_more_than_the_limit_after_the_last_compaction_counts_for_nothing(tmp_path, monkeypatch):
    path = talk(tmp_path, compacted(), opened("1", "b", RULE), said("2", "1", "y" * 3000), opened("3", "2", RULE))
    monkeypatch.setattr(rule_given, "FRONT_BYTES", 2000)
    assert found(path) == []


@pytest.mark.parametrize("ids", [[], ["r1"]])
def test_with_no_rule_due_the_transcript_is_not_opened(tmp_path, monkeypatch, ids):
    n = rule_given.note(payload())
    rule_given.take(n, ["r1"], lambda i: RULE, 2000)

    def opened_it(*args, **kwargs):
        raise AssertionError("the transcript was opened")

    monkeypatch.setattr(rule_given, "_skills_in_front", opened_it)
    assert rule_given.seen(n, ids, lambda i: RULE, payload(transcript_path=talk(tmp_path))) == []


def test_a_rule_given_in_part_or_owed_goes_on_as_it_is(tmp_path):
    n = rule_given.note(payload())
    long = "".join(str(i) for i in range(2000))
    texts = {"long": long, "r1": RULE}.__getitem__
    first = rule_given.take(n, ["long", "r1"], texts, 2000)
    assert [s.id for s in first.slices] == ["long"]
    p = payload(transcript_path=talk(tmp_path, opened("1", None, long + "\n" + RULE)))
    before = n.read_bytes()
    assert rule_given.seen(n, ["long", "r1"], texts, p) == []
    assert n.read_bytes() == before
    got = first.slices[0].text
    while d := rule_given.take(n, [], texts, 2000):
        got += "".join(s.text for s in d.slices if s.id == "long")
    assert got == long


# a message of the session that opens a skill and may do something else, then the result of the opening
def opening(*more):
    return (answered("1", None, "m1"), *more, said("r", more[-1]["uuid"] if more else "1", "launched"))


@pytest.mark.parametrize("second_call_after", [False, True], ids=["ends_with_the_skill", "same_message_after_it"])
def test_a_call_written_before_the_skill_was_read_gets_the_rule(tmp_path, second_call_after):
    rows = [*opening(answered("2", "1", "m1")), opened("3", "r", RULE)]
    if second_call_after:
        rows.append(answered("4", "3", "m1"))
    assert found(talk(tmp_path, *rows, reply=False)) == []


def test_a_new_message_after_the_skill_has_read_it(tmp_path):
    rows = (*opening(), opened("3", "r", RULE), answered("4", "3", "m2"))
    assert found(talk(tmp_path, *rows, reply=False)) == ["r1"]


@pytest.mark.parametrize("message", [None, {}, {"id": ""}, {"id": 7}])
def test_a_line_of_the_session_without_a_message_id_does_not_count(tmp_path, message):
    rows = (*opening(), opened("3", "r", RULE), answered("4", "3") | {"message": message})
    assert found(talk(tmp_path, *rows, reply=False)) == []


def test_a_skill_put_back_after_a_compaction_needs_no_later_message(tmp_path):
    assert found(talk(tmp_path, compacted(), put_back("2", "b", RULE), reply=False)) == ["r1"]


@pytest.mark.parametrize("rule, skill", [
    ("When the release is running, wait at most 10", "When the release is running, wait at most 100 seconds."),
    ("lock the branch before the release is built and tagged", "Then unlock the branch before the release is built and tagged"),
], ids=["a_longer_number", "a_longer_word"])
def test_a_rule_is_found_in_whole_words_only(tmp_path, rule, skill):
    assert found(talk(tmp_path, opened("1", None, skill)), rule=rule) == []


@pytest.mark.parametrize("text", [RULE + " Then tag it.", "Tag it first. " + RULE], ids=["at_the_start", "at_the_end"])
def test_a_rule_at_an_end_of_the_skill_counts(tmp_path, text):
    row = put_back("1", None, "")
    row["attachment"]["skills"][0]["content"] = text
    assert found(talk(tmp_path, row)) == ["r1"]


@pytest.mark.parametrize("had", [False, True], ids=["first_rule", "a_record_before"])
def test_a_record_emptied_while_the_transcript_is_read_gets_nothing(tmp_path, monkeypatch, had):
    n = rule_given.note(payload())
    if had:
        rule_given.take(n, ["r0"], lambda i: "be brief", 2000)
    real = rule_given.in_front

    def compacting(*args):
        got = real(*args)
        assert got == ["r1"]
        rule_given.forget(n)
        return got

    monkeypatch.setattr(rule_given, "in_front", compacting)
    p = payload(transcript_path=talk(tmp_path, opened("1", None, RULE)))
    assert rule_given.seen(n, ["r1"], lambda i: RULE, p) == []
    assert n.read_text() == ""


def test_a_compaction_line_of_a_side_chain_ends_nothing(tmp_path):
    side = compacted("s") | {"isSidechain": True}
    assert found(talk(tmp_path, opened("1", None, RULE), side, said("2", "1"))) == ["r1"]


def test_a_given_rule_whose_new_words_stand_in_a_skill_counts(tmp_path):
    n = rule_given.note(payload())
    rule_given.take(n, ["r1"], lambda i: "be brief", 2000)
    p = payload(transcript_path=talk(tmp_path, opened("1", None, RULE)))
    assert rule_given.seen(n, ["r1"], lambda i: RULE, p) == ["r1"]
    assert rule_given.due(n, ["r1"], lambda i: RULE) == []


def test_a_pipe_in_place_of_the_transcript_is_not_waited_for(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    src = os.path.dirname(os.path.dirname(os.path.dirname(rule_given.__file__)))
    code = ("import sys\n"
            "from claude_ops.hooks import rule_given as g\n"
            "print(g.in_front(['r1'], lambda i: 'word ' * 20, {'transcript_path': sys.argv[1]}))\n")
    run = subprocess.run([sys.executable, "-c", code, str(pipe)], env={**os.environ, "PYTHONPATH": src},
                         capture_output=True, text=True, timeout=30, check=True)
    assert run.stdout == "[]\n"


def test_a_skill_with_no_message_of_the_session_at_all_around_it_does_not_count(tmp_path):
    assert found(talk(tmp_path, said("1", None), opened("2", "1", RULE), reply=False)) == []


def test_an_answer_of_a_side_chain_does_not_show_that_the_session_read_the_skill(tmp_path):
    side = answered("4", "3", mid="m-side", isSidechain=True)
    path = talk(tmp_path, said("1", None), answered("2", "1", mid="m-open"), opened("3", "2", RULE), side, said("5", "4"),
                reply=False)
    assert found(path) == []


def test_a_rule_another_call_took_while_the_transcript_was_read_is_not_recorded_again(tmp_path, monkeypatch):
    n = rule_given.note(payload())
    p = payload(transcript_path=talk(tmp_path, said("1", None), opened("2", "1", RULE)))
    real = rule_given.in_front

    def meanwhile(ids, text, asked):
        rule_given.take(n, ["r1"], lambda i: RULE, 2000)
        return real(ids, text, asked)

    monkeypatch.setattr(rule_given, "in_front", meanwhile)
    assert rule_given.seen(n, ["r1"], lambda i: RULE, p) == []


OTHER = "PreToolUse:Bash hook error: Blocked: another check does not let this command run."


def shown(*ids, text="be brief"):
    return "Blocked: these rules belong to what you are about to do.\n" + "".join(f"=== rule {i} ===\n{text}\n" for i in ids)


def answer(path, call, content):
    block = {"type": "tool_result", "tool_use_id": call, "is_error": True, "content": content}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": [block]}}) + "\n")


def delivered(folder, ids, call="c1", text=lambda i: "be brief", **extra):
    """A record with one delivery to `call`, the payload of the next call and the conversation file."""
    conversation = folder / "conversation.jsonl"
    conversation.touch()
    p = payload(transcript_path=str(conversation), **extra)
    n = rule_given.note(p)
    rule_given.take(n, ids, text, 30000, call)
    return n, p, conversation


def records(n):
    return [json.loads(row) for row in n.read_text().splitlines()]


def test_a_shown_delivery_is_settled_and_stays_given(tmp_path):
    n, p, conversation = delivered(tmp_path, ["r1", "r2"])
    answer(conversation, "c1", shown("r1", "r2"))
    assert rule_given.check_shown(n, p) == []
    assert records(n)[-1] == {"shown": "c1"}
    assert rule_given.due(n, ["r1", "r2"], lambda i: "be brief") == []


def test_a_hidden_delivery_is_lost_and_owed(tmp_path):
    n, p, conversation = delivered(tmp_path, ["r1", "r2"])
    answer(conversation, "c1", OTHER)
    assert rule_given.check_shown(n, p) == ["r1", "r2"]
    assert records(n)[-1] == {"lost": {"call": "c1", "rules": ["r1", "r2"]}, "hidden": True}
    assert rule_given.due(n, [], lambda i: "be brief") == ["r1", "r2"]
    assert rule_given.check_shown(n, p) == []


@pytest.mark.parametrize("given, held, lost", [
    (["A1.1", "A1.10"], "A1.10", ["A1.1"]),
    (["A1.1", "A1.10"], "A1.1", ["A1.10"]),
], ids=["the_longer_is_shown", "the_shorter_is_shown"])
def test_a_heading_settles_only_its_own_id(tmp_path, given, held, lost):
    n, p, conversation = delivered(tmp_path, given)
    answer(conversation, "c1", shown(held))
    assert rule_given.check_shown(n, p) == lost


@pytest.mark.parametrize("words", [
    "=== rule r1 ===\nbe brief\nAs === rule r2 ===\nbe brief\n".replace("r2 ===\n", "r2 === says, "),
    "=== rule r1 ===\nbe brief\n  === rule r2 ===\nbe brief\n> === rule r2 ===\nbe brief\n",
    "=== rule r1 ===\nbe brief\n=== rule r2 === is named by another check\nbe brief\n",
], ids=["in_a_rule_text", "not_at_the_start", "not_the_whole_line"])
def test_only_a_heading_line_counts(tmp_path, words):
    n, p, conversation = delivered(tmp_path, ["r1", "r2"])
    answer(conversation, "c1", words)
    assert rule_given.check_shown(n, p) == ["r2"]


def test_a_rule_given_again_before_the_settling_stays_given(tmp_path):
    n, p, conversation = delivered(tmp_path, ["r1"])
    rule_given.take(n, ["r1"], lambda i: "be brief, always", 30000, "c2")
    answer(conversation, "c1", OTHER)
    assert rule_given.check_shown(n, p) == ["r1"]
    assert rule_given.due(n, ["r1"], lambda i: "be brief, always") == []


def test_a_lost_first_part_starts_over_although_the_second_was_taken(tmp_path):
    long = "x" * 70000
    n, p, conversation = delivered(tmp_path, ["long"], text=lambda i: long)
    rule_given.take(n, [], lambda i: long, 30000, "c2")
    answer(conversation, "c1", OTHER)
    second = json.loads(n.read_text().splitlines()[-1])["pieces"]["long"]
    start, end = second[:2]
    answer(conversation, "c2", f"=== rule long, letters {start + 1} to {end} of 70000 ===\n{long[start:end]}\n")
    assert rule_given.check_shown(n, p) == ["long"]
    d = rule_given.take(n, [], lambda i: long, 30000, "c3")
    assert (d.part, d.of, d.slices[0].start) == (1, 3, 0)


@pytest.mark.parametrize("kind", ["missing", "folder"])
def test_a_conversation_file_that_cannot_be_read_is_not_known(tmp_path, kind):
    n, p, _ = delivered(tmp_path, ["r1"])
    p["transcript_path"] = {"missing": str(tmp_path / "none.jsonl"), "folder": str(tmp_path)}[kind]
    before = n.read_bytes()
    assert rule_given.check_shown(n, p) == []          # a call that needs no rule
    assert n.read_bytes() == before
    assert rule_given.check_shown(n, p, ["r1"]) == []
    assert records(n)[-1] == {"unknown": {"call": "c1", "rules": ["r1"]}}
    assert rule_given.due(n, ["r1"], lambda i: "be brief") == ["r1"]


def test_a_payload_that_names_no_file_has_nothing_to_look_in(tmp_path):
    n, _, _ = delivered(tmp_path, ["r1"])
    before = n.read_bytes()
    assert rule_given.check_shown(n, payload(), ["r1"]) == []
    assert n.read_bytes() == before


def test_a_pipe_in_place_of_the_conversation_file_is_not_waited_for(tmp_path):
    _, p, _ = delivered(tmp_path, ["r1"])
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    p["transcript_path"] = str(pipe)
    src = os.path.dirname(os.path.dirname(os.path.dirname(rule_given.__file__)))
    code = ("import json, sys\n"
            "from claude_ops.hooks import rule_given as g\n"
            "p = json.loads(sys.argv[1])\n"
            "print(g.check_shown(g.note(p), p))\n")
    run = subprocess.run([sys.executable, "-c", code, json.dumps(p)], env={**os.environ, "PYTHONPATH": src},
                         capture_output=True, text=True, timeout=30, check=True)
    assert run.stdout == "[]\n"


def test_a_broken_line_does_not_hide_the_answer(tmp_path):
    n, p, conversation = delivered(tmp_path, ["r1"])
    conversation.write_text('{broken "c1"\n[1, "c1"]\n{"type": "user", "message": {"content": "c1"}}\n', encoding="utf-8")
    answer(conversation, "c1", shown("r1"))
    assert rule_given.check_shown(n, p) == []
    assert records(n)[-1] == {"shown": "c1"}


def test_with_all_settled_the_conversation_file_is_not_opened(tmp_path, monkeypatch):
    n, p, conversation = delivered(tmp_path, ["r1"])
    rule_given.take(n, ["r2"], lambda i: "be kind", 30000, "c2")
    answer(conversation, "c1", shown("r1"))
    answer(conversation, "c2", OTHER)
    rule_given.check_shown(n, p)
    real = builtins.open

    def guarded(file, *args, **kwargs):
        assert str(file) != str(conversation), "the conversation file was opened"
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    assert rule_given.check_shown(n, p) == []


def test_a_record_emptied_while_the_conversation_is_read_gets_nothing(tmp_path, monkeypatch):
    n, p, conversation = delivered(tmp_path, ["r1"])
    answer(conversation, "c1", OTHER)
    real = rule_given._answers

    def compacting(*args):
        got = real(*args)
        rule_given.forget(n)
        return got

    monkeypatch.setattr(rule_given, "_answers", compacting)
    assert rule_given.check_shown(n, p) == []
    assert n.read_text() == ""


def test_a_delivery_another_call_settled_meanwhile_is_not_settled_again(tmp_path, monkeypatch):
    n, p, conversation = delivered(tmp_path, ["r1"])
    answer(conversation, "c1", OTHER)
    real = rule_given._answers

    def meanwhile(*args):
        got = real(*args)
        monkeypatch.setattr(rule_given, "_answers", real)
        assert rule_given.check_shown(n, p) == ["r1"]
        return got

    monkeypatch.setattr(rule_given, "_answers", meanwhile)
    assert rule_given.check_shown(n, p) == []
    assert [r["lost"] for r in records(n) if "lost" in r] == [{"call": "c1", "rules": ["r1"]}]


def test_the_second_of_two_equal_headings_counts_when_its_words_fit(tmp_path):
    n, p, conversation = delivered(tmp_path, ["r1"])
    answer(conversation, "c1", "An earlier answer said:\n=== rule r1 ===\nbe long\n\n" + shown("r1"))
    assert rule_given.check_shown(n, p) == []
    assert records(n)[-1] == {"shown": "c1"}
