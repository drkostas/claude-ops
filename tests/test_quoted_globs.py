"""The quoted-globs hook: a pattern flag carrying a bare glob is refused, and a quoted one, an
escaped one, a plain shell glob and an unrelated program all go through."""
import io
import json

import pytest

from claude_ops.hooks import quoted_globs as qg


def why(command, argv=None):
    return qg.check({"tool_name": "Bash", "tool_input": {"command": command}}, argv or [])


REFUSED = [
    ("grep -rn foo --include=*.py .", "--include"),
    ("grep -rn foo --include=*.py", "--include"),
    ("rg foo --glob=*.rs", "--glob"),
    ("find . -name *.log -delete", "-name"),
    ("find . -iname *.TXT", "-iname"),
    ("fd --glob=*.md", "--glob"),
    ("grep -rn x --exclude-dir=node_* .", "--exclude-dir"),
    ("cd /tmp && grep -rn foo --include=*.py .", "--include"),
    ("ls | grep -rn foo --include=*.py", "--include"),
    ("/usr/bin/find . -name *.py", "-name"),
    ("env FOO=1 grep -rn x --include=*.c .", "--include"),
]

ALLOWED = [
    "grep -rn foo --include='*.py' .",            # single-quoted, the right form
    'grep -rn foo --include="*.py" .',            # double-quoted
    "grep -rn foo --include=\\*.py .",            # escaped
    "find . -name '*.log'",                       # quoted, find's own flag
    "ls *.py",                                    # a plain shell glob, which is the point
    "echo *.py",
    "rm -f /tmp/build/*.log",                     # expansion wanted, no pattern flag
    "grep -rn foo --include=setup.py .",          # a flag, but no glob character
    "find . -name README.md",
    "somesearch --match=*.py",                    # a program the table does not name
    "git log --oneline -- '*.py'",                # git, not in the table
    "grep -rn '*' .",                             # the pattern itself, not a flag's value
]


@pytest.mark.parametrize("command,flag", REFUSED)
def test_refuses_a_bare_glob_bound_to_a_pattern_flag(command, flag):
    got = why(command)
    assert got, f"should refuse: {command}"
    assert flag in got
    assert "'" in got, "the refusal shows the quoted form to use"


@pytest.mark.parametrize("command", ALLOWED)
def test_allows_everything_else(command):
    assert why(command) is None, f"should allow: {command}"


def test_both_outcomes_occur():
    """The suite's own validity: the instrument can answer either way, so neither list is vacuous."""
    assert any(why(c) for c, _ in REFUSED)
    assert all(why(c) is None for c in ALLOWED)


def test_only_bash_is_read():
    assert qg.check({"tool_name": "Edit", "tool_input": {"command": "find . -name *.py"}}) is None
    assert qg.check({"tool_name": "Bash", "tool_input": {}}) is None
    assert qg.check({}) is None


def test_a_config_adds_a_program(tmp_path):
    path = tmp_path / "quoted-globs.json"
    path.write_text(json.dumps({"programs": {"somesearch": ["--match"]}}))
    argv = ["--config", str(path)]
    assert why("somesearch --match=*.py", argv), "the configured program is now read"
    assert why("grep -rn foo --include=*.py .", argv), "and the built-in table is kept"
    assert why("somesearch --match='*.py'", argv) is None


def test_a_missing_or_broken_config_still_works(tmp_path):
    bad = tmp_path / "nope.json"
    assert why("find . -name *.py", ["--config", str(bad)]), "a missing file falls back to the table"
    bad.write_text("{not json")
    assert why("find . -name *.py", ["--config", str(bad)]), "and so does an unreadable one"


def test_main_exits_2_with_the_package_signature(monkeypatch, capsys):
    payload = {"tool_name": "Bash", "tool_input": {"command": "find . -name *.py"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert qg.main([]) == 2
    assert capsys.readouterr().err.startswith("Blocked: ")


def test_main_exits_0_on_anything_unexpected(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json at all"))
    assert qg.main([]) == 0, "a broken hook must never stop work"


def test_the_program_is_read_past_wrappers_and_assignments():
    assert qg.program(["env", "FOO=1", "grep", "-rn"]) == "grep"
    assert qg.program(["FOO=1", "/usr/bin/find", "."]) == "find"
    assert qg.program(["sudo", "rg", "x"]) == "rg"
    assert qg.program([]) == ""
