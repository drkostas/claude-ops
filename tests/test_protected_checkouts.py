"""The protected-checkouts hook: a production checkout is changed only by its deploy step."""
import io
import json
import os
import re
import subprocess
import sys

import pytest

from claude_ops.hooks import commandline, protected_checkouts as pc

PATTERNS = [re.compile(r"/worktrees/[^/]+-(live|next)(/|$)")]


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """A home folder with two protected checkouts and a session's own worktree in it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("app-live", "lib-next", "app-topic"):
        (tmp_path / "worktrees" / name).mkdir(parents=True)
    return tmp_path


def bash(command, cwd):
    return pc.check({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}, PATTERNS)


@pytest.mark.parametrize("command", [
    'L=~/worktrees/app-live; SHA=abc; git -C "$L" checkout "$SHA"',
    'export L=$HOME/worktrees/app-live\ngit -C "${L}" reset --hard',
    'W=~/worktrees; cd "$W/app-live" && git pull',
    'for x in a; do git -C ~/worktrees/app-live checkout x; done',
    '(cd ~/worktrees/lib-next && git merge y)',
    'git -C ~/worktrees/app-live checkout x',
    'cd ~/worktrees/app-live && git checkout x',
    'git --work-tree ~/worktrees/app-live checkout x',
    'git -C ~/worktrees/app-topic worktree remove ~/worktrees/app-live',
    'git -C ~/worktrees/app-live stash',
    "cat > ~/worktrees/app-live/x.py <<'EOF'\nprint(1)\nEOF",
    'echo hi >> ~/worktrees/lib-next/notes.txt',
    "sed -i '' 's/a/b/' ~/worktrees/app-live/x.py",
    "cd ~/worktrees/app-live && sed -i '/old/d' notes.txt",
    "perl -pi -e 's/a/b/' ~/worktrees/lib-next/x.py",
    # symbolic-ref with a second name writes the ref, and -d or --delete removes it
    'git -C ~/worktrees/app-live symbolic-ref HEAD refs/heads/other',
    'git -C ~/worktrees/app-live symbolic-ref -m why HEAD refs/heads/other',
    'git -C ~/worktrees/app-live symbolic-ref -d HEAD',
    'git -C ~/worktrees/app-live symbolic-ref --delete -q HEAD',
])
def test_a_change_to_a_protected_checkout_is_refused(home, command):
    assert bash(command, home), command


@pytest.mark.parametrize("command", [
    'L=~/worktrees/app-topic; git -C "$L" commit -m x',
    'L=~/worktrees/app-live; git -C "$L" log --oneline -3',
    'git -C ~/worktrees/app-live status && git -C ~/worktrees/app-live show HEAD:README.md',
    'git -C ~/worktrees/app-live fetch origin',
    'git -C ~/worktrees/app-live stash list',
    # symbolic-ref with one name only says where it points
    'git -C ~/worktrees/app-live symbolic-ref HEAD',
    'git -C ~/worktrees/app-live symbolic-ref -q --short HEAD',
    'git -C ~/worktrees/app-live worktree add ~/worktrees/app-x origin/main',
    'git -C "$UNKNOWN" checkout x',
    'cd ~/worktrees/app-topic && git checkout -b feat/x',
    # a here-document's body is data: a test file that names these commands is not one
    "cat > ~/worktrees/app-topic/t.py <<'EOF'\ngit -C ~/worktrees/app-live checkout x\nEOF",
    # sed without -i only prints, and reading a file there is fine
    "sed 's/a/b/' ~/worktrees/app-live/x.py > ~/worktrees/app-topic/x.py",
])
def test_reading_one_and_working_in_your_own_are_allowed(home, command):
    assert bash(command, home) is None, command


def test_an_edit_inside_one_is_refused_and_outside_is_not(home):
    def edit(path):
        return pc.check({"tool_name": "Edit", "tool_input": {"file_path": path}, "cwd": str(home)}, PATTERNS)
    assert edit(str(home / "worktrees" / "app-live" / "x.py"))
    assert edit(str(home / "worktrees" / "app-topic" / "x.py")) is None


def test_with_no_patterns_nothing_is_refused(home, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_OPS_PROTECTED_CHECKOUTS_CONFIG", str(tmp_path / "none.json"))
    patterns, _, _ = pc.config([])
    call = {"tool_name": "Bash", "tool_input": {"command": "git checkout x"},
            "cwd": str(home / "worktrees" / "app-live")}
    assert patterns == [] and pc.check(call, patterns) is None


def test_the_patterns_come_from_the_file_or_the_command_line(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"patterns": ["-live(/|$)"], "message": "Use the deploy."}))
    pats, msg, _ = pc.config(["--config", str(f)])
    assert [p.pattern for p in pats] == ["-live(/|$)"] and msg == "Use the deploy."
    assert [p.pattern for p in pc.config(["--pattern", "x-prod/"])[0]] == ["x-prod/"]


def test_main_refuses_with_exit_2_and_fails_open(home, monkeypatch, capsys):
    call = {"tool_name": "Bash", "tool_input": {"command": "git -C ~/worktrees/app-live reset --hard"},
            "cwd": str(home)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call)))
    assert pc.main(["--pattern", r"/worktrees/[^/]+-live(/|$)"]) == 2
    assert "production checkout" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert pc.main(["--pattern", "x"]) == 0


def test_commandline_follows_a_variable_the_line_assigned(home):
    invs = commandline.git_invocations('L=~/worktrees/app-live; git -C "$L" log', str(home))
    assert invs and invs[0]["dir"] == str(home / "worktrees" / "app-live")
    assert commandline.assignments(["export", "A=1", "B=$A/x"], {}) == {"A": "1", "B": "1/x"}
    assert commandline.assignments(["git", "status"], {}) is None


@pytest.fixture()
def unset(monkeypatch):
    """The variable names these lines use are not in the hook's own environment either."""
    for name in ("F", "T", "L", "X", "UNSET"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("command", [
    # a `)` glued to the separator after it hid the next command from every hook
    'L=$(cd ~/worktrees/app-live && pwd); git -C "$L" checkout x',
    'X=$(date)&& git -C ~/worktrees/app-live reset --hard',
    '(cd /tmp); git -C ~/worktrees/app-live checkout x',
    '(cd /tmp)\ngit -C ~/worktrees/app-live checkout x',
    'echo $(date)|tee ~/worktrees/app-live/a',
    'T=$(mktemp -d); git -C ~/worktrees/app-live checkout x',
    'cd ~/worktrees && echo x > app-live/kernel/a',
    # $PWD is the folder the line is in, not the hook's
    'cd ~/worktrees/app-live && echo x > "$PWD/a"',
    # a known start inside a protected folder stays refused, whatever the variable after it holds
    'cd ~/worktrees/app-live && echo x > "kernel/$UNSET"',
    'echo x > ~/worktrees/app-live/"$UNSET"',
    # an unknown start, with the rest naming a protected folder
    'echo x > "$UNSET/worktrees/app-live/x"',
])
def test_a_variable_or_a_subshell_does_not_hide_a_change(home, unset, command):
    assert bash(command, home), command


@pytest.mark.parametrize("command", [
    # a subshell keeps its cd: what follows it runs where the line was, not inside the protected folder
    'cd /tmp && ID=$(cd ~/worktrees/app-live && python3 -m tool id) && echo "$ID" > rel.txt',
    "cd /tmp && X=$(cd ~/worktrees/app-live && git log -1) && python3 - <<'PY'\n"
    "from pathlib import Path\nPath('notes.md').write_text('x')\nPY",
    '(cd ~/worktrees/app-live && ls); echo y > rel.txt',
    # a substitution whose output is not its folder gives the variable nothing to resolve
    'L=$(cd ~/worktrees/app-live && ls | head -1); echo "$L" > /tmp/first',
])
def test_a_subshell_keeps_its_folder_to_itself(home, unset, command):
    assert bash(command, home) is None, command


@pytest.mark.parametrize("command", [
    # the line that was refused: F holds an absolute path outside the protected folder
    'cd ~/worktrees/app-live && python3 -m tool note abc "x" | tail -1; T=$(date \'+%H:%M\'); '
    'F=~/notes/n.md; printf \'%s\\n\' "y" >> "$F"',
    # a variable nobody on the line assigned is an unknown folder, not one under the cd
    'cd ~/worktrees/app-live && printf x >> "$UNSET"',
    "T=$(mktemp -d); cd ~/worktrees/app-live && cat > \"$T/x.md\" <<'EOF'\nhi\nEOF",
])
def test_a_write_held_in_a_variable_goes_where_the_variable_points(home, unset, command):
    assert bash(command, home) is None, command


@pytest.mark.parametrize("command, refused", [
    # code given inline that writes, and names a protected file: refused
    ("python3 - <<'PY'\nfrom pathlib import Path\nPath('~/worktrees/app-live/src/x.py').write_text('y')\nPY", True),
    ("python3 -c \"open('/w/worktrees/app-live/x.py', 'w').write('y')\"", True),
    ("python3 - <<'PY'\nimport shutil\nshutil.copy('/tmp/a', '~/worktrees/app-next/a')\nPY", True),
    ("node -e \"require('fs').writeFileSync('/w/worktrees/app-live/x.js', 'y')\"", True),
    # near misses: code that only reads a protected file, and code that writes elsewhere
    ("python3 - <<'PY'\nprint(open('~/worktrees/app-live/src/x.py').read())\nPY", False),
    ("python3 - <<'PY'\nfrom pathlib import Path\nprint(Path('~/worktrees/app-live/x').read_text())\nPY", False),
    ("python3 - <<'PY'\nopen('/tmp/out.txt', 'w').write(open('~/worktrees/app-live/x').read())\nPY", False),
    ("python3 - <<'PY'\nopen('/tmp/out.txt', 'w').write('y')\nPY", False),
    # a string's replace is not a file's
    ("python3 - <<'PY'\nprint(open('~/worktrees/app-live/x').read().replace('a', 'b'))\nPY", False),
    # the write is followed to what it acts on: a name assigned the path, a path built with /, a from-import
    ("python3 - <<'PY'\nfrom pathlib import Path\np = Path('~/worktrees/app-live')\n(p / 'x.py').write_text('y')\nPY",
     True),
    ("python3 - <<'PY'\nfrom pathlib import Path\nPath('~/worktrees/app-live/new').mkdir()\nPY", True),
    ("python3 - <<'PY'\nfrom os import remove\nremove('/w/worktrees/app-live/x.py')\nPY", True),
    ("python3 - <<'PY'\nimport os\nf = os.path.expanduser('~/worktrees/app-live/x')\nwith open(f, 'a') as h:\n"
     "    h.write('y')\nPY", True),
    ("perl -e \"open(my \\$f, '>', '/w/worktrees/app-live/x'); print \\$f 1\"", True),
    ("python3 -c \"from pathlib import Path; p = Path('/w/worktrees/app-live/x'); p.write_text('y')\"", True),
    # a name holds the path assigned above the write, not one assigned after it
    ("python3 - <<'PY'\np = '/tmp/a'\nopen(p, 'w').write('y')\np = '/w/worktrees/app-live/x'\nprint(open(p).read())\nPY",
     False),
    ("python3 - <<'PY'\np = '/tmp/a'\nprint(open(p).read())\np = '/w/worktrees/app-live/x'\nopen(p, 'w').write('y')\nPY",
     True),
    # near misses next to the boundary: the code names a protected path and writes, but not to that path
    ("python3 - <<'PY'\nimport sys, os\nsys.path.insert(0, os.path.expanduser('~/worktrees/app-live'))\n"
     "open('/tmp/q.sql', 'w').write('select 1')\nPY", False),
    ("python3 - <<'PY'\nimport subprocess\nsubprocess.run(['~/worktrees/app-live/tools/ship.sh', '7'])\n"
     "open('/tmp/log', 'a').write('ran')\nPY", False),
    ("python3 - <<'PY'\nimport shutil\nshutil.copy('~/worktrees/app-live/x.py', '/tmp/x.py')\nPY", False),
    ("python3 - <<'PY'\nfrom pathlib import Path\np = Path('~/worktrees/app-live/x')\n"
     "Path('/tmp/y').write_text(p.read_text())\nPY", False),
    ("node -e \"const fs=require('fs'); fs.writeFileSync('/tmp/o', fs.readFileSync('/w/worktrees/app-live/x'))\"",
     False),
    ("perl -e \"open(my \\$f, '<', '/w/worktrees/app-live/x'); print <\\$f>\"", False),
])
def test_inline_code_that_writes_names_its_files(home, unset, command, refused):
    assert bool(bash(command, home)) == refused, command


def test_code_too_deep_for_the_parser_is_read_the_plain_way(home, unset):
    deep = "1+" * 200000 + "1"          # ast.parse raises RecursionError on this, not SyntaxError
    command = f"python3 - <<'PY'\nx = {deep}\nopen('~/worktrees/app-live/x', 'w').write('y')\nPY"
    assert commandline.script_literals(f"x = {deep}\nprint('a')") == ["a"]
    assert bash(command, home)
    # read the plain way, a literal still counts only inside a write call's own parentheses
    reads = f"python3 - <<'PY'\nx = {deep}\nprint(open('~/worktrees/app-live/x').read())\nPY"
    assert bash(reads, home) is None


PULL = "git -C ~/worktrees/app-live pull\n"


@pytest.fixture()
def run(home, monkeypatch, capsys):
    """run(command, mode) -> (exit code, what it says, the lines of the log)."""
    log = home / "log" / "scripts.jsonl"
    settings = home / "settings.json"

    def go(command, mode="count", cwd=home):
        log.unlink(missing_ok=True)
        scripts = {} if mode is None else {"scripts": {"mode": mode, "log": str(log)}}
        settings.write_text(json.dumps({"patterns": [PATTERNS[0].pattern], **scripts}))
        call = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call)))
        rc = pc.main(["--config", str(settings)])
        assert not getattr(rc, "why", None), rc.why
        lines = [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []
        return int(rc), capsys.readouterr().err, lines
    return go


@pytest.mark.parametrize("command", [
    "bash ~/tidy.sh", "bash -eu ~/tidy.sh now", "bash -o pipefail ~/tidy.sh", "zsh -- ~/tidy.sh", "source ~/tidy.sh",
    ". ~/tidy.sh", "~/tidy.sh", "cd ~ && ./tidy.sh | tail -2", "T=~; nohup sh $T/tidy.sh", "echo a; bash ~/plain",
    "claude-ops detach -- bash ~/tidy.sh", "claude-ops detach --log ~/a.log -- env A=1 /bin/bash ~/tidy.sh", "/x/claude-ops detach -- ~/tidy.sh",
])
def test_a_script_is_read_as_if_it_had_been_typed(home, run, command):
    (home / "tidy.sh").write_text(PULL)
    (home / "plain").write_text(PULL)
    assert run(command, None)[0] == 0 and run(command, None)[2] == [], "without the setting only the line is read"
    assert run(command, "off") == (0, "", []), "and with any other word there, too"
    rc, said, lines = run(command)
    assert (rc, said, len(lines)) == (0, "", 1) and lines[0]["would_refuse"] is True, command
    assert set(lines[0]) == {"at", "check", "script", "would_refuse"} and "pull" not in json.dumps(lines), "never a line out of it"
    rc, said, lines = run(command, "refuse")
    assert rc == 2 and lines == [] and said.startswith("Blocked: `git pull` in ") and "in the script " in said


def test_a_script_runs_where_the_line_is_and_with_what_the_line_hands_it(home, run):
    (home / "here.sh").write_text("git pull\n")
    assert run("cd ~/worktrees/app-live && bash ~/here.sh", "refuse")[0] == 2
    assert run("cd ~/worktrees/app-topic && bash ~/here.sh", "refuse")[0] == 0
    (home / "at.sh").write_text('git -C "$AT" pull\n')
    assert run("AT=~/worktrees/app-live bash ~/at.sh", "refuse")[0] == 2
    assert run("AT=~/worktrees/app-live; source ~/at.sh", "refuse")[0] == 2
    assert run("AT=~/worktrees/app-live; bash ~/at.sh", "refuse")[0] == 0, "a variable that is not exported stays behind"


def test_a_script_the_same_line_writes_is_read_from_the_line(home, run):
    line = f"cat > ~/new.sh <<'E'\n{PULL}E\nbash ~/new.sh"
    assert run(line, "refuse")[0] == 2
    (home / "new.sh").write_text(PULL)
    assert run("cat > ~/new.sh <<'E'\necho fine\nE\nbash ~/new.sh", "refuse")[0] == 0, "what the line writes replaces the file"


def test_what_is_no_script_or_belongs_to_the_deploy_is_left_alone(home, run):
    (home / "worktrees" / "app-live" / "deploy.sh").write_text("git pull\n")
    (home / "tool.py").write_text("#!/usr/bin/env python3\n" + PULL)
    (home / "tool").write_text("#!/usr/bin/env python3\n" + PULL)
    (home / "reads.sh").write_text("git -C ~/worktrees/app-live log -1\n")
    (home / "inner.sh").write_text("bash ~/tidy.sh\n")
    (home / "tidy.sh").write_text(PULL)
    for command in ("bash ~/worktrees/app-live/deploy.sh", "cd ~/worktrees/app-live && bash deploy.sh", "~/tool", "python3 ~/tool.py",
                    "bash ~/reads.sh", "cat ~/tidy.sh", "bash -c 'echo ~/tidy.sh'", "bash ~/inner.sh", "~/bin/none --help"):
        assert run(command) == (0, "", []), command


def test_a_script_that_cannot_be_read_goes_through_and_says_so(home, run, monkeypatch):
    for mode in ("count", "refuse"):
        rc, said, lines = run("bash ~/none.sh", mode)
        assert (rc, said) == (0, "") and [(r["script"], r["unread"]) for r in lines] == [(str(home / "none.sh"), "FileNotFoundError")]
    assert run("claude-ops detach bash ~/none.sh", "refuse")[2] == [], "near miss, without -- there is no command to read"
    monkeypatch.setattr(pc, "SCRIPT_BYTES", len(PULL))
    (home / "tidy.sh").write_text(PULL)
    assert run("bash ~/tidy.sh", "refuse")[0] == 2, "a script of exactly the limit is read"
    (home / "tidy.sh").write_text(PULL + "\n")
    rc, _said, lines = run("bash ~/tidy.sh", "refuse")
    assert rc == 0 and lines[0]["unread"] == f"over {len(PULL)} bytes"


def test_a_named_pipe_is_not_opened(home, tmp_path):
    """Opening one waits for whoever writes to it, and the checks behind this one would lose their time."""
    os.mkfifo(home / "pipe")
    log, settings = tmp_path / "s.jsonl", tmp_path / "s.json"
    settings.write_text(json.dumps({"patterns": [PATTERNS[0].pattern], "scripts": {"mode": "refuse", "log": str(log)}}))
    call = {"tool_name": "Bash", "tool_input": {"command": f"bash {home}/pipe"}, "cwd": str(home)}
    got = subprocess.run([sys.executable, "-m", "claude_ops.hooks.protected_checkouts", "--config", str(settings)], input=json.dumps(call),
                         text=True, capture_output=True, timeout=10, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, check=False)
    assert got.returncode == 0 and json.loads(log.read_text())["unread"] == "not a regular file", got.stderr


def test_a_script_with_its_own_first_line_needs_no_ending(home, run):
    for first in ("#!/bin/bash", "#!/usr/bin/env bash", "#!/usr/bin/env -S bash -e", "#! /opt/homebrew/bin/zsh -f"):
        (home / "tidy").write_text(f"{first}\n{PULL}")
        assert run("~/tidy", "refuse")[0] == 2, first


def test_an_unresolved_start_is_named_in_the_refusal(home, unset):
    why = bash('echo x > "$UNSET/worktrees/app-live/x"', home)
    assert "$UNSET/worktrees/app-live/x" in why and "name the path in full" in why


def test_commandline_splits_a_parenthesis_from_the_separator_after_it(home, unset):
    assert commandline.simple_commands("X=$(date); git status") == [["X=$", "date"], ["git", "status"]]
    assert commandline.simple_commands("(cd a)&&ls|wc") == [["cd", "a"], ["ls"], ["wc"]]
    assert commandline.split_punctuation(")&&") == [")", "&&"]
    assert commandline.split_punctuation(">(") == ["("]
    assert commandline.split_punctuation("&&") == ["&&"]
    line = 'T=$(mktemp -d); F=/tmp/n.md; cat > "$T/a.md" <<EOF\nhi\nEOF\necho y >> "$F"'
    assert [(t, text) for _here, t, text in commandline.write_targets(line, str(home))] == \
        [("$T/a.md", "hi\n"), ("/tmp/n.md", "y")]
    assert commandline.unknown_start("$T/a.md") and not commandline.unknown_start("/tmp/n.md")
    assert commandline.after_unknown("$T/worktrees/x") == "/worktrees/x"
    assert commandline.after_unknown("$(mktemp -d)/x") == "/x"
    assert commandline.after_unknown("$F") == ""
    assert commandline.writes('cd /tmp/x && echo hi > "$PWD/a"', "/") == [("/tmp/x/a", "hi")]


@pytest.mark.parametrize("args, reads", [
    (["HEAD"], True),
    (["--short", "-q", "HEAD"], True),
    (["--no-recurse", "HEAD"], True),
    (["HEAD", "refs/heads/x"], False),
    (["-m", "why", "HEAD", "refs/heads/x"], False),
    (["-d", "HEAD"], False),
    (["--delete", "HEAD"], False),
    (["--", "HEAD"], False),
    ([], False),
])
def test_symbolic_ref_reads_only_with_one_name(args, reads):
    assert pc.symbolic_ref_reads(args) is reads
