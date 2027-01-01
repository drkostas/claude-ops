import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_ops.stand_in_scan import added_keywords, scan

SRC = str(Path(__file__).resolve().parents[1] / "src")
OLD = "from pkg import build\n\ndef go():\n    build.build(1, git=2)\n"
NEW = "from pkg import build\n\ndef go():\n    build.build(1, git=2, runtime=3)\n"
TEST = "from pkg import a\nrun(build=lambda c: 0)\n"
RUN = "import subprocess\n\ndef go():\n    subprocess.run([], env=1)\n"


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.org",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                   check=True, capture_output=True, timeout=30)


def write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def repo(root, test, old=OLD, new=NEW):
    git(root, "init", "-q", "-b", "main")
    write(root, {"pkg/a.py": old, "pkg/build.py": "", "tests/x_test.py": test})
    git(root, "add", "pkg", "tests")
    git(root, "commit", "-q", "-m", "base")
    write(root, {"pkg/a.py": new})
    return root


def found(root):
    return [f.line for f in scan(root, "main")]


def test_a_def_passed_as_a_keyword_argument_is_found(tmp_path):
    repo(tmp_path, "from pkg import a\ndef test_a():\n    def fake(c, git): pass\n    a.go(build=fake)\n",
         old="def go(build):\n    build(1, git=2)\n", new="def go(build):\n    build(1, git=2, runtime=3)\n")
    assert [str(f) for f in scan(tmp_path, "main")] == [
        'tests/x_test.py:4 the stand-in fake of build takes no "runtime", which pkg/a.py:2 now passes']


def test_every_way_of_setting_a_stand_in(tmp_path):
    repo(tmp_path, "from pkg import a, build\n"
                   "build.build = lambda c, git: 0\n"
                   "setattr(build, 'build', lambda c: 0)\n"
                   "monkeypatch.setattr(build, 'build', lambda c: 0)\n"
                   "build.build = stand_in(build.build, lambda c: 0)\n"
                   "build.build = lambda runtime, /: 0\n"
                   "build.other, build.build = 1, lambda c: 0\n"
                   "build.build = Mock()\n"
                   "@wraps(real)\ndef fake(c): pass\nbuild.build = fake\n")
    assert [(f.line, f.stand_in) for f in scan(tmp_path, "main")] == [(n, "lambda") for n in range(2, 8)]


def test_a_fake_that_takes_the_keyword_passes(tmp_path):
    repo(tmp_path, TEST + "run(build=lambda c, **kw: 0)\nrun(build=lambda c, *, runtime: 0)\n"
                          "run(build=lambda c, runtime=None: 0)\n")
    assert found(tmp_path) == [2]


def test_a_name_stands_for_the_nearest_def_that_it_can_see(tmp_path):
    repo(tmp_path, "from pkg import a\n"
                   "def test_a():\n    def fake(c, **kw): pass\n    run(build=fake)\n"
                   "def test_b():\n    def fake(c): pass\n    run(build=fake)\n    fake = Mock()\n    run(build=fake)\n"
                   "def helper(fake):\n    run(build=fake)\n"
                   "class C:\n    def fake(self): pass\nrun(build=fake)\n"
                   "def other(c): pass\ndef helper2(other):\n    run(build=other)\n")
    assert found(tmp_path) == [7]


def test_only_a_keyword_passed_more_often_counts(tmp_path):
    repo(tmp_path, TEST, old=NEW, new=NEW + "\nx = 1\n")
    assert added_keywords(tmp_path, "main") == []
    write(tmp_path, {"pkg/a.py": NEW + "\nbuild.build(2, runtime=4)\n"})
    assert [(a.keyword, a.line) for a in added_keywords(tmp_path, "main")] == [("runtime", 4)]


def test_an_untracked_file_counts_and_a_test_file_does_not(tmp_path):
    repo(tmp_path, TEST, new=OLD)
    new = "from pkg.build import build\nbuild(other=1, **kw)\n"
    write(tmp_path, {"tests/helper.py": new, "pkg/b.py": new})
    assert [(a.path, a.keyword) for a in added_keywords(tmp_path, "main")] == [("pkg/b.py", "other")]


def test_a_renamed_file_is_compared_with_its_old_self(tmp_path):
    repo(tmp_path, TEST, new=OLD)
    git(tmp_path, "mv", "pkg/a.py", "pkg/b.py")
    assert added_keywords(tmp_path, "main") == []


def test_the_base_is_the_merge_base(tmp_path):
    repo(tmp_path, TEST, new=OLD)
    git(tmp_path, "checkout", "-q", "-b", "topic")
    git(tmp_path, "checkout", "-q", "main")
    write(tmp_path, {"pkg/a.py": NEW})
    git(tmp_path, "commit", "-q", "-am", "main moves on")
    git(tmp_path, "checkout", "-q", "topic")
    write(tmp_path, {"pkg/a.py": NEW})
    assert [f.keyword for f in scan(tmp_path, "main")] == ["runtime"]


def test_a_stand_in_for_another_module_is_not_reported(tmp_path):
    repo(tmp_path, "import other.thing as t\nfrom pkg import build as b\nimport types, pkg.a\n"
                   "t.build = lambda c: 0\nb.build = lambda c: 0\nunknown.build = lambda c: 0\n"
                   "t.go(build=lambda c: 0)\npkg.a.go(build=lambda c: 0)\n"
                   "types.SimpleNamespace(build=lambda c: 0)\n")
    assert found(tmp_path) == [5, 6, 9]
    write(tmp_path, {"pkg/a.py": "def go(build):\n    build(runtime=1)\n"})
    assert found(tmp_path) == [6, 8, 9]


def test_a_test_that_never_imports_the_module_of_the_call_is_not_reported(tmp_path):
    repo(tmp_path, "# a word in a comment\nrun(build=lambda c: 0)\n")
    assert found(tmp_path) == []
    for named in ("from pkg import (\n    build,\n    a)\n", "import_module('pkg.a')\n"):
        write(tmp_path, {"tests/x_test.py": named + "run(build=lambda c: 0)\n"})
        assert len(found(tmp_path)) == 1


def test_a_keyword_that_only_changes_its_module_or_was_there_is_not_reported(tmp_path):
    test = "from pkg import a, build, c\nbuild.build = lambda: 0\nc.build = lambda: 0\n"
    repo(tmp_path, test, old=NEW, new=NEW.replace("build.build", "c.build").replace("import build", "import c"))
    assert found(tmp_path) == []
    write(tmp_path, {"pkg/a.py": NEW + "    c.build(runtime=1)\n" + "from pkg import c\n"})
    assert found(tmp_path) == [3]


def test_a_bare_call_can_be_replaced_where_it_is_made_or_defined(tmp_path):
    repo(tmp_path, "from pkg import a, build, other\n"
                   "a.build = lambda: 0\nbuild.build = lambda: 0\nother.build = lambda: 0\n",
         new="from .build import build\nbuild(runtime=1)\n")
    assert found(tmp_path) == [2, 3]


@pytest.mark.parametrize("new", [RUN, RUN.replace("subprocess.run", "run").replace("import", "from", 1)
                                 .replace("subprocess\n", "subprocess import run\n", 1)])
def test_a_call_into_another_package_meets_only_a_fake_set_on_its_module(tmp_path, new):
    repo(tmp_path, "import subprocess\nfrom pkg import a\nrun(run=lambda c: 0)\nbox.run = lambda c: 0\n"
                   "a.subprocess.run = lambda c: 0\nsetattr(subprocess, 'run', lambda c: 0)\n"
                   "box.subprocess.run = lambda c: 0\n", new=new)
    write(tmp_path, {"pkg/subprocess.py": "x = 1\n"})  # a file of the same name changes nothing
    assert found(tmp_path) == [5, 6, 7]


def test_a_builtin_meets_only_a_fake_set_on_the_module(tmp_path):
    repo(tmp_path, "from pkg import a\na.go(open=lambda p: 0)\na.open = lambda p: 0\n",
         new="def go():\n    open('x', encoding='utf-8')\n")
    assert found(tmp_path) == [3]


@pytest.mark.parametrize("new, lines", [
    ("from subprocess import run\n\ndef go(run=run):\n    run([], env=1)\n", [2]),
    ("from vendor import run\nrun(env=1)\n", []),
    ("from .subprocess import run\nrun(env=1)\n", [2])])
def test_a_parameter_or_a_relative_import_is_ours_and_an_unknown_package_is_not(tmp_path, new, lines):
    repo(tmp_path, "from pkg import a\na.go(run=lambda c: 0)\n", new=new)
    assert found(tmp_path) == lines


def test_a_method_of_an_unknown_object_meets_a_fake_set_on_a_class_or_an_object(tmp_path):
    repo(tmp_path, "from pkg import a\nfrom pkg.a import Box\nBox.build = lambda self: 0\nbox.build = lambda: 0\n"
                   "a.build = lambda: 0\na.go(build=lambda: 0)\nrun(build=lambda: 0)\n",
         new="class Box:\n    def go(self):\n        self.build(runtime=1)\n")
    assert found(tmp_path) == [3, 4]


def test_a_function_inside_a_function_is_never_replaced(tmp_path):
    repo(tmp_path, TEST + "box.build = lambda c: 0\n",
         new="def go():\n    def build(runtime): pass\n    build(runtime=1)\n")
    assert found(tmp_path) == []


def test_a_test_file_that_sets_no_stand_in_of_the_name_is_not_parsed(tmp_path):
    repo(tmp_path, "from pkg import a\ndef (\n")
    write(tmp_path, {f"tests/x{n}_test.py": f"from pkg import a\n{use}\ndef (\n" for n, use in enumerate(
        ["a.build(1)", "assert a.build == 'build'", "build = 1", "x = f('build')", "x = f(a.b, 'build' 'er')"])})
    skipped = []
    assert (scan(tmp_path, "main", skipped=skipped), skipped) == ([], [])


def test_each_way_to_set_a_stand_in_is_found_however_it_is_written(tmp_path):
    fakes = [
        "other.build = lambda c: 0", "other . build \\\n = lambda c: 0",
        "(other.  # why\n build  # why\n ) = lambda c: 0",
        "other.build, a.b = lambda c: 0, 1", "a.b, other.build = 1, lambda c: 0", "(a.b, other.build) = 1, lambda c: 0",
        "a.run(  # why\n build  # why\n = lambda c: 0)", "a.run(1, build=lambda c: 0)",
        "other.\uff42uild = lambda c: 0",
        "setattr(other, 'build', lambda c: 0)", "setattr(other,  # why\n (u'build'), lambda c: 0)",
        "setattr(other, \"\"\"build\"\"\", lambda c: 0)", "setattr(other, 'bu' 'ild', lambda c: 0)",
        "setattr(other, '' 'bu'  # why\n r'ild', lambda c: 0)", "setattr(other, '\\x62uild', lambda c: 0)",
        "setattr(other, 'bu\\\nild', lambda c: 0)", "other.l\u00b7l = lambda c: 0", "other.\u00e9 = lambda c: 0"]
    calls = ("from pkg import m\nm.build(1{0})\nbuild(1{0})\nm.l\u00b7l(1{0})\nm.\u00e9(1{0})\n"
             "def build(c, runtime=1): pass\n")
    repo(tmp_path, "", old=calls.format(""), new=calls.format(", runtime=3"))
    for n, fake in enumerate(fakes):
        code = "latin-1" if "\u00e9" in fake else "utf-8"
        text = f"# coding: {code}\nfrom pkg import a, m as other\n{fake}\n"
        (tmp_path / f"tests/x{n}_test.py").write_text(text, encoding=code)
    hit = {f.test for f in scan(tmp_path, "main")}
    assert [fake for n, fake in enumerate(fakes) if f"tests/x{n}_test.py" not in hit] == []


def command(root, base, *more):
    return subprocess.run([sys.executable, "-m", "claude_ops.stand_in_scan", "--base", base, "--root", root, *more],
                          env={**os.environ, "PYTHONPATH": SRC}, capture_output=True, text=True,
                          timeout=60, check=False)


def test_exit_codes(tmp_path):
    (tmp_path / "r").mkdir()
    root = repo(tmp_path / "r", TEST)
    write(root, {"tests/y_test.py": "from pkg import a\na.build = (\n", "pkg/c.py": "def (\n"})
    out = command(root, "main")
    assert out.returncode == 1 and 'takes no "runtime"' in out.stdout
    assert "skipped 2 file(s) that do not parse: pkg/c.py, tests/y_test.py" in out.stderr
    write(root, {"pkg/a.py": OLD})
    assert (command(root, "main").returncode, command(root, "main").stdout) == (0, "")
    for bad in (command(root, "no-such-ref"), command(tmp_path, "main"), command(root, "main", "--tests", "no/*.py")):
        assert bad.returncode == 2 and "could not run" in bad.stderr
