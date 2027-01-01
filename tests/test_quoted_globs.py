"""The quoted-globs hook: a pattern flag carrying a bare glob is refused, and a quoted one, an
escaped one, a plain shell glob and an unrelated program all go through."""
import io
import json
import pathlib
import shutil
import subprocess

import pytest

from claude_ops.hooks import chain, quoted_globs as qg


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


def test_one_refusal_names_every_bare_pattern():
    said = why("find . -name *.py; grep -rn x --include=*.md .; find . -name '*.txt'")
    assert said.startswith("`-name *.py` and `--include=*.md` leave their patterns for the shell")
    assert said.endswith("Write -name '*.py' and --include='*.md'") and "txt" not in said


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


def _refusal_text() -> str:
    """The guard's own words for an unquoted pattern, through its real entry point."""
    return qg.check({"tool_name": "Bash",
                     "tool_input": {"command": "grep -rn x --include=*.c ."}}) or ""


def test_the_guard_can_still_refuse_an_unquoted_pattern():
    """Plant the positive before trusting either negative below."""
    said = _refusal_text()
    assert said and "--include" in said, f"the guard no longer refuses the known-bad: {said!r}"


def test_refusal_and_header_agree_on_the_failure_model():
    """The refusal text is documentation, and it is the copy nobody updates.

    A guard's message reaches a reader at the moment they are thinking about the mechanism, so
    when it disagrees with the module's own explanation the reader learns the wrong model under
    the best possible conditions. These two drifted once: the message said an unmatched pattern
    "refuses the entire line before anything runs", describing a LOUD failure, after the measured
    behaviour was found to be quieter and worse (one command stops, the shell carries on, and a
    command substitution yields empty so the line states a false answer). Asserting both copies
    together means the next correction cannot land in one alone.
    """
    header = pathlib.Path(qg.__file__).read_text().split('"""')[1]
    for text, where in ((header, "module header"), (_refusal_text(), "refusal message")):
        low = text.lower()
        assert "carries on" in low or "one command" in low, (
            f"the {where} no longer says the shell carries on past an unmatched pattern; if the "
            f"measured behaviour changed, change BOTH copies, because a reader meets the refusal "
            f"at the moment they are thinking about this and believes it"
        )
        assert "entire line" not in low and "whole line" not in low, (
            f"the {where} is back to the abort model (an unmatched pattern refusing the whole "
            f"line). That was measured false across six shell contexts, and it is the reassuring "
            f"direction: it tells a reader a mistake announces itself, when inside a loop or a "
            f"command substitution it does not"
        )


# --- a program behind another program ---------------------------------------------------------------

BARE, KEPT = "grep -rn x --include=*.py kernel/", "grep -rn x --include='*.py' kernel/"
IN_FRONT = ["rtk bypass ", "rtk proxy ", "nice ", "nice -n 10 ", "timeout 60 ", "timeout -k 5 60 ", "ls | xargs ", "ls | xargs -n 1 -P 4 ",
            "sudo -n ", "env -i A=1 ", "caffeinate -i ", "/usr/bin/time -p ", "time ", "nohup ", "stdbuf -oL ", "command ",
            "claude-ops detach --log /tmp/x.log -- ", "if true; then ", "timeout 60 rtk bypass "]


@pytest.mark.parametrize("front", IN_FRONT)
def test_a_program_that_only_starts_another_one_hides_nothing(front):
    end = "; fi" if front.startswith("if ") else ""
    assert "--include='*.py'" in why(front + BARE + end)
    assert why(front + KEPT + end) is None


def test_a_line_given_to_a_shell_is_read_as_that_shell_reads_it():
    assert why('bash -c "' + BARE + '"')
    assert why('bash -c "' + KEPT + '"') is None
    # the first shell expands nothing inside the quotes, and the second one runs no program with such a flag
    assert why("bash -c 'echo --include=*.py'") is None


@pytest.mark.parametrize("front", ["rtk bypass ", "timeout 60 ", "xargs ", ""])
def test_a_program_the_table_does_not_name_is_left_alone_behind_another_one_too(front):
    assert why(front + "somesearch --include=*.py kernel/") is None


@pytest.mark.parametrize("command", [
    "grep -rn x . '--include=*.ts' '--include=*.tsx'",
    "grep -rn x . '--include=*' '--exclude=*.test.py'",
    'grep -rn x . "--include=*.ts" "--include=*.tsx"',
])
def test_a_quoted_pattern_that_begins_like_another_one_is_quoted(command):
    assert why(command) is None
    assert why(command + "; grep -rn y . --include=*.md")


def test_a_bare_pattern_beside_a_quoted_flag_that_begins_like_it_is_seen():
    assert why("grep -rn x . --include=*.ts '--include=*.tsx'")


# --- --repair ---------------------------------------------------------------------------------------

REPAIRS = [
    ("grep -rn x --include=*.py src", "grep -rn x --include='*.py' src"),
    ("find . -name *.md", "find . -name '*.md'"),
    ("find . -name  *.py # was -name *.py", "find . -name  '*.py' # was -name *.py"),
    ("grep -rl x --include=*.py . | rsync -a --include=*.py --files-from=- . dst",
     "grep -rl x --include='*.py' . | rsync -a --include=*.py --files-from=- . dst"),
    ("grep -rn x -f --include=*.py .", "grep -rn x -f --include='*.py' ."),  # a file of that name either way
    ("echo $(date); grep -rn x --include=*.py .", "echo $(date); grep -rn x --include='*.py' ."),
    ("rg -n x -g *.md", "rg -n x -g '*.md'"),
    ("find . -name  *.py; echo -name *.py", "find . -name  '*.py'; echo -name *.py"),
    ("find . -name\t*.py; echo -name *.py", "find . -name\t'*.py'; echo -name *.py"),
    ("find . -name \\\n*.py; echo -name *.py", "find . -name \\\n'*.py'; echo -name *.py"),
    ('find . -name  *.py > "a -name *.py b"', 'find . -name  \'*.py\' > "a -name *.py b"'),
    ('echo "a -name *.py "; find . -name  *.py', 'echo "a -name *.py "; find . -name  \'*.py\''),
    ("find . -name *.py; echo -name *.py", "find . -name '*.py'; echo -name *.py"),
    ("grep -rn -A3 --include=*.py x .", "grep -rn -A3 --include='*.py' x ."),
    ("find . -name *.py; grep -rn x --include=*.md .", "find . -name '*.py'; grep -rn x --include='*.md' ."),
    ("grep -r a --include=*.py . && grep -r b --include=*.py .", "grep -r a --include='*.py' . && grep -r b --include='*.py' ."),
    ("ls *.py; grep -r x --include=*.py .", "ls *.py; grep -r x --include='*.py' ."),
    ("n=$(find . -name *.py)", "n=$(find . -name '*.py')"),
    ("timeout 60 grep -r x --include=*.py .", "timeout 60 grep -r x --include='*.py' ."),
    ("rtk bypass find . -name *.py", "rtk bypass find . -name '*.py'"),
    ("ls | xargs -n 1 grep x --include=*.py", "ls | xargs -n 1 grep x --include='*.py'"),
    ("find . -name [ab]?.txt|wc -l", "find . -name '[ab]?.txt'|wc -l"),
    ("grep -r --include=*.py x . >out 2>&1", "grep -r --include='*.py' x . >out 2>&1"),
]

NOT_REPAIRED = [
    "find . -name $P*.py",                                   # quotes would stop the variable
    "find . -name *.{js,ts}",                                # and the brace list
    "find ~ -path ~/*.py",
    "find . -name *(a|b)",                                   # or in brackets
    "grep -n -- --include *.py",                             # after `--` it is no flag
    "grep -n -e --include *.py",                             # it is the value of -e
    "rg -F -- -g *.md",
    "grep -r x --exclude *.log . ; tar --exclude=*.log -czf a.tgz .",   # `flag value` of grep may be a folder's file
    "grep -rl x --include *.py . | rsync -a --include=*.py --files-from=- . dst",
    "fd foo --glob src/*",                                   # fd's --glob takes no value
    "n=$(grep TODO x) \\\nmytool --include src/*.py",
    "n=$(grep TODO x) mytool 2>&1 --include src/*.py",
    'n=$(grep TODO x) mytool "a;b" --include src/*.py',
    "grep a\\|$(pick --include src/*.py )",
    "rg a\\|$(pick -g src/*.py )",
    'rg "a;"$(pick -g src/*.py )',
    "if (grep -q x f) mytool --include src/*.py",
    "if (rg -q x f) mytool -g src/*.py",
    "; ".join(["find . -name *.py"] * 51),
    "find . -exec echo -name *.py +",                        # echo's words
    "grep TODO $(pick --include src/*.py)",                  # pick's flag
    "grep TODO <(pick --include src/*.py)",
    "grep TODO `pick --include src/*.py`",
    "n=$(grep TODO x) rm --include *.py",                    # rm's flag
    "bash -c 'grep -r x --include=*.py .'",
    'bash -c "grep -r x --include=*.py ."',
    "find . -name *.py; bash -c 'grep -r x --include=*.py .'",
    "bash <<EOF\ngrep -r x --include=*.py .\nEOF",
]


@pytest.mark.parametrize("command,new", REPAIRS)
def test_repair_quotes_the_refused_values_and_nothing_else(command, new):
    assert why(command), "without --repair it is refused"
    assert qg.repaired(command, qg.flags([])) == new
    assert why(new) is None


@pytest.mark.parametrize("command", NOT_REPAIRED)
def test_repair_leaves_the_refusal_when_it_is_not_certain(command, monkeypatch, capsys):
    assert qg.repaired(command, qg.flags([])) is None
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert why(command), "a near miss that is not refused at all would prove nothing"
    assert qg.main(["--repair"]) == 2
    got = capsys.readouterr()
    assert got.out == "" and got.err == f"Blocked: {why(command)}\n"


def test_main_with_repair_answers_with_the_changed_input(monkeypatch, capsys):
    tool_input = {"command": "grep -rn x --include=*.py src", "description": "search", "timeout": 5}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": tool_input})))
    assert qg.main(["--repair"]) == 0
    got = capsys.readouterr()
    spec = json.loads(got.out)["hookSpecificOutput"]
    assert got.err == "" and set(spec) == {"hookEventName", "updatedInput", "additionalContext"}
    assert spec["updatedInput"] == {**tool_input, "command": "grep -rn x --include='*.py' src"}
    assert spec["additionalContext"] == "The hook put single quotes around *.py, which the shell would have expanded."


def test_repair_says_nothing_about_a_quoted_command(monkeypatch, capsys):
    payload = {"tool_name": "Bash", "tool_input": {"command": "find . -name '*.py'; ls *.py"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert qg.main(["--repair"]) == 0
    assert capsys.readouterr() == ("", "")


def test_a_later_step_of_the_chain_sees_the_repaired_command(tmp_path, monkeypatch):
    (tmp_path / "h_sees.py").write_text(
        "import json, sys\ndef main(argv=None):\n"
        "    print('Blocked: saw ' + json.load(sys.stdin)['tool_input']['command'], file=sys.stderr)\n    return 2\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_STATE", str(tmp_path / "state"))
    raw = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                      "tool_input": {"command": "find . -name *.py"}, "cwd": "/"})
    rc, _, err = chain.chain(raw, [{"module": "claude_ops.hooks.quoted_globs", "args": ["--repair"]}, {"module": "h_sees"}])
    assert rc == 2 and "saw find . -name '*.py'" in err


@pytest.mark.parametrize("command,args", [('find . -name *.py; bash -c "echo it\'s"', []),
                                          ("find . -name *.py", ["--config", "/nonexistent/x.json"])])
def test_a_repair_beside_a_fault_stays_a_refusal_in_the_chain(command, args, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_HOOK_CHAIN_STATE", str(tmp_path / "state"))
    raw = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"})
    rc, out, err = chain.chain(raw, [{"module": "claude_ops.hooks.quoted_globs", "args": [*args, "--repair"]}])
    assert rc == 2 and not out and err.startswith("Blocked:")


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_repaired_command_finds_the_same_with_and_without_matching_files(shell, tmp_path):
    if not shutil.which(shell):
        pytest.skip(f"no {shell}")
    new = qg.repaired("find . -name *.md", qg.flags([]))
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.md").write_text("")
    run = lambda: subprocess.run([shell, "-c", new], cwd=tmp_path, capture_output=True, text=True).stdout.split()
    assert run() == ["./sub/deep.md"]
    (tmp_path / "top.md").write_text("")
    assert sorted(run()) == ["./sub/deep.md", "./top.md"]


def test_a_repair_that_fails_leaves_the_refusal(monkeypatch, capsys):
    def broken(command, table):
        raise RuntimeError("planted")
    monkeypatch.setattr(qg, "repaired", broken)
    command = "find . -name *.py"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})))
    rc = qg.main(["--repair"])
    assert rc == 2 and not hasattr(rc, "why")
    assert capsys.readouterr() == ("", f"Blocked: {why(command)}\n")
