"""A long text is split into a front page and files beside it, and no sentence of it may be lost."""
import subprocess

import pytest

from claude_ops import moved_text as mt

OLD = """---
name: guide
---
# Guide

Read this first. Never delete a
backup, except when a newer one exists. Ask when you are not sure.

## Rules

- A rule may be long and
  go on here. It has an exception.
- Never. Do it twice.
1. Never. Say why (e.g. a date).

> A quoted line.

| key | what it does |
```bash
run --all
```
"""


def said(text):
    return [[s.text for s in p] for p in mt.paragraphs(text)]


def test_the_sentences_of_each_kind_of_block():
    assert said(OLD) == [
        ["name: guide"], ["Guide"],
        ["Read this first.", "Never delete a backup, except when a newer one exists.", "Ask when you are not sure."],
        ["Rules"], ["A rule may be long and go on here.", "It has an exception."], ["Never.", "Do it twice."],
        ["Never.", "Say why (e.g.", "a date)."], ["A quoted line."], ["| key | what it does |"], ["run --all"]]


def test_a_sentence_ends_after_its_quote_or_bold_mark():
    assert said('**Do it.** He said "stop!" and `x.y` ran. #12 is closed.') == [
        ["**Do it.**", 'He said "stop!"', "and `x.y` ran.", "#12 is closed."]]
    assert said("It closes\n#12 and goes on.\n- > quoted point") == [["It closes #12 and goes on."], ["quoted point"]]
    assert said("```\n# a comment. In code.\n```\n\n---\n\nAfter a rule.") == [
        ["# a comment. In code."], ["---"], ["After a rule."]]


def test_each_sentence_knows_its_line():
    assert [s.line for p in mt.paragraphs(OLD) for s in p] == [2, 4, 6, 6, 7, 9, 11, 12, 13, 13, 14, 14, 14, 16, 18, 20]


def test_a_split_that_loses_nothing():
    front = "---\nname: guide\n---\n# Guide\nRead this first. Never delete a backup,\nexcept when a newer one exists. Ask when you are not sure.\n\nThe rules are in rules.md."
    rules = "# Rules\n* A rule may be long and go on here. It has an exception.\n* Never. Do it twice.\n* Never. Say why (e.g. a date).\n\nA quoted line.\n\n| key | what it does |\n```\nrun --all\n```\n"
    r = mt.compare({"old": OLD}, {"front.md": front, "rules.md": rules}, front)
    assert (r.old, r.missing, r.parted, r.unnamed) == (16, [], [], [])
    assert [s.text for s in r.added] == ["The rules are in rules.md."]


@pytest.mark.parametrize("was, now, lost", [
    ("- Never. Do it twice.\n", "", ["Never.", "Do it twice."]),
    ("Do it twice.", "Do it once.", ["Do it twice."]),
    ("Ask when", "Do not ask when", ["Ask when you are not sure."]),
    ("a newer one exists.", "a newer one exists, or not.", ["Never delete a backup, except when a newer one exists."]),
    ("run --all", "run", ["run --all"]),
    ("1. Never. Say", "1. Say", ["Never."]),
])
def test_what_is_lost_is_named(was, now, lost):
    r = mt.compare({"old": OLD}, {"new": OLD.replace(was, now)})
    assert [s.text for s in r.missing] == lost


def test_of_two_equal_sentences_the_one_that_went_is_named():
    r = mt.compare({"old": OLD}, {"new": OLD.replace("- Never. Do it twice.\n", "")})
    assert [(s.line, s.text) for s in r.missing] == [(13, "Never."), (13, "Do it twice.")]
    r = mt.compare({"old": OLD}, {"new": OLD + "\nNever. Say it again.\n"})
    assert r.missing == [] and [(s.line, s.text) for s in r.added] == [(23, "Never."), (23, "Say it again.")]


def test_the_header_and_the_rows_of_a_table_are_a_line_each():
    assert said("---\nname: guide\ndescription: x\n---\n| a | b |\n| c | d |") == [
        ["name: guide"], ["description: x"], ["| a | b |"], ["| c | d |"]]


@pytest.mark.parametrize("old, new, lost, parted", [
    ("A. B.", "A.\n\nB. A.", 0, 1),                       # the same words, in another order
    ("A. B.\n\nC. A. B.", "A. B.\n\nC. A.\n\nB.", 0, 1),     # B follows A once and not twice
    ("A. B.\n\nA. C.", "A. B.\n\nC.", 1, 0),               # a paragraph that stands whole used its own A up
    ("A. X.\n\nA. Y.", "X. A.\n\nY.", 1, 1),               # one A cannot stand for two
])
def test_what_stood_twice_is_counted_twice(old, new, lost, parted):
    r = mt.compare({"old": old}, {"new": new})
    assert (len(r.missing), len(r.parted)) == (lost, parted), r


def test_an_exception_that_leaves_its_rule_is_named():
    r = mt.compare({"old": OLD}, {"a": OLD.replace(" It has an exception.", ""), "b": "It has an exception."})
    assert r.missing == [] and [(a.text, b.text) for a, b in r.parted] == [
        ("A rule may be long and go on here.", "It has an exception.")]
    # a sentence that is gone is missing, and not parted as well
    assert mt.compare({"old": OLD}, {"a": OLD.replace(" It has an exception.", "")}).parted == []


LIST = "Never delete a backup, except in these cases:\n\n- It is empty.\n  - Look twice.\n- A newer one exists.\n\nAsk first."


@pytest.mark.parametrize("new, parted", [
    ({"a": LIST}, []),
    ({"a": LIST.replace("- ", "* ").replace("\n\n- It", "\n- It")}, []),
    ({"a": "Never delete a backup, except in these cases:", "b": "- It is empty.\n  - Look twice.\n- A newer one exists.\n\nAsk first."},
     [("Never delete a backup, except in these cases:", "It is empty.")]),
    ({"a": LIST.replace("- A newer one exists.\n", ""), "b": "- A newer one exists."}, [("Look twice.", "A newer one exists.")]),
    # the paragraph after the list is no part of it
    ({"a": LIST.replace("\n\nAsk first.", ""), "b": "Ask first."}, []),
])
def test_a_list_that_leaves_its_sentence_is_named(new, parted):
    r = mt.compare({"old": LIST}, new)
    assert r.missing == [] and [(a.text, b.text) for a, b in r.parted] == parted


def test_a_colon_holds_what_stands_deeper_than_itself():
    old = "- **These:**\n  - one\n- two\n\nRun:\n```\nx\ny\n```\nSee:\n| a |\n| b |\n\nLast:\n\nWords."
    pairs = [(a.text, b.text) for a, b in mt._under_a_colon(mt.paragraphs(old))]
    assert pairs == [("**These:**", "one"), ("Run:", "x"), ("x", "y"), ("See:", "| a |"), ("| a |", "| b |")]
    # two files of one side are no neighbours, and a list under a list is linked once
    assert mt._under_a_colon(mt.paragraphs("Run:", "a") + mt.paragraphs("- x", "b")) == []
    assert len(mt._under_a_colon(mt.paragraphs("All:\n- these:\n  - x"))) == 2
    assert mt._under_a_colon(mt.paragraphs("---\nname:\nkind: x\n---\nText")) == []
    assert mt._under_a_colon(mt.paragraphs("See:\n> a quote\n\n# All:\n## Part")) == []
    assert len(mt._under_a_colon(mt.paragraphs("Do:\n1) this\n2. that"))) == 2


def test_the_parted_ones_are_in_the_order_of_the_text():
    r = mt.compare({"old": "Do:\n- x\n\nA. B."}, {"a": "Do:\n\nA.", "b": "- x\n- B."})
    assert [(a.line, b.text) for a, b in r.parted] == [(1, "x"), (4, "B.")]


def test_a_file_the_index_does_not_name():
    front = "See rules.md and more-notes.md."
    r = mt.compare({}, {"g/front.md": front, "g/rules.md": "x", "g/notes.md": "y"}, front)
    assert r.unnamed == ["g/notes.md"]


def test_the_command_reads_a_revision_and_folders(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "docs" / "guide").mkdir(parents=True)
    (tmp_path / "docs" / "GUIDE.md").write_text("One.\n\nTwo.\n")
    (tmp_path / "docs" / "guide" / "old.md").write_text("Three.\n")
    (tmp_path / "docs" / "guide" / "data.txt").write_text("Not markdown.\n")
    git("add", "docs")
    git("commit", "-q", "-m", "first")
    (tmp_path / "docs" / "GUIDE.md").write_text("One. See old.md.\n")
    (tmp_path / "docs" / "guide" / "two.md").write_text("Three.\n")

    assert mt.main(["HEAD:docs/GUIDE.md", "docs/GUIDE.md", "docs/guide/", "--index", "docs/GUIDE.md", "--added"]) == 1
    out = capsys.readouterr().out
    assert "missing  HEAD:docs/GUIDE.md:3  Two.\n" in out and "unnamed  docs/guide/two.md" in out
    assert "added    docs/GUIDE.md:1  See old.md.\n" in out
    assert "2 sentences before, 1 missing" in out and "read in 3 new files" in out
    # one of the two faults alone is enough
    assert mt.main(["HEAD:docs/GUIDE.md", "docs/GUIDE.md"]) == 1
    assert mt.main(["HEAD:docs/guide/old.md", "docs", "--index", "docs/GUIDE.md"]) == 1
    capsys.readouterr()
    # the whole folder at the revision, against itself
    assert mt.main(["HEAD:docs", "HEAD:docs"]) == 0
    assert "3 sentences before, 0 missing" in capsys.readouterr().out
    (tmp_path / "docs" / "GUIDE.md").write_text("One. See old.md, two.md.\n\nTwo.\n")
    assert mt.main(["HEAD:docs/GUIDE.md", ".", "--index", "docs/GUIDE.md"]) == 0
    assert "added  " not in capsys.readouterr().out


def test_a_file_that_is_named_twice_is_read_once(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "old.md").write_text("Never.\n\nNever.\n")
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "front.md").write_text("Never.\n")
    (tmp_path / "link.md").symlink_to(tmp_path / "new" / "front.md")
    assert mt.main(["old.md", "new", "./new/front.md", str(tmp_path / "new" / "front.md"), "link.md"]) == 1
    assert "1 missing" in (said := capsys.readouterr().out) and "read in 1 new files" in said


@pytest.mark.parametrize("args, why", [
    (["none.md", "front.md"], "none.md"), (["front.md", "empty"], "empty holds no .md file"),
    (["blank.md", "front.md"], "blank.md holds no text"), (["HEAD:front.md", "front.md"], "git could not read it"),
])
def test_a_text_that_cannot_be_read_is_no_answer(tmp_path, monkeypatch, capsys, args, why):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "empty").mkdir()
    (tmp_path / "front.md").write_text("One.\n")
    (tmp_path / "blank.md").write_text("\n \n")
    assert mt.main(args) == 2
    assert why in capsys.readouterr().err
