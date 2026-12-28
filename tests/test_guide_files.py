import io
import json
import os

import pytest

from claude_ops.hooks import guide_files as g

TEXT = "---\nname: charts\ndescription: How to draw a chart\n---\n\n# Charts\n\nUse one axis.\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_OPS_GUIDE_FILES", raising=False)
    return tmp_path


def skill(root, name, text=TEXT):
    p = root / ".claude" / "skills" / name / "SKILL.md"
    p.parent.mkdir(parents=True)
    p.write_text(text)
    return p


def call(name="charts", tool="Skill", cwd="", **more):
    return {"tool_name": tool, "tool_input": {"skill": name, **more}, "cwd": str(cwd)}


def test_a_guide_is_answered_with_its_file(home):
    p = skill(home / "home", "charts")
    said = g.check(call())
    assert str(p) in said and "Read tool" in said


def test_the_persons_own_skill_comes_before_the_projects_as_in_claude_code(home):
    theirs = skill(home / "project", "charts")
    assert str(theirs) in g.check(call(cwd=home / "project"))
    mine = skill(home / "home", "charts")
    assert str(mine) in g.check(call(cwd=home / "project"))


@pytest.mark.parametrize("text", [
    TEXT.replace("Use one", "Draw $ARGUMENTS with one"),
    TEXT.replace("Use one", "Now it is !`date`. Use one"),
    TEXT.replace("Use one", "See ${CLAUDE_SKILL_DIR}/axes.md. Use one"),
    TEXT.replace("Use one", "${CLAUDE_SESSION_ID} uses one"),
    TEXT + "\n```!\ndate\n```\n",
    TEXT.replace("---\n\n#", "arguments: [month]\n---\n\n#"),
    TEXT.replace("---\n\n#", "context: fork\n---\n\n#"),
    TEXT.replace("---\n\n#", "allowed-tools: Bash(git *)\n---\n\n#"),
    TEXT.replace("---\n\n#", "effort: medium\n---\n\n#"),
])
def test_a_skill_that_is_more_than_its_text_opens_as_before(home, text):
    skill(home / "home", "charts", text)
    assert g.check(call()) is None


def test_words_in_the_text_are_not_its_front_matter(home):
    skill(home / "home", "charts", TEXT + "\nmodel: say which one\neffort: say how much\n")
    assert g.check(call())


def test_what_is_kept_unknown_or_no_skill_goes_on(home):
    skill(home / "home", "rules")
    assert g.check(call("rules"), {"rules"}) is None
    assert g.check(call("built-in")) is None
    assert g.check(call("some-plugin:thing")) is None
    assert g.check(call("../rules")) is None
    assert g.check(call("rules", tool="Read")) is None


def test_a_folder_beside_it_holds_the_text_of_a_built_in_skill(home):
    (home / "guides").mkdir()
    (home / "guides" / "built-in.md").write_text(TEXT)
    assert str(home / "guides" / "built-in.md") in g.check(call("built-in"), also=str(home / "guides"))


def test_arguments_are_not_forgotten(home):
    skill(home / "home", "charts")
    assert "Your arguments" in g.check(call(args="the sales of May"))
    assert "Your arguments" not in g.check(call())


def test_the_hook_refuses_with_the_reason(home, monkeypatch, capsys):
    skill(home / "home", "charts")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call())))
    assert g.main([]) == 2
    assert capsys.readouterr().err.startswith("Blocked: the guide 'charts'")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call())))
    assert g.main(["--keep", "charts"]) == 0


def run(monkeypatch, capsys, payload, *argv):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = g.main(list(argv))
    said = capsys.readouterr()
    return rc, said.out, said.err


def started(session, source="compact"):
    return {"hook_event_name": "SessionStart", "source": source, "session_id": session}


def test_after_a_compaction_the_files_of_this_conversation_are_named(home, monkeypatch, capsys):
    charts, trips = skill(home / "home", "charts"), skill(home / "home", "trips")
    for name in ("charts", "trips", "charts"):
        assert run(monkeypatch, capsys, {**call(name), "session_id": "s-1"})[0] == 2
    rc, out, _ = run(monkeypatch, capsys, started("s-1"))
    line = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert rc == 0 and line.count(str(charts)) == 1 and line.index(str(trips)) < line.index(str(charts))
    assert "Read one again if its job still goes on" in line


def test_nothing_is_said_where_nothing_was_read_as_a_file(home, monkeypatch, capsys):
    p = skill(home / "home", "charts")
    run(monkeypatch, capsys, {**call(), "session_id": "s-1"})
    assert run(monkeypatch, capsys, started("s-2")) == (0, "", "")
    assert run(monkeypatch, capsys, started("s-1", "resume")) == (0, "", "")
    assert run(monkeypatch, capsys, started("../s-1")) == (0, "", "")
    p.unlink()
    assert run(monkeypatch, capsys, started("s-1")) == (0, "", "")


def test_a_skill_that_opens_as_before_is_not_noted(home, monkeypatch, capsys):
    skill(home / "home", "rules")
    assert run(monkeypatch, capsys, {**call("rules"), "session_id": "s-1"}, "--keep", "rules")[0] == 0
    assert run(monkeypatch, capsys, started("s-1")) == (0, "", "")


def test_old_notes_are_removed(home, monkeypatch, capsys):
    skill(home / "home", "charts")
    run(monkeypatch, capsys, {**call(), "session_id": "old"})
    old = g.notes("old")
    os.utime(old, (0, 0))
    strange = old.parent / "letter.txt"
    strange.write_text("mine")
    os.utime(strange, (0, 0))
    run(monkeypatch, capsys, {**call(), "session_id": "new"})
    assert not old.exists() and g.notes("new").is_file()
    assert strange.read_text() == "mine"


def test_a_helper_is_sent_to_the_file_and_leaves_no_note_for_the_session(home, monkeypatch, capsys):
    skill(home / "home", "charts")
    assert run(monkeypatch, capsys, {**call(), "session_id": "s-1", "agent_id": "a1"})[0] == 2
    assert run(monkeypatch, capsys, started("s-1")) == (0, "", "")
