import io
import json

import pytest

from claude_ops.hooks import guide_files as g

TEXT = "---\nname: charts\ndescription: How to draw a chart\n---\n\n# Charts\n\nUse one axis.\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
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


def test_the_projects_own_skill_comes_first(home):
    skill(home / "home", "charts")
    mine = skill(home / "project", "charts")
    assert str(mine) in g.check(call(cwd=home / "project"))


@pytest.mark.parametrize("text", [
    TEXT.replace("Use one", "Draw $ARGUMENTS with one"),
    TEXT.replace("Use one", "Now it is !`date`. Use one"),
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
    assert capsys.readouterr().err.startswith("Blocked: the guide charts")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call())))
    assert g.main(["--keep", "charts"]) == 0
