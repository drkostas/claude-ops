"""The stale-status hook: a shell script that reads `$?` after a command substitution in the same command
is refused in a Write, an Edit, a MultiEdit and in text a Bash command writes into it, and everything
else goes through."""
import io
import json
import os
import shutil
import subprocess
import threading

import pytest

from claude_ops import cli
from claude_ops.hooks import chain
from claude_ops.hooks import stale_status as ss

# Each line prints "rc <n>" after `false`. The hook must refuse exactly the lines bash reads wrong
# (rc 0, the status of the substitution) and let through the ones it reads right (rc 1).
WRONG = [
    'echo "$(true) rc $?"',
    'echo "`true` rc $?"',
    'echo "rc $(( $(true; echo 0) + $? ))"',
    'x=$(true)$?; echo "rc $x"',
    'cat <<EOF\n$(true)\nrc $?\nEOF',
    # later words of the same simple command, which bash expands from left to right
    'echo $(true) rc $?',
    'echo "$(true)" "rc $?"',
    'printf "%s rc %s\\n" "$(true)" "$?"',
    'a=$(true) b=$?; echo "rc $b"',
    'f() { local a=$(true) b=$?; echo "rc $b"; }; f',
    'echo $(true) \\\nrc $?',
    # a here-document's body is expanded after the words of the command that opened it
    'cat $(echo /dev/null) - <<EOF\nrc $?\nEOF',
]
RIGHT = [
    'rc=$?; echo "$(true) rc $rc"',
    'echo "rc $?"',
    'echo "rc $? $(true)"',
    'echo "rc $(( $? + 0 ))"',
    'echo "rc $(echo $?)"',
    'echo rc $? $(true)',
    'echo rc $? `true`',
    'echo "rc $(echo $?)" $(true)',
    'rc=$?; echo $(true) rc $rc',
    'cat <<EOF; true $(true)\nrc $?\nEOF',
]
# Text, not a read of the status: nothing to run, nothing to refuse.
TEXT = [
    "echo '$(date) rc $?'",
    'echo "\\$(date) rc \\$?"',
    '# echo "$(date) rc $?"',
    "cat <<'EOF'\n$(date)\nrc $?\nEOF",
    'cat <<"EOF"\n$(date) rc $?\nEOF',
    '(( x << 2 ))\necho "$(date)"\necho "rc $?"',
    'out=$(cmd) || rc=$?\nif [ $? -ne 0 ]; then echo failed; fi',
    'echo $(date) && echo "rc $?"',
    '[ -n "$(date)" ]; echo $?',
    'for f in $(ls); do echo $?; done',
]


def write(path, content):
    return {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}, "cwd": "/"}


def bash(command, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("line,expected", [(w, "rc 0") for w in WRONG] + [(r, "rc 1") for r in RIGHT])
def test_bash_reads_the_status_as_the_hook_says(line, expected):
    out = subprocess.run(["bash", "-c", f"false; {line}"], capture_output=True, text=True).stdout
    assert out.strip().splitlines()[-1] == expected
    assert bool(ss.stale_lines(line)) == (expected == "rc 0")


@pytest.mark.parametrize("text", TEXT)
def test_quotes_escapes_comments_and_other_statements_go_through(text):
    assert ss.stale_lines(text) == []


def test_text_with_no_status_read_is_not_scanned(monkeypatch):
    def no_scan(*a, **k):
        raise AssertionError("scanned")
    monkeypatch.setattr(ss.Scanner, "script", no_scan)
    assert ss.stale_lines('echo "$(date) done"\n') == []
    assert ss.new_hits('echo "$(date) $?"\n', 'echo "$(date) done"\n') == []
    with pytest.raises(AssertionError):
        ss.stale_lines('echo "$(date) $?"')


def test_an_edit_that_puts_a_substitution_before_an_old_status_read_is_refused(tmp_path):
    script = tmp_path / "job.sh"
    script.write_text('run_job\necho "rc $?"\n')
    edit = {"tool_name": "Edit", "cwd": "/", "tool_input": {
        "file_path": str(script), "old_string": 'echo "rc', "new_string": 'echo "$(date) rc'}}
    assert ss.check(edit).startswith("line 2 of ")


def test_a_finding_names_the_line_it_is_on():
    script = "#!/bin/bash\nrun_job\ncat <<EOF\nstarted $(date)\nended with $?\nEOF\nother\n"
    assert ss.stale_lines(script) == [(5, "ended with $?")]
    assert ss.stale_lines('a\nb "`date`\n$?"') == [(3, '$?"')]


def test_a_write_of_a_shell_script_is_refused_and_the_reason_gives_the_fix(tmp_path):
    why = ss.check(write(tmp_path / "job.sh", 'run_job\necho "$(date +%H:%M) job rc $?"\n'))
    assert why and why.startswith("line 2 of ") and "cmd; rc=$?" in why
    two = ss.check(write(tmp_path / "job.sh", 'echo "$(date) $?"\necho "`date` $?"\n'))
    assert "(and 1 more)" in two


def test_a_file_is_a_shell_script_by_its_name_or_its_first_line(tmp_path):
    bad = 'echo "$(date) rc $?"\n'
    for first in ("#!/bin/sh\n", "#!/bin/bash -e\n", "#!/usr/bin/env bash\n", "#! /usr/bin/env -S bash -eu\n"):
        assert ss.check(write(tmp_path / "job", first + bad)), first
    for first in ("#!/usr/bin/env python3\n", "#!/bin/zshell\n", ""):
        assert ss.check(write(tmp_path / "job", first + bad)) is None, first
    assert ss.check(write(tmp_path / "notes.md", bad)) is None
    assert ss.check(write(tmp_path / "job.py", bad)) is None


def test_an_edit_is_refused_only_for_a_line_the_file_did_not_have(tmp_path):
    script = tmp_path / "job.sh"
    script.write_text('run_job\necho "$(date) rc $?"\necho done\n')
    edit = {"tool_name": "Edit", "cwd": "/", "tool_input": {
        "file_path": str(script), "old_string": "echo done", "new_string": "echo finished"}}
    assert ss.check(edit) is None
    edit["tool_input"]["new_string"] = 'echo "finished at `date`, rc $?"'
    assert ss.check(edit).startswith("line 3 of ")
    multi = {"tool_name": "MultiEdit", "cwd": "/", "tool_input": {"file_path": str(script), "edits": [
        {"old_string": "run_job", "new_string": "run_job --all"},
        {"old_string": "echo done", "new_string": 'echo "$(date) done $?"'}]}}
    assert ss.check(multi).startswith("line 3 of ")


def test_an_edit_of_a_script_named_by_its_first_line_is_read_too(tmp_path):
    script = tmp_path / "job"
    script.write_text("#!/usr/bin/env bash\nrun_job\n")
    edit = {"tool_name": "Edit", "cwd": "/", "tool_input": {
        "file_path": str(script), "old_string": "run_job", "new_string": 'run_job; echo "$(date) $?"'}}
    assert ss.check(edit)
    other = tmp_path / "notes.txt"
    other.write_text("run_job\n")
    edit["tool_input"]["file_path"] = str(other)
    assert ss.check(edit) is None


def test_an_edit_whose_old_text_is_missing_is_judged_by_its_new_text(tmp_path):
    edit = {"tool_name": "Edit", "cwd": "/", "tool_input": {
        "file_path": str(tmp_path / "gone.sh"), "old_string": "x", "new_string": 'echo "$(date) $?"'}}
    assert ss.check(edit)


def test_text_a_bash_command_writes_into_a_script_and_its_own_line_are_refused(tmp_path):
    assert ss.check(bash("cat > job.sh <<'EOF'\nrun_job\necho \"$(date) rc $?\"\nEOF", tmp_path)).startswith("line 2 of ")
    assert ss.check(bash("cat > job <<'EOF'\n#!/bin/bash\necho \"`date` $?\"\nEOF", tmp_path)).startswith("line 2 of ")
    assert ss.check(bash("echo 'echo \"$(date) $?\"' >> job.sh", tmp_path)).startswith("line 1 of ")
    assert ss.check(bash("sed -i '' 's/rc=$rc/echo \"$(date) rc $?\"/' job.sh", tmp_path)).startswith("line 1 of ")
    assert ss.check(bash("sed -i '' 's/echo \"$(date) rc $?\"/rc=$rc/' job.sh", tmp_path)) is None
    assert ss.check(bash("cat > notes.txt <<'EOF'\necho \"$(date) rc $?\"\nEOF", tmp_path)) is None
    own = ss.check(bash('run_job; echo "$(date) rc $?"', tmp_path))
    assert own and own.startswith("this command reads $? after a command substitution") and "run_job" not in own


def test_other_tools_and_broken_input_go_through(tmp_path):
    assert ss.check({}) is None
    assert ss.check({"tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "x.sh")}}) is None
    assert ss.check({"tool_name": "Write", "tool_input": {}}) is None


def test_main_says_blocked_with_the_fix(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(write(tmp_path / "job.sh", 'echo "$(date) $?"'))))
    assert ss.main([]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Blocked: line 1 of ") and "cmd; rc=$?" in err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(write(tmp_path / "job.sh", "rc=$?"))))
    assert ss.main([]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert ss.main([]) == 0


def test_the_cli_and_the_chain_offer_the_hook(tmp_path, monkeypatch):
    assert any(h.get("matcher") == "Bash|Write|Edit|MultiEdit"
               and h["hooks"][0]["command"] == "claude-ops hook stale-status" for h in cli.HOOKS["PreToolUse"])
    call = json.dumps(write(tmp_path / "job.sh", 'echo "$(date) $?"'))
    monkeypatch.setattr("sys.stdin", io.StringIO(call))
    assert cli.main(["hook", "stale-status"]) == 2
    rc, out, err = chain.run_module("claude_ops.hooks.stale_status", [], call)
    assert rc == 2 and err.startswith("Blocked:") and out == ""
    rc, out, err = chain.run_module("claude_ops.hooks.stale_status", [], json.dumps(write(tmp_path / "job.sh", "rc=$?")))
    assert rc == 0 and err == ""


# --- a background command that hides a gate's exit ------------------------------------------------
# Each command runs with a stand-in `gh` that fails, as a red check would, except for pull request 8,
# whose checks pass. The hook refuses exactly the commands the shell then reports as a success (HIDDEN),
# and lets through the ones whose exit still carries the failure (REPORTED).
HIDDEN = [
    'gh pr checks 7 --watch; echo "rc=$?" >> log',
    'gh pr checks 7 --watch --fail-fast >/dev/null; echo "checks exit $?"',
    'gh pr checks 7 --watch 2>&1 | tail -3',
    'cd . && gh run watch 9 --exit-status | tail -1',
    'gh pr checks 7 --watch || echo "the checks failed"',
    'gh pr checks 7 --watch && echo green || echo red',
    'gh pr checks 7 --watch; echo done; exit 0',
    'gh pr checks 7 --watch; echo done; exit $?',
    'gh pr checks 7 --watch\necho done',
    'set -e; gh pr checks 7 --watch && echo green; echo done',
    'if true; then gh pr checks 7 --watch; fi; echo done',
    # a variable saved after another command holds that command's status, and an unset one exits with
    # the last command's
    'gh pr checks 7 --watch; echo x; rc=$?; exit $rc',
    'gh pr checks 7 --watch; echo "$(date)" >> log; exit $rc',
    # a loop gives the status of its last round, so a red pull request before a green one is lost
    'for p in 7 8; do gh pr checks $p --watch; done',
    'for p in 7 8; do gh pr checks $p --watch; rc=$?; done; exit $rc',
    "printf '7\\n8\\n' | while read p; do gh pr checks $p --watch; done",
    # several saved statuses, near misses: the last test reads only the green one, `||` lets the red one
    # through, a sum of only the green one, a test that inverts, and a list that is not the last thing run
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; [ $r2 -eq 0 ]',
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; [ $r1 -ne 0 ] || [ $r2 -eq 0 ]',
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; rc=$((r2 * 1)); exit $rc',
    'gh pr checks 7 --watch; r1=$?; [ $r1 -ne 0 ]',
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; [ $r1 -eq 0 ] && [ $r2 -eq 0 ]; echo done',
    # arithmetic that reads the red watch's status and still comes to 0: only a sum or an or carries it
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; rc=$((r1 * r2)); exit $rc',
    'gh pr checks 7 --watch; r1=$?; gh pr checks 7 --watch; r2=$?; rc=$((r1 - r2)); exit $rc',
    'gh pr checks 7 --watch; r1=$?; rc=$((r1 > 5)); exit $rc',
    'gh pr checks 7 --watch; r1=$?; rc=$((r1 && 0)); exit $rc',
]
REPORTED = [
    'gh pr checks 7 --watch',
    'cd . && gh pr checks 7 --watch',
    'echo start\ngh pr checks 7 --watch',
    'gh pr checks 7 --watch && echo merged',
    'gh pr checks 7 --watch; rc=$?; echo "rc=$rc" >> log; exit "$rc"',
    'gh pr checks 7 --watch; exit $?',
    'gh pr checks 7 --watch; rc=$?; exit ${rc:-1}',
    'set -o pipefail; gh pr checks 7 --watch 2>&1 | tail -3',
    'set -e; gh pr checks 7 --watch; echo green',
    'gh pr checks 7 --watch || exit 1; echo green',
    'for p in 7 8; do gh pr checks $p --watch || exit 1; done; echo all green',
    'if [ -n "x" ]; then gh pr checks 7 --watch; else echo none; fi',
    'gh pr checks 7 --watch; s=$?; echo "rc=$s" >> log; exit "$s"',
    'set -e; for p in 7 8; do gh pr checks $p --watch; done; echo all green',
    # several watches, each status saved straight after it and all of them read at the end
    'gh pr checks 8 --watch; r1=$?; gh pr checks 7 --watch; r2=$?; echo done; [ $r1 -eq 0 ] && [ $r2 -eq 0 ]',
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; [ "$r2" = 0 ] && [ 0 -eq "$r1" ]',
    'gh pr checks 7 --watch; r1=$?; gh pr checks 8 --watch; r2=$?; echo done; rc=$((r1 + r2)); exit $rc',
    'gh pr checks 8 --watch; a=$?; gh pr checks 7 --watch; b=$?; rc=$((a + b)); s=$rc; exit "$s"',
    'gh pr checks 7 --watch; rc=$?; echo done; test $rc -eq 0',
    'gh pr checks 8 --watch; r1=$?; gh pr checks 7 --watch; r2=$?; rc=$(( $r1 | $r2 )); exit $rc',
]
# The command tests the gate's status itself, so the hook leaves it to the command.
HANDLED = [
    'if gh pr checks 7 --watch; then echo green; else echo red; fi; echo done',
    'if cd . && gh pr checks 7 --watch; then echo green; fi',
    'until gh run watch 9 --exit-status; do break; done; echo done',
    '! gh pr checks 7 --watch; echo inverted',
]
# Not a gate: no --watch, no --exit-status, or another gh command.
NOT_GATES = ['gh run watch 9; echo done', 'gh pr checks 7; echo done', 'gh pr view 7 | tail -1']
SHELLS = [s for s in ("bash", "zsh") if shutil.which(s)]


def background(command, cwd="/"):
    return {"tool_name": "Bash", "tool_input": {"command": command, "run_in_background": True}, "cwd": str(cwd)}


@pytest.fixture
def failing_gh(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    gh = folder / "gh"
    gh.write_text("#!/bin/sh\ncase \" $* \" in *\" 8 \"*) echo 'tests  pass  1m'; exit 0;; esac\n"
                  "echo 'tests  fail  1m'\nexit 1\n")
    gh.chmod(0o755)
    return {"PATH": f"{folder}:/usr/bin:/bin", "HOME": str(tmp_path)}


@pytest.mark.skipif(not SHELLS, reason="needs bash or zsh")
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("command,hidden", [(c, True) for c in HIDDEN] + [(c, False) for c in REPORTED])
def test_the_hook_refuses_the_commands_the_shell_reports_as_green(command, hidden, shell, failing_gh, tmp_path):
    rc = subprocess.run([shell, "-c", command], cwd=tmp_path, env=failing_gh, capture_output=True).returncode
    assert (rc == 0) == hidden
    assert bool(ss.check(background(command, tmp_path))) == hidden


@pytest.mark.parametrize("command", HANDLED + NOT_GATES)
def test_a_tested_gate_and_other_commands_go_through(command):
    assert ss.check(background(command)) is None


def test_a_foreground_command_is_not_read():
    for command in HIDDEN:
        assert ss.check(bash(command, "/")) is None
        call = background(command)
        call["tool_input"]["run_in_background"] = False
        assert ss.check(call) is None


def test_a_gate_behind_a_wrapper_is_read():
    assert ss.check(background("timeout 600 gh pr checks 7 --watch; echo done"))
    assert ss.check(background("rtk gh pr checks 7 --watch | tail -3"))
    assert ss.check(background("env GH_PAGER= gh run watch 9 --exit-status\necho done"))


def test_the_reason_gives_the_fix_for_its_shape():
    pipe = ss.check(background("gh pr checks 7 --watch 2>&1 | tail -3"))
    assert "pipes gh pr checks into `tail -3`" in pipe and "set -o pipefail" in pipe
    later = ss.check(background('gh pr checks 7 --watch; echo "rc=$?" >> log'))
    assert "then runs `echo rc=$?`" in later and 'rc=$?; echo "rc=$rc" >> log; exit $rc' in later
    either = ss.check(background("gh run watch 9 --exit-status || echo failed"))
    assert "runs `|| echo failed` when gh run watch fails" in either
    loop = ss.check(background("for p in 7 8; do gh pr checks $p --watch; done"))
    assert "runs gh pr checks in a loop" in loop and "|| exit 1" in loop and "set -e" in loop


def test_a_status_is_saved_only_by_an_assignment_of_it():
    assert ss.saved_status(["rc=$?"]) == "rc"
    assert ss.saved_status(["local", "rc=$?"]) == "rc"
    assert ss.saved_status(["declare", "-i", "s=${?}"]) == "s"
    assert ss.saved_status(["rc=$?", "echo"]) is None
    assert ss.saved_status(["rc=0"]) is None
    assert ss.saved_status(["echo", "rc=$?"]) is None


def test_an_unreadable_command_goes_through():
    assert ss.check(background('gh pr checks 7 --watch; echo "unfinished')) is None
    assert ss.check({"tool_name": "Bash", "tool_input": {"run_in_background": True}}) is None


def test_main_refuses_a_hidden_background_gate(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(background('gh pr checks 7 --watch; echo "rc=$?"'))))
    assert ss.main([]) == 2
    assert capsys.readouterr().err.startswith("Blocked: this background command then runs")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(background("gh pr checks 7 --watch"))))
    assert ss.main([]) == 0


# ⭐⭐⭐ A STATUS READ AFTER A PIPE, IN A PLAIN TYPED COMMAND. `$?` is the exit status of the LAST program of
# a pipeline, so after `cmd | grep x` it is grep's and never cmd's. A grep that matches nothing exits 1 when
# cmd succeeded, and one that matches exits 0 when cmd failed, which reports success for a check that did
# not pass. The case that switched this on was a gate checked with a piped command whose status was read on
# the next line, where the check reported success for a command that had failed.
def _bash(command, background=False):
    one = {"command": command}
    if background:
        one["run_in_background"] = True
    return {"tool_name": "Bash", "tool_input": one}


PIPED_WRONG = [
    "make | tail\ndiff <(echo $?) b",                         # the first command of a <( ) reads the statement before
    "make | tail; diff <(sort a) <(echo $?; sort b)",
    "cat > steps.txt <<'E'\nls | wc -l\nrc=$?\nE\nbash steps.txt",      # a file the line itself hands to a shell
    "cat > steps.txt <<'E'\nls | wc -l\nrc=$?\nE\nchmod +x steps.txt; ./steps.txt",
    "cat > ~/bin/step <<'E'\nls | wc -l\nrc=$?\nE",           # a name that does not say what the file is for
    'cat > "$F.txt" <<\'E\'\nls | wc -l\nrc=$?\nE',
    "newprogram <<'E'\nls | wc -l\nrc=$?\nE",                 # a program that is not known here
    "cat > notes.txt <<E\nDon't wait: $(make | tail; echo $?)\nE",      # the shell runs it while it makes the text
    "git commit -F - <<E\n`make | tail; echo $?`\nE",
    "cat > notes.txt <<E\n$(echo ')'; make | tail; echo $?)\nE",       # a bracket in quotes ends nothing
    "cat > notes.txt <<E\n$(echo \")\"; make | tail; echo $?)\nE",
    "cat > notes.txt <<E\n$(echo \\); make | tail; echo $?)\nE",
    "cmd | grep -q ok\nrc=$?\necho $rc",                     # the next line, assigned
    "cmd | grep ok\nif [ $? -eq 0 ]; then echo yes; fi",     # the next line, tested
    'make check | tail -5; echo "rc $?"',                    # one line, after a semicolon, double quoted
    "cmd | grep ok\nexit $?",                                # passed straight to exit
    "curl -s https://example.org | jq .ok\nSTATUS=$?",       # assigned, upper case
    'ls | wc -l\nprintf "%d\\n" $?',                         # printf
    'tool check 1 --repo owner/name | grep -c "pass"\nrc=$?\n[ $rc -eq 0 ] && echo gate',
    'cmd | grep ok\nrc="$?"',                                # a quoted assignment
    "cmd | grep ok; rc=$?",                                  # a semicolon, then assigned
    "cmd | grep ok\nwhile [ $? -ne 0 ]; do sleep 1; done",   # a loop condition
    "cmd | grep ok\nreturn $?",                              # passed to return
]

# ⛔ EACH OF THESE MUST GO THROUGH. A status thrown away decides nothing, and refusing it would be noise:
# over a large corpus of real sessions the shapes that USE a piped status outnumber the ones that discard it
# by about fifty to one, so the discarding ones are the whole false-positive set and they stay silent.
#: beside the forms that go through, the near ones that must not
PIPED_WRONG += [
    "bash <<'E'\nmake | tail -1\nrc=$?\nE",                   # a here-document a shell runs
    "ssh host <<'E'\nmake | tail -1\nrc=$?\nE",
    "cat <<E | bash\nmake | tail -1\nrc=$?\nE",               # through a pipe into a shell
    "cat <<E | tr a b | sudo bash -s\nmake | tail -1\nrc=$?\nE",
    "tee run.sh <<'E'\nmake | tail -1\nrc=$?\nE",             # tee writes it into a script
    "cat <<'E' | sudo tee -a run.sh > /dev/null\nmake | tail -1\nrc=$?\nE",
    "cat > run.sh <<'E'\nmake | tail -1\nrc=$?\nE",           # one that is written into a script
    "cat > run <<'E'\n#!/bin/bash\nmake | tail -1\nrc=$?\nE",
    "cat > n.txt <<'E'\nhello\nE\nmake | tail -1; rc=$?",     # a pipeline after the text
    "diff <(sort a) <(sort b) | head -3; rc=$?",             # a pipe beside the <(...)
    "diff <(make | tail -1; echo $?) b",                     # a status read inside one
    "x=$(make | tail -1); rc=$?",                            # $(...) has the status of its last program
]

PIPED_RIGHT = [
    "make | tail\ndiff <(sort a; echo $?) b",                 # sort's own status
    "cat > notes.txt <<'E'\n$(make | tail; echo $?)\nE",      # a quoted delimiter: nothing in it runs
    "cat > notes.txt <<E\nmake | tail, then echo \\$? there\nE",
    "cat > notes.txt <<E\nWrite \\$(make | tail; echo $?) there\nE",
    "cat > steps.txt <<'E'\nls | wc -l\nrc=$?\nE\nwc -l steps.txt; bash other.txt",
    "make check\nrc=$?\necho $rc",                           # ⭐ the form the refusal recommends
    "cmd | grep ok\nsomething_else",                         # a pipe with no status read
    "cmd | grep ok; echo done",                              # a pipe and no $? at all
    "echo 'cmd | grep ok then rc=$?'",                       # the whole shape inside single quotes
    "cmd && other\nrc=$?",                                   # && is not a pipe
    "cmd || other\nrc=$?",                                   # || is not a pipe
    "cmd; rc=$?; other | grep ok",                           # the pipe comes after the read
    "cmd | grep ok\n# rc=$? is only a comment",              # a commented read
    "cmd | grep ok > /dev/null",                             # a redirection, no read
    "tool diff A B | wc -l",                                 # a plain piped count, which is correct
    "echo one | tr a b | tr b c",                            # a longer pipeline, no read
    "cat > notes.txt <<'E'\nls | wc -l\necho $?\nE",          # a here-document that is text for a file
    "tee notes.txt <<'E'\nls | wc -l\necho $?\nE",
    "cat <<'E' | wc -l\nls | wc -l\necho $?\nE\nbash run.sh",   # the shell stands in the next command, not in the pipe
    "python3 - <<'E'\nprint('a | b')\nrc = '$?'\nE\nls",       # and one that is text for a program
    "diff <(sort a | uniq) <(sort b | uniq); rc=$?",         # pipes inside <(...), so the status is diff's
    "comm -3 <(a | sort) <(b | sort)\nrc=$?",
]


@pytest.mark.parametrize("command", PIPED_WRONG)
def test_a_typed_command_that_reads_a_status_after_a_pipe_is_refused(command):
    why = ss.check(_bash(command))
    assert why is not None, command
    assert "LAST program of a pipeline" in why
    assert "rc=$?" in why, "the refusal has to say what to write instead"


@pytest.mark.parametrize("command", PIPED_RIGHT)
def test_a_typed_command_that_does_not_use_a_piped_status_goes_through(command):
    assert ss.check(_bash(command)) is None, command


def test_text_after_a_quoted_bracket_in_a_heredoc_is_not_a_piped_status():
    """The quoted '(' inside $(...) does not swallow the text after it into the substitution, so
    piped_status sees no pipeline; the unquoted here-document still expands $? after $(echo '('),
    which is caught by the substitution rule instead."""
    cmd = "cat > notes.txt <<E\n$(echo '(') is how make | tail; echo $? begins\nE"
    assert ss.piped_status(cmd) is None
    why = ss.check(_bash(cmd))
    assert why and "after a command substitution" in why and "LAST program of a pipeline" not in why


def test_the_advice_is_capture_before_the_pipe_and_not_pipestatus_alone():
    """⛔ ${PIPESTATUS[0]} is right in a bash script and reads EMPTY WITH NO ERROR in zsh, where the form is
    $pipestatus[1]. A reader cannot always tell which shell they are in, and a silently empty status is the
    same class of fault as the one being refused, so the advice is the one habit correct in both."""
    why = ss.check(_bash("cmd | grep ok\nrc=$?\necho $rc"))
    assert "before any pipe exists" in why
    assert "correct in bash and in zsh alike" in why


def test_a_background_call_is_still_judged_by_its_own_rule_and_not_this_one():
    why = ss.check(_bash("cmd | grep ok\nrc=$?", background=True)) or ""
    assert "LAST program of a pipeline" not in why


def test_the_refusal_names_the_shape_and_quotes_nothing_from_the_command():
    """⛔⛔ THE SAFETY PROPERTY, AND THE REASON THIS CHECK IS WORDED DIFFERENTLY FROM EVERY OTHER ONE HERE.
    This is the only check that reads a plain typed command, which makes it the single place most likely to
    meet a secret: a password piped into `sudo -S`, a token in a URL, a key in an environment assignment. A
    refusal is printed where a command is not, so quoting the line would publish exactly what the command
    was careful to keep out of its own output. The other checks quote the offending line because they read
    files somebody chose to write. The difference is the input, not the taste."""
    secret = "not-a-real-password-aaaa"
    why = ss.check(_bash(f"echo {secret} | sudo -S restart svc | grep ok\nrc=$?\necho \"$rc\""))
    assert why is not None, "a command carrying a secret is still refused"
    for token in (secret, "sudo", "restart", "svc"):
        assert token not in why, f"the refusal leaked {token!r} from the command"


def test_a_double_quoted_status_counts_and_a_single_quoted_one_does_not():
    """⛔ THE TWO QUOTES ARE NOT THE SAME, and a first version treated them alike and lost three true shapes.
    Single quotes stop expansion and syntax; double quotes stop syntax only, so `$?` inside them is expanded
    by the shell. The canonical form of this whole fault is double quoted."""
    assert ss.check(_bash('cmd | grep ok\necho "rc $?"')) is not None
    assert ss.check(_bash("cmd | grep ok\necho 'rc $?'")) is None


def test_a_semicolon_breaks_a_statement_and_not_a_pipeline():
    """In `make check | tail -5; echo "rc $?"` the `$?` after the semicolon is still the PIPELINE's status, so
    it is tail's and not make's: the fault on one line, with no newline anywhere."""
    assert ss.check(_bash('make check | tail -5; echo "rc $?"')) is not None
    assert ss.check(_bash('make check; echo "rc $?"')) is None, "no pipe, so nothing is wrong with it"


def test_masking_keeps_the_statement_structure():
    """_masked replaces quoted content IN PLACE, same length, so a quoted argument between the pipe and the
    read cannot hide either of them. A first version split the command at every quote and lost the pair."""
    assert len(ss._masked('a "b c" d')) == len('a "b c" d')
    assert ss.piped_status('cmd | grep -c "pass"\nrc=$?') is not None


def test_a_hidden_claude_ops_checks_wait_is_refused_like_gh_pr_checks():
    """claude-ops checks --wait ends with a code that says how the checks ended, so a background call
    that hides it is refused like gh pr checks --watch. Without --wait it reads once and is no gate."""
    assert (("claude-ops", "checks"), "--wait") in ss.GATES
    for command in ('claude-ops checks 7 --wait; echo "rc=$?" >> log',
                    'claude-ops checks 7 --wait 2>&1 | tail -3',
                    '/usr/local/bin/claude-ops checks 7 --wait || echo red',
                    '/usr/local/bin/gh pr checks 7 --watch; echo done'):
        assert ss.check(background(command)), command
    for command in ('claude-ops checks 7 --wait',
                    'claude-ops checks 7 --wait; rc=$?; echo "rc=$rc" >> log; exit "$rc"',
                    'claude-ops checks 7; echo done',
                    'claude-ops merge 7; echo done'):
        assert ss.check(background(command)) is None, command


def test_a_named_pipe_is_not_opened(tmp_path):
    """Opening one waits for whoever writes to it, so the hook would use up its whole time."""
    os.mkfifo(tmp_path / "pipe.txt")
    found = []
    reader = threading.Thread(target=lambda: found.append(ss.piped_status(f"tee {tmp_path}/pipe.txt <<'E'\nmake | tail -1\nrc=$?\nE")), daemon=True)
    reader.start()
    reader.join(5)
    assert found == [None]


# --- a substitution followed by $? in a foreground command line -----------------------------------

@pytest.mark.parametrize("command", [
    'git merge-base --is-ancestor A HEAD; echo "head $(git rev-parse HEAD): rc=$?"',
    'cmd; echo "head $(other): rc=$?"',
    "bash <<'E'\ncmd; echo \"head $(other): rc=$?\"\nE",
    "ssh host <<'E'\ncmd; echo \"head $(other): rc=$?\"\nE",
    *WRONG,
])
def test_a_foreground_command_with_a_substitution_before_status_is_refused(command):
    why = ss.check(_bash(command))
    assert why is not None, command
    assert why.startswith("this command reads $? after a command substitution")
    assert "cmd; rc=$?" in why


@pytest.mark.parametrize("command", [
    'cmd; rc=$?; echo "rc=$rc"',
    'git merge-base --is-ancestor A HEAD; rc=$?; echo "head $(git rev-parse HEAD): rc=$rc"',
    "cat > notes.txt <<'E'\ncmd; echo \"$(other) rc=$?\"\nE",
    "python3 - <<'E'\nprint('$(other) $?')\nE",
    "git commit -F - <<'E'\nFix echo \"$(other) rc=$?\"\nE",
    *RIGHT,
    *TEXT,
])
def test_a_foreground_command_without_a_substitution_before_status_goes_through(command):
    assert ss.check(_bash(command)) is None, command


def test_the_foreground_substitution_refusal_quotes_nothing_from_the_command():
    secret = "not-a-real-secret-bbbb"
    why = ss.check(_bash(f'API_TOKEN={secret} deploy_svc; echo "head $(rev_helper): rc=$?"'))
    assert why is not None and "cmd; rc=$?" in why
    for token in (secret, "API_TOKEN", "deploy_svc", "rev_helper", "head"):
        assert token not in why, f"the refusal leaked {token!r} from the command"


def test_a_background_call_is_not_judged_by_the_foreground_substitution_rule():
    assert ss.check(_bash('cmd; echo "head $(other): rc=$?"', background=True)) is None


def test_main_refuses_a_foreground_substitution_status_read(monkeypatch, capsys):
    bad = _bash('git merge-base --is-ancestor A HEAD; echo "head $(git rev-parse HEAD): rc=$?"')
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bad)))
    assert ss.main([]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Blocked: this command reads $? after a command substitution")
    assert "cmd; rc=$?" in err
    assert "merge-base" not in err and "rev-parse" not in err
    good = _bash('cmd; rc=$?; echo "rc=$rc"')
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(good)))
    assert ss.main([]) == 0
    assert capsys.readouterr().err == ""
