"""The repository tools: union, secret-shapes, mutate and plan-apply."""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from claude_ops import cli, mutate, plan_apply, secret_shapes, union
from claude_ops import waiting

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.org", "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
       "GIT_EDITOR": "true", "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd, *args, ok=True):
    return subprocess.run(["git", "-C", str(cwd), "-c", "merge.conflictStyle=diff3", *args],
                          capture_output=True, text=True, env=ENV, check=ok)


def rebasing(tmp_path, files, upstream, branch):
    """A repository whose main and branch `topic` each changed `files`; topic is mid-rebase."""
    d = tmp_path / "repo"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    for name, text in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
    git(d, "add", "-A")
    git(d, "commit", "-qm", "base")
    git(d, "checkout", "-qb", "topic")
    for name, text in branch.items():
        (d / name).write_text(text)
    git(d, "commit", "-qam", "topic")
    git(d, "checkout", "-q", "main")
    for name, text in upstream.items():
        (d / name).write_text(text)
    git(d, "commit", "-qam", "main")
    git(d, "checkout", "-q", "topic")
    git(d, "rebase", "-q", "main", ok=False)
    return d


REASONS = 'REASONS = {\n    "a": "first",\n}\n'


def test_union_keeps_both_added_entries_upstream_first(tmp_path):
    d = rebasing(tmp_path, {"r.py": REASONS},
                 {"r.py": REASONS.replace('"first",\n', '"first",\n    "m": "upstream",\n')},
                 {"r.py": REASONS.replace('"first",\n', '"first",\n    "b": "branch",\n')})
    assert "<<<<<<<" in (d / "r.py").read_text()
    assert union.settle_tree(d, env=ENV) == 0
    text = (d / "r.py").read_text()
    assert "<<<<<<<" not in text and text.index('"m"') < text.index('"b"')
    assert git(d, "rebase", "--continue", ok=False).returncode == 0


def test_union_settles_what_it_can_and_leaves_each_refused_file_as_git_left_it(tmp_path, capsys):
    code = "def f():\n    return 1\n"
    d = rebasing(tmp_path, {"a.py": code, "b.py": REASONS},
                 {"a.py": code.replace("1", "2"), "b.py": REASONS.replace('"first",\n', '"first",\n    "m": 1,\n')},
                 {"a.py": code.replace("1", "3"), "b.py": REASONS.replace('"first",\n', '"first",\n    "b": 2,\n')})
    before = (d / "a.py").read_text()
    assert union.settle_tree(d, env=ENV) == 1
    err = capsys.readouterr().err
    assert (d / "a.py").read_text() == before and "<<<<<<<" in before
    assert "a.py: refused" in err and "settle by hand: a.py" in err
    b = (d / "b.py").read_text()
    assert "<<<<<<<" not in b and b.index('"m"') < b.index('"b"')
    unmerged = git(d, "diff", "--name-only", "--diff-filter=U").stdout.split()
    assert unmerged == ["a.py"]


NOTES = "# notes\n\n- first\n"


def test_union_given_one_conflicted_file_settles_only_that_file(tmp_path, capsys):
    d = rebasing(tmp_path, {"a.md": NOTES, "docs/b.md": NOTES},
                 {"a.md": NOTES + "- upstream a\n", "docs/b.md": NOTES + "- upstream b\n"},
                 {"a.md": NOTES + "- branch a\n", "docs/b.md": NOTES + "- branch b\n"})
    assert union.main([str(d / "docs" / "b.md")]) == 0
    b = (d / "docs" / "b.md").read_text()
    assert "<<<<<<<" not in b and b.index("upstream b") < b.index("branch b")
    assert git(d, "diff", "--name-only", "--diff-filter=U").stdout.split() == ["a.md"]
    assert "<<<<<<<" in (d / "a.md").read_text()
    assert "kept both sides in docs/b.md" in capsys.readouterr().out


def test_union_given_a_folder_below_the_top_settles_the_whole_worktree(tmp_path):
    d = rebasing(tmp_path, {"a.md": NOTES, "docs/b.md": NOTES},
                 {"a.md": NOTES + "- upstream a\n", "docs/b.md": NOTES + "- upstream b\n"},
                 {"a.md": NOTES + "- branch a\n", "docs/b.md": NOTES + "- branch b\n"})
    assert union.main([str(d / "docs")]) == 0
    assert git(d, "diff", "--name-only", "--diff-filter=U").stdout.split() == []
    assert "<<<<<<<" not in (d / "a.md").read_text() + (d / "docs" / "b.md").read_text()


def test_union_refuses_a_file_with_no_conflict_and_a_path_outside_a_worktree(tmp_path, capsys):
    d = rebasing(tmp_path, {"a.md": NOTES, "clean.md": NOTES},
                 {"a.md": NOTES + "- upstream a\n"}, {"a.md": NOTES + "- branch a\n"})
    before = (d / "a.md").read_text()
    assert union.main([str(d / "clean.md")]) == 2
    err = capsys.readouterr().err
    assert "holds no conflict git knows of" in err and "Traceback" not in err
    assert (d / "a.md").read_text() == before
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "f.md").write_text(NOTES)
    for path in (plain, plain / "f.md", tmp_path / "nowhere.md"):
        assert union.main([str(path)]) == 2
        err = capsys.readouterr().err
        assert "is not in a git worktree" in err and "Usage: claude-ops union" in err


def test_union_refuses_a_name_defined_twice(tmp_path, capsys):
    base = "import os\n\n\ndef first():\n    return 1\n"
    same = "\n\ndef derived(x):\n    return x\n"
    d = rebasing(tmp_path, {"m.py": base}, {"m.py": base + same},
                 {"m.py": base + same.replace("return x", "return x.strip()")})
    assert union.settle_tree(d, env=ENV) == 1
    assert "derived" in capsys.readouterr().err
    assert union.defined_twice("H = 1\nH = 2\nX = 3\n", "H = 1\nH = 2\n", "H = 1\nH = 2\nX = 3\n") == []


def test_union_refuses_a_key_both_sides_added_to_one_dict(tmp_path, capsys):
    d = rebasing(tmp_path, {"r.py": REASONS},
                 {"r.py": REASONS.replace('"first",\n', '"first",\n    "m": "upstream",\n')},
                 {"r.py": REASONS.replace('"first",\n', '"first",\n    "m": "branch",\n')})
    assert union.settle_tree(d, env=ENV) == 1
    assert "'m' twice in one dict" in capsys.readouterr().err
    assert "<<<<<<<" in (d / "r.py").read_text()


def test_union_set_refuses_one_entry_both_sides_changed(tmp_path, capsys):
    why = 'WHY = {\n    "a": "first",\n    "b": "second",\n}\n'
    d = rebasing(tmp_path, {"why.py": why}, {"why.py": why.replace('"first"', '"first, upstream"')},
                 {"why.py": why.replace('"first"', '"first, branch"')})
    assert union.settle_tree(d, sets=("why.py",), env=ENV) == 1
    assert "'a' twice in one dict" in capsys.readouterr().err


def test_union_repeated_keys_measures_each_side():
    twice = 'X = {\n    "a": 1,\n    "a": 2,\n}\n'
    assert union.repeated_keys(twice, twice, 'X = {\n    "a": 1,\n}\n') == []
    assert union.repeated_keys(twice, 'X = {\n    "a": 1,\n}\n', 'X = {\n    "a": 2,\n}\n') == ["'a'"]
    assert union.repeated_keys('X = {"a": 1}\nY = {"a": 2}\n', None, None) == []
    with pytest.raises(union.Refused):
        union.repeated_keys("X = {\n", None, None)


@pytest.mark.parametrize("asked, reader, clean, doubled, side", [
    ("repeated_keys", "keys_repeated", 'X = {"a": 1}\n', 'X = {"a": 1, "a": 2}\n', 'X = {"a": 1}\n'),
    ("defined_twice", "top_names", "H = 1\n", "H = 1\nH = 2\n", "H = 1\n")])
def test_union_reads_the_two_sides_only_when_the_result_repeats_something(monkeypatch, asked, reader, clean, doubled, side):
    read, real = [], getattr(union, reader)
    monkeypatch.setattr(union, reader, lambda text: read.append(text) or real(text))
    assert getattr(union, asked)(clean, side, side) == [] and read == [clean]
    read.clear()
    assert getattr(union, asked)(doubled, side, side) and read == [doubled, side, side]


DEBT = "DEBT = [\n    (\"a.py\", \"f\"),\n    (\"b.py\", \"g\"),\n    (\"c.py\", \"h\"),\n]\n"


def test_union_set_keeps_both_adds_and_both_removals_side_by_side(tmp_path):
    # upstream retires b and adds d after it; the branch adds e right beside b
    up = DEBT.replace('    ("b.py", "g"),\n', '    ("d.py", "k"),\n')
    br = DEBT.replace('    ("b.py", "g"),\n', '    ("b.py", "g"),\n    ("e.py", "m"),\n')
    d = rebasing(tmp_path, {"debt.py": DEBT}, {"debt.py": up}, {"debt.py": br})
    assert "<<<<<<<" in (d / "debt.py").read_text()
    assert union.settle_tree(d, env=ENV) == 1                    # not named a set: refused
    assert union.settle_tree(d, sets=("debt.py",), env=ENV) == 0
    text = (d / "debt.py").read_text()
    assert '"b.py"' not in text and '"d.py"' in text and '"e.py"' in text and '"a.py"' in text
    assert git(d, "rebase", "--continue", ok=False).returncode == 0


def test_union_set_lists_an_entry_both_sides_added_once():
    base = "X = [\n    1,\n]\n"
    both = "X = [\n    1,\n    2,\n]\n"
    assert union.settle_set(base, both, both) == both
    assert union.settle_set(base, "X = [\n    1,\n    2,\n]\n", "X = [\n    1,\n    3,\n]\n") \
        == "X = [\n    1,\n    2,\n    3,\n]\n"
    with pytest.raises(union.Refused):
        union.settle_set(None, both, both)


def test_union_set_refuses_a_python_ledger_that_no_longer_parses(tmp_path):
    up = DEBT.replace("]\n", "\n")                             # upstream dropped the bracket
    br = DEBT.replace('    ("c.py", "h"),\n', '    ("c.py", "h"),\n    ("f.py", "n"),\n')
    d = rebasing(tmp_path, {"debt.py": DEBT}, {"debt.py": up}, {"debt.py": br})
    if "<<<<<<<" in (d / "debt.py").read_text():
        assert union.settle_tree(d, sets=("debt.py",), env=ENV) == 1


def test_union_ordered_file_lists_each_entry_once(tmp_path):
    d = rebasing(tmp_path, {"order.txt": "a\nb\n"}, {"order.txt": "a\nb\nc\nd\n"},
                 {"order.txt": "a\nb\nd\ne\n"})
    assert cli.main(["union", str(d), "--ordered", "order.txt"]) == 0
    assert (d / "order.txt").read_text() == "a\nb\nc\nd\ne\n"


def test_union_ordered_file_keeps_a_note_both_sides_wrote(tmp_path):
    d = rebasing(tmp_path, {"order.txt": "a\n"}, {"order.txt": "a\n# note\nb\n"},
                 {"order.txt": "a\n# about c\n# note\nc\n"})
    assert union.settle_tree(d, ordered=("order.txt",), env=ENV) == 0
    assert (d / "order.txt").read_text() == "a\n# note\nb\n# about c\n# note\nc\n"


def test_union_journal_drops_a_stacked_base_entry():
    text = ("<<<<<<< HEAD\nupstream entry\n||||||| base\nlower branch entry\n=======\n"
            "lower branch entry\nmy entry\n>>>>>>> topic\n")
    assert union.settle("log.md", text, journals=("log.md",)) == "upstream entry\n\nmy entry\n"
    with pytest.raises(union.Refused):
        union.settle("log.md", text)          # not named a journal: refused


def test_union_refuses_without_a_base_and_a_lone_marker():
    with pytest.raises(union.Refused, match="diff3"):
        union.settle("x.py", "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> topic\n")
    with pytest.raises(union.Refused, match="markers left"):
        union.settle("x.md", "one\n||||||| parent of abc\ntwo\n")
    assert union.settle("x.md", "Title\n=======\n") == "Title\n=======\n"


def test_union_merges_json_by_keys():
    base = json.dumps({"a": 1}, indent=2) + "\n"
    ours = json.dumps({"a": 1, "m": 2}, indent=2) + "\n"
    theirs = json.dumps({"a": 1, "b": 3}, indent=2) + "\n"
    assert json.loads(union.settle_json(base, ours, theirs)) == {"a": 1, "m": 2, "b": 3}
    with pytest.raises(union.Refused):
        union.settle_json(base, json.dumps({"a": 2}, indent=2) + "\n", json.dumps({"a": 3}, indent=2) + "\n")


SHAPES = {"shapes": [{"name": "a passphrase key", "pattern": r"passphrase\s*=\s*\w", "detector": "Generic",
                      "date": "2025-01-01", "fix": "build the name at run time"}]}


def test_secret_shapes_reads_every_commit(tmp_path, capsys):
    shapes = tmp_path / "shapes.json"
    shapes.write_text(json.dumps(SHAPES))
    d = tmp_path / "repo"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    (d / "a.txt").write_text("hello\n")
    git(d, "add", "a.txt")
    git(d, "commit", "-qm", "base")
    base = git(d, "rev-parse", "HEAD").stdout.strip()
    (d / "a.txt").write_text("hello\npassphrase = value\n")
    git(d, "commit", "-qam", "add")
    (d / "a.txt").write_text("hello\n")
    git(d, "commit", "-qam", "remove")
    assert secret_shapes.main([str(d), base, "--shapes", str(shapes)]) == 1
    err = capsys.readouterr().err
    assert "a.txt:2" in err and "build the name at run time" in err
    assert secret_shapes.main([str(d), "HEAD", "--shapes", str(shapes)]) == 0
    assert secret_shapes.main([str(d), base, "--shapes", str(tmp_path / "none.json")]) == 2


def test_secret_shapes_added_lines():
    diff = "+++ b/f.py\n@@ -1,0 +3,2 @@\n+one\n+two\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
    assert secret_shapes.added_lines(diff) == [("f.py", 3, "one"), ("f.py", 4, "two")]


LIB = '''def grade(score):
    """A pass from 50."""
    if score >= 50:
        return "pass"
    return "fail"
'''
CHECK = "import sys\nsys.path.insert(0, sys.argv[1])\nimport lib\nraise SystemExit(0 if {cond} else 1)\n"


def project(tmp_path, cond):
    root = tmp_path / "project"
    root.mkdir()
    (root / "lib.py").write_text(LIB)
    (root / "check.py").write_text(CHECK.format(cond=cond))
    return root


def test_mutate_a_test_that_tries_the_edge_catches_everything(tmp_path):
    root = project(tmp_path, 'lib.grade(50) == "pass" and lib.grade(49) == "fail"')
    out = tmp_path / "r.jsonl"
    assert mutate.main([str(root), "--run", f"{sys.executable} {{copy}}/check.py {{copy}}",
                        "--function", "lib.py:grade", "--out", str(out)]) == 0
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert rows and all(r["caught"] for r in rows)
    assert (root / "lib.py").read_text() == LIB


def test_mutate_a_test_that_never_tries_the_edge_is_found(tmp_path, capsys):
    root = project(tmp_path, 'lib.grade(90) == "pass" and lib.grade(10) == "fail"')
    assert mutate.main([str(root), "--run", f"{sys.executable} {{copy}}/check.py {{copy}}",
                        "--function", "lib.py:grade"]) == 1
    assert "edge" in capsys.readouterr().out


def test_mutate_refuses_a_baseline_that_fails_and_a_run_without_copy(tmp_path):
    root = project(tmp_path, "False")
    run = f"{sys.executable} {{copy}}/check.py {{copy}}"
    assert mutate.main([str(root), "--run", run, "--function", "lib.py:grade"]) == 2
    assert mutate.main([str(root), "--run", "true", "--function", "lib.py:grade"]) == 2
    assert mutate.main([str(root), "--run", run, "--caught", "0", "--function", "lib.py:grade"]) == 2


def test_mutate_refuses_a_run_that_needs_a_shell(tmp_path, capsys):
    root = project(tmp_path, 'lib.grade(50) == "pass" and lib.grade(49) == "fail"')
    check = f"{sys.executable} {{copy}}/check.py {{copy}}"
    for run in (f"cd {{copy}} && {check}", f"{check} > out.txt", f"{check}; echo done", f"{check} 2>&1"):
        assert mutate.main([str(root), "--run", run, "--function", "lib.py:grade"]) == 2, run
        assert "bash -c" in capsys.readouterr().err
    assert mutate.needs_shell(["python3", "-m", "pytest", "-k", "a and b"]) is None
    assert mutate.main([str(root), "--run", f"bash -c 'cd {{copy}} && {check}'",
                        "--function", "lib.py:grade"]) == 0, "the same command through bash runs the test"


#: runs the named check files of the copy, and notes which ones in the file RAN names
RUNNER = """import os, runpy, sys
copy, names = sys.argv[1], sys.argv[2:]
sys.path.insert(0, copy)
with open(os.environ.get("RAN", os.devnull), "a") as f:
    f.write(" ".join(names) + "\\n")
for name in names:
    runpy.run_path(os.path.join(copy, name), run_name="__main__")
"""
CHECK_EDGE = """import lib
if lib.grade(50) != "pass" or lib.grade(49) != "fail":
    print("FAIL the edge")
    raise SystemExit(1)
"""
CHECK_TOP = 'import lib\nassert lib.grade(90) == "pass"\n'


def with_checks(tmp_path, faults):
    root = tmp_path / "project"
    root.mkdir()
    for name, text in (("lib.py", LIB), ("run.py", RUNNER), ("check_edge.py", CHECK_EDGE),
                       ("check_top.py", CHECK_TOP)):
        (root / name).write_text(text)
    listed = tmp_path / "faults.json"
    listed.write_text(json.dumps(faults))
    run = f"{sys.executable} {{copy}}/run.py {{copy}} {{tests}}"
    return root, [str(root), "--run", run, "--mutations", str(listed)]


def fault(old, new, *tests):
    return {"file": "lib.py", "old": old, "new": new, "suites": list(tests)}


def test_mutate_each_mutation_runs_its_own_tests_and_each_baseline_once(tmp_path, monkeypatch, capsys):
    ran = tmp_path / "ran"
    monkeypatch.setenv("RAN", str(ran))
    root, args = with_checks(tmp_path, {
        "edge": fault("score >= 50", "score > 50", "check_edge.py"),
        "word": fault('return "pass"', 'return "ok"', "check_top.py"),
        "other-word": fault('return "fail"', 'return "no"', "check_edge.py")})
    out = tmp_path / "r.jsonl"
    assert mutate.main(args + ["--out", str(out)]) == 0
    assert ran.read_text().split() == ["check_edge.py", "check_top.py",
                                       "check_edge.py", "check_top.py", "check_edge.py"]
    assert [json.loads(x)["verdict"] for x in out.read_text().splitlines()] == ["red"] * 3
    said = capsys.readouterr().out.splitlines()
    assert next(ln for ln in said if ln.startswith("RED edge")).endswith(": FAIL the edge")
    assert (root / "lib.py").read_text() == LIB


def test_mutate_refuses_a_bad_mutation_by_name_and_tries_the_others(tmp_path, capsys):
    root, args = with_checks(tmp_path, {
        "twice": fault("return", "x", "check_edge.py"),
        "absent": fault("not in the file", "x", "check_edge.py"),
        "no-new": {"file": "lib.py", "old": "score >= 50"},
        "outside": {"file": "../faults.json", "old": "twice", "new": "x"},
        "no-tests": {"file": "lib.py", "old": "score >= 50", "new": "score > 50"},
        "good": fault("score >= 50", "score > 50", "check_edge.py")})
    assert mutate.main(args) == 2, "everything tried was caught, so the refusals decide"
    out = capsys.readouterr().out
    assert "REFUSED twice: lib.py has its old text 2 times, not once" in out
    assert "REFUSED absent: lib.py has its old text 0 times, not once" in out
    assert "REFUSED no-new: it has no 'new' that is text" in out
    assert "REFUSED outside: ../faults.json is not a file inside the worktree" in out
    assert "REFUSED no-tests: the command has {tests} and it names none" in out
    assert "RED good" in out and "1 of 6 mutation(s) were caught, 0 stayed green, 0 crashed, 5 refused" in out


def test_mutate_a_mutation_that_stays_green_outranks_a_refused_one(tmp_path, capsys):
    root, args = with_checks(tmp_path, {
        "unseen": fault("score >= 50", "score > 50", "check_top.py"),
        "absent": fault("not in the file", "x", "check_top.py")})
    assert mutate.main(args) == 1
    assert "STAYED GREEN unseen" in capsys.readouterr().out


def test_mutate_a_run_that_crashed_is_not_a_catch(tmp_path, capsys):
    faults = {"typo": fault("score >= 50", "score >= undefined_name", "check_edge.py"),
              "assertion": fault('return "pass"', 'return "ok"', "check_top.py")}
    root, args = with_checks(tmp_path, faults)
    assert mutate.main(args) == 1
    out = capsys.readouterr().out
    assert "CRASHED typo" in out and "NameError" in out
    assert "RED assertion" in out, "an assertion is a check that failed"
    assert mutate.main(args + ["--failed", "^FAIL", "--only", "assertion"]) == 1
    assert "CRASHED assertion" in capsys.readouterr().out, "with a pattern, only its line is a check"


def test_crash_reason():
    trace = 'Traceback (most recent call last):\n  File "t.py", line 1, in <module>\n    x\n{}\n'
    assert mutate.crash_reason("") is None
    assert mutate.crash_reason(trace.format("NameError: no x")) == "NameError: no x"
    assert mutate.crash_reason(trace.format("AssertionError: 1 != 2")) is None
    assert mutate.crash_reason("FAIL one check\n" + trace.format("KeyError: 'a'")) is None
    assert mutate.crash_reason('  File "t.py", line 1\nSyntaxError: bad') == "SyntaxError: bad"
    assert mutate.crash_reason("quiet", re.compile("not ok")) == "no line shows a failed check"
    assert mutate.crash_reason("not ok 3", re.compile("not ok")) is None


def test_command_for_puts_the_tests_where_the_command_says():
    m = {"tests": ["a.py", "b c.py"]}
    assert mutate.command_for(m, ["t", "{copy}/{tests}"]) == ["t", "{copy}/a.py", "{copy}/b c.py"]
    assert mutate.command_for(m, ["bash", "-c", "cd {copy} && t {tests}"])[2] == "cd {copy} && t a.py 'b c.py'"
    assert mutate.command_for({"run": "t {copy}"}, None) == ["t", "{copy}"]
    for bad, run in ((m, ["t", "{copy}"]), ({}, ["t", "{copy}", "{tests}"]), ({}, None),
                     ({"run": "t"}, None), ({"run": "cd {copy} && t"}, None)):
        with pytest.raises(ValueError):
            mutate.command_for(bad, run)


# caught, the run itself broke, stayed green
@pytest.mark.parametrize("wrong, code", [("1", 0), ("3", 2), ("0", 1)])
def test_mutate_removes_its_copy_however_the_run_ends(tmp_path, monkeypatch, wrong, code):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    root = project(tmp_path, "True")
    (root / "check.py").write_text(
        "import sys\nsys.path.insert(0, sys.argv[1])\nimport lib\n"
        f"raise SystemExit(0 if lib.grade(50) == 'pass' else {wrong})\n")
    listed = tmp_path / "faults.json"
    listed.write_text(json.dumps({"edge": {"file": "lib.py", "old": ">= 50", "new": "> 50"}}))
    run = f"{sys.executable} {{copy}}/check.py {{copy}}"
    assert mutate.main([str(root), "--run", run, "--mutations", str(listed),
                        "--out", str(tmp_path / "r.jsonl")]) == code
    assert list(scratch.iterdir()) == []
    assert mutate.main([str(root), "--run", "false {copy}", "--mutations", str(listed)]) == 2
    assert list(scratch.glob("*/wt")) == [], "a baseline that fails leaves no copy either"


def test_mutate_stopped_by_term_removes_its_copy_and_ends_what_it_started(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    root = project(tmp_path, "True")
    started, release = tmp_path / "pid", tmp_path / "release"
    waits = "import os, sys, time\nwhile not os.path.exists(sys.argv[1]):\n    time.sleep(0.05)"
    (root / "slow.py").write_text(
        "import subprocess, sys\nsys.path.insert(0, sys.argv[1])\nimport lib\n"
        "if lib.grade(50) != 'pass':\n"
        f"    child = subprocess.Popen([sys.executable, '-c', {waits!r}, sys.argv[3]])\n"
        "    open(sys.argv[2], 'w').write(str(child.pid))\n"
        "    child.wait()\n")
    listed = tmp_path / "faults.json"
    listed.write_text(json.dumps({"edge": {"file": "lib.py", "old": ">= 50", "new": "> 50"}}))
    env = dict(os.environ, TMPDIR=str(scratch), PYTHONPATH=str(Path(mutate.__file__).parents[1]))
    proc = subprocess.Popen([sys.executable, "-m", "claude_ops.mutate", str(root), "--run",
                             f"{sys.executable} {{copy}}/slow.py {{copy}} {started} {release}",
                             "--mutations", str(listed)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        waiting.until(lambda: (started.exists() and started.read_text()) or proc.poll() is not None, most=60)
        grandchild = int(started.read_text())
        assert list(scratch.glob("*/wt")), "the copy exists while the run goes on"
        proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=30)
    finally:
        proc.kill()
    assert proc.returncode == 128 + signal.SIGTERM, err
    assert "STOPPED by signal" in err
    assert list(scratch.glob("*/wt")) == []
    def gone():
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return True
        return False
    if not waiting.until(gone, most=30):
        release.touch()  # let it end by itself
        raise AssertionError("what the command started was left running")


PLAN = """# Plan

- [ ] **Step 1: Write the module** (Write `{dir}/m.py`)

```python
X = 1
```

- [ ] **Step 2: Change it** (Edit on `{dir}/m.py`)

```python
X = 1
```

```python
X = 2
```
"""


def test_plan_apply_writes_then_edits_and_refuses_a_missing_old_text(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text(PLAN.format(dir=tmp_path))
    assert cli.main(["plan-apply", str(plan), "Step 1", "Step 2"]) == 0
    assert (tmp_path / "m.py").read_text() == "X = 2\n"
    assert plan_apply.main([str(plan), "Step 2"]) == 1
    assert "0 times" in capsys.readouterr().err
    assert plan_apply.main([str(plan), "--steps"]) == 0
