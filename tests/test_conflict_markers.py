"""The conflict-markers hook: what a `git add`, a `git commit` and a `git rebase --continue` would
record, and what goes through. The marker lines are built at run time, so that no line of this
file is itself one."""
import io
import json
import shutil
import subprocess
import warnings

import pytest

from claude_ops import cli
from claude_ops.hooks import chain
from claude_ops.hooks import conflict_markers as cm

OURS = "<" * 7 + " HEAD"
BASE = "|" * 7 + " merged common ancestors"
MID = "=" * 7
THEIRS = ">" * 7 + " feature"


def git(repo, *args, check=True):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          cwd=repo, check=check, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    (r / "a.txt").write_text("one\ntwo\nthree\n")
    git(r, "add", "a.txt")
    git(r, "commit", "-q", "-m", "first")
    return r


def bash(command, cwd):
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def conflicted(repo, name="a.txt"):
    """Write the file as a stopped merge leaves it: the marker on line 2, two more below."""
    (repo / name).write_text(f"one\n{OURS}\ntwo\n{MID}\ndos\n{THEIRS}\nthree\n")


def test_the_pattern_matches_the_marker_lines_only():
    rows = [("f", 1, OURS), ("f", 2, MID), ("f", 3, THEIRS), ("f", 4, BASE),
            ("f", 5, "a " + OURS + " b"), ("f", 6, "=" * 8), ("f", 7, "<" * 7), ("f", 8, MID + "  "),
            ("f", 9, "=" * 6), ("f", 10, "")]
    assert [r[1] for r in cm.marker_rows(rows)] == [1, 2, 3, 4]


def test_an_add_of_a_tracked_file_with_markers_is_refused_with_file_and_line(repo):
    conflicted(repo)
    why = cm.check(bash("git add a.txt", repo))
    assert why == f"this would record the conflict marker {'<' * 7} in a.txt:2 (and 2 more)"
    assert "a.txt:2" in cm.check(bash("git add -A", repo))
    assert "a.txt:2" in cm.check(bash("git add .", repo))
    assert "a.txt:2" in cm.check(bash("git add -- a.txt", repo))
    assert cm.check(bash("git add -n a.txt", repo)) is None
    assert cm.check(bash("git add --dry-run .", repo)) is None
    assert cm.check(bash("git status && git diff a.txt", repo)) is None


def test_an_untracked_file_named_by_the_add_is_read_from_the_working_tree(repo):
    conflicted(repo, "new.md")
    assert "new.md:2" in cm.check(bash("git add new.md", repo))
    assert "new.md:2" in cm.check(bash("git add .", repo))
    assert cm.check(bash("git add a.txt", repo)) is None


def test_a_commit_records_what_is_staged_and_what_a_takes(repo):
    conflicted(repo)
    git(repo, "add", "a.txt")
    assert "a.txt:2" in cm.check(bash("git commit -m settle", repo))
    assert "a.txt:2" in cm.check(bash("git commit -am settle", repo))
    assert "a.txt:2" in cm.check(bash("git commit -m settle -- a.txt", repo))
    assert cm.check(bash("git commit --dry-run -m settle", repo)) is None
    git(repo, "reset", "-q")
    assert cm.check(bash("git commit -m x", repo)) is None
    assert "a.txt:2" in cm.check(bash("git commit -am x", repo))
    assert "a.txt:2" in cm.check(bash("git add a.txt && git commit -m x", repo))


def test_a_continue_reads_what_is_staged(repo):
    conflicted(repo)
    git(repo, "add", "a.txt")
    for cmd in ("git rebase --continue", "git merge --continue", "git cherry-pick --continue",
                "git revert --continue", "git am --continue", "GIT_EDITOR=true git rebase --continue"):
        assert "a.txt:2" in (cm.check(bash(cmd, repo)) or ""), cmd
    assert cm.check(bash("git rebase --abort", repo)) is None
    assert cm.check(bash("git rebase --skip", repo)) is None
    assert cm.check(bash("git rebase origin/main", repo)) is None
    git(repo, "reset", "-q")
    assert cm.check(bash("git rebase --continue", repo)) is None


def test_a_real_conflict_staged_as_git_left_it_is_refused(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "a.txt").write_text("one\n")
    git(r, "add", "a.txt")
    git(r, "commit", "-q", "-m", "first")
    git(r, "checkout", "-q", "-b", "feature")
    (r / "a.txt").write_text("uno\n")
    git(r, "commit", "-q", "-am", "feature")
    git(r, "checkout", "-q", "main")
    (r / "a.txt").write_text("ena\n")
    git(r, "commit", "-q", "-am", "main")
    git(r, "checkout", "-q", "feature")
    assert git(r, "rebase", "main", check=False).returncode != 0
    text = (r / "a.txt").read_text()
    assert text.startswith("<" * 7) and MID in text
    assert cm.check(bash("git rebase --continue", r)) is None     # unmerged: git refuses it itself
    why = cm.check(bash("git add a.txt", r))
    assert why and "a.txt:1" in why
    git(r, "add", "a.txt")
    why = cm.check(bash("git rebase --continue", r))
    assert why and "a.txt:1" in why and "and 2 more" in why
    (r / "a.txt").write_text("ena uno\n")
    git(r, "add", "a.txt")
    assert cm.check(bash("git rebase --continue", r)) is None


def test_a_marker_inside_a_line_and_a_longer_rule_go_through(repo):
    (repo / "a.txt").write_text("one\nsee a " + OURS + " here\n" + "=" * 8 + "\n" + "=" * 6 + "\nthree\n")
    assert cm.check(bash("git add a.txt", repo)) is None
    git(repo, "add", "a.txt")
    assert cm.check(bash("git commit -m rule", repo)) is None
    assert cm.check(bash("git rebase --continue", repo)) is None


def test_C_and_cd_are_followed_and_outside_a_repository_the_call_goes_through(repo, tmp_path):
    conflicted(repo)
    assert "a.txt:2" in cm.check(bash(f"git -C {repo} add a.txt", tmp_path))
    assert "a.txt:2" in cm.check(bash(f"cd {repo} && git add a.txt", tmp_path))
    assert cm.check(bash("git add a.txt", tmp_path)) is None
    assert cm.check(bash("git add a.txt", tmp_path / "missing")) is None


def test_a_hidden_commit_reads_what_is_staged(repo):
    conflicted(repo)
    git(repo, "add", "a.txt")
    assert "a.txt:2" in cm.check(bash("bash -c 'git commit -m x'", repo))
    assert "a.txt:2" in cm.check(bash("nice git commit -m x", repo))


def test_a_hidden_commit_reads_the_folder_the_line_moved_to(repo, tmp_path):
    conflicted(repo)
    git(repo, "add", "a.txt")
    clean = tmp_path / "clean"
    clean.mkdir()
    git(clean, "init", "-q")
    assert "a.txt:2" in cm.check(bash(f"cd {repo} && bash -c 'git commit -m x'", clean))
    assert cm.check(bash(f"cd {clean} && bash -c 'git commit -m x'", repo)) is None


def test_a_cd_inside_a_shell_string_counts_and_a_doubt_reads_both(repo, tmp_path):
    conflicted(repo)
    git(repo, "add", "a.txt")
    clean = tmp_path / "clean"
    clean.mkdir()
    git(clean, "init", "-q")
    assert "a.txt:2" in cm.check(bash(f"cd {clean} && bash -c 'cd {repo} && git commit -m x'", clean))
    assert cm.check(bash(f"cd {repo} && bash -c 'cd {clean} && git commit -m x'", repo)) is None
    assert "a.txt:2" in cm.check(bash(f"cd {clean} && bash -c \"git commit -m 'x\"", repo))


def test_other_tools_and_a_broken_payload_go_through(repo):
    assert cm.check({"tool_name": "Write", "tool_input": {"file_path": str(repo / "a.txt"), "content": OURS},
                     "cwd": str(repo)}) is None
    assert cm.check({"tool_name": "Bash"}) is None
    assert cm.check({}) is None


def test_main_exit_codes_and_message(repo, monkeypatch, capsys):
    conflicted(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("git add a.txt", repo))))
    assert cm.main([]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Blocked: this would record the conflict marker " + "<" * 7 + " in a.txt:2")
    assert "Settle the file" in err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("git status", repo))))
    assert cm.main([]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert cm.main() == 0


def test_the_cli_and_the_chain_offer_the_hook(repo, monkeypatch):
    assert any(h.get("matcher") == "Bash" and h["hooks"][0]["command"] == "claude-ops hook conflict-markers"
               for h in cli.HOOKS["PreToolUse"])
    conflicted(repo)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("git add a.txt", repo))))
    assert cli.main(["hook", "conflict-markers"]) == 2
    rc, out, err = chain.run_module("claude_ops.hooks.conflict_markers", [], json.dumps(bash("git add a.txt", repo)))
    assert rc == 2 and err.startswith("Blocked:") and out == ""
    rc, out, err = chain.run_module("claude_ops.hooks.conflict_markers", [], json.dumps(bash("git status", repo)))
    assert rc == 0 and err == ""


# --- a line that settles the file before it stages it --------------------------------------------------

OPEN, CLOSE = "<" * 7, ">" * 7
STRIP = f"sed -i '' -e '/^{OPEN} /d' -e '/^{MID}$/d' -e '/^{CLOSE} /d' a.txt"
SCRIPT = ("python3 - <<'EOF'\nimport re\np = 'a.txt'\ns = open(p).read()\n"
          "s = re.sub(r'^([<=>])\\1{6}.*\\n', '', s, flags=re.M)\nassert '" + OPEN + "' not in s\nopen(p, 'w').write(s)\nEOF\n")


KNOWN = [                                   # what the file holds after it can be read, or git puts it there
    "git checkout --ours a.txt && ",
    "git checkout HEAD -- a.txt; ",
    "git restore a.txt && ",
    "git show :2:a.txt > a.txt; ",
    "claude-ops union a.txt && ",
    "python3 -m claude_ops.cli union a.txt && ",
    "cp settled.txt a.txt && ",
    "cat settled.txt > a.txt; ",
    "printf 'one\\ntwo\\n' > a.txt && ",
    "cat > a.txt <<'EOF'\none\ntwo\nEOF\n",
    "printf 'one\\n' > b.txt; mv b.txt a.txt; ",
]
UNSEEN = [                                  # what it holds is known only once the step has run
    STRIP + " && ",
    f"sed -i '' '/^{OPEN} /d' a.txt && ",    # takes one kind of three
    SCRIPT,
    SCRIPT.replace("p = 'a.txt'", "import sys\np = sys.argv[1]").replace("python3 -", "python3 - a.txt"),
    f"python3 -c \"import pathlib; p = pathlib.Path('a.txt'); p.write_text(p.read_text().replace('{OPEN} HEAD', ''))\"; ",
    f"grep -v '^{OPEN}' a.txt > b.txt; cp b.txt a.txt; ",
    "./settle.sh > a.txt; ",
]


@pytest.mark.parametrize("settle", KNOWN)
def test_a_file_an_earlier_step_settles_is_not_refused_when_it_is_staged_or_committed(repo, settle):
    conflicted(repo)
    (repo / "settled.txt").write_text("one\ntwo\n")
    assert cm.check(bash(settle + "git add a.txt && git rebase --continue", repo)) is None
    assert cm.check(bash(settle + "git add -A && git commit -m settled", repo)) is None
    assert cm.check(bash(settle + "git commit -am settled", repo)) is None


@pytest.mark.parametrize("settle", UNSEEN)
def test_an_edit_nobody_can_see_yet_frees_the_add_and_not_the_commit(repo, settle):
    conflicted(repo)
    assert cm.check(bash(settle + "git add a.txt", repo)) is None
    for record in ("git add a.txt && git commit -m x", "git add a.txt && git rebase --continue", "git commit -am x",
                   "git commit -m x a.txt"):
        why, todo = cm.review(bash(settle + record, repo))
        assert why and why.startswith("this may record") and "a.txt:2" in why and "commit or continue in the next one" in todo


def test_the_commit_after_such_an_edit_is_read_from_what_was_staged(repo):
    conflicted(repo)
    subprocess.run(["bash", "-c", f"sed -i.bak '/^{OPEN} /d' a.txt && git add a.txt"], cwd=repo, check=True)
    assert "a.txt:3" in cm.check(bash("git commit -m x", repo))
    subprocess.run(["bash", "-c", f"sed -i.bak -e '/^{MID}$/d' -e '/^{CLOSE} /d' a.txt && git add a.txt"], cwd=repo, check=True)
    assert cm.check(bash("git commit -m x", repo)) is None


def test_a_file_settled_for_good_after_such_an_edit_may_be_committed(repo):
    conflicted(repo)
    line = STRIP + "; git add a.txt; git checkout --ours a.txt; git add a.txt; git commit -m x"
    assert cm.check(bash(line, repo)) is None


@pytest.mark.parametrize("copy", [
    "cp other.txt a.txt && ", "mv other.txt a.txt && ", "cat other.txt > a.txt; ", "cat settled.txt other.txt > a.txt; ",
    "cp other.txt b.txt; cp b.txt a.txt; ", "head -20 other.txt > a.txt; ", "cat < other.txt > a.txt; ", "cp missing.txt a.txt; ",
])
def test_a_copy_of_a_file_that_holds_the_markers_settles_nothing(repo, copy):
    conflicted(repo)
    (repo / "settled.txt").write_text("one\ntwo\n")
    (repo / "other.txt").write_text((repo / "a.txt").read_text())
    for record in ("git add a.txt", "git add a.txt && git commit -m x", "git commit -am x"):
        assert "would record" in (cm.check(bash(copy + record, repo)) or "")


@pytest.mark.parametrize("line", [
    "git add a.txt && " + STRIP,                             # the rewrite comes after the add
    "git commit -am x; " + STRIP,
    "sed -i '' 's/two/2/' a.txt && git add a.txt",           # an edit that leaves the markers
    "echo more >> a.txt; git add a.txt",                     # so does adding a line at the end
    f"grep -c '^{OPEN}' a.txt; git add a.txt",               # only looks for them
    STRIP.replace(" a.txt", " b.txt") + "; git add a.txt",   # settles another file
    SCRIPT.replace("open(p, 'w')", "open('b.txt', 'w')") + "git add a.txt",      # reads it, writes another
    "git checkout --merge a.txt && git add a.txt",           # writes the conflict out again
    "git restore --staged a.txt && git add a.txt",           # changes the index alone
    f"printf '%s\\n' '{OURS}' > a.txt && git add a.txt",
])
def test_a_step_that_leaves_the_markers_in_the_staged_file_is_still_refused(repo, line):
    conflicted(repo)
    assert "a.txt:2" in (cm.check(bash(line, repo)) or "")


def test_a_second_conflicted_file_the_line_does_not_settle_is_refused(repo):
    conflicted(repo)
    conflicted(repo, "new.md")
    why = cm.check(bash(STRIP + " && git add -A", repo))
    assert why and "new.md:2" in why and "a.txt" not in why


def test_markers_left_in_the_index_are_refused_unless_the_line_stages_the_file_again(repo):
    conflicted(repo)
    git(repo, "add", "a.txt")
    (repo / "a.txt").write_text("one\ntwo\ndos\nthree\n")
    assert "a.txt:2" in cm.check(bash("git commit -m x", repo))
    assert "a.txt:2" in cm.check(bash("git commit -m x && git add a.txt", repo))
    assert cm.check(bash("git add a.txt && git commit -m x", repo)) is None
    conflicted(repo)
    assert "a.txt:2" in cm.check(bash(STRIP + " && git rebase --continue", repo)), "settled and not staged again"


# --- a check on the line itself ------------------------------------------------------------------------

EACH = f"^({OPEN}|{MID}|{CLOSE})"
STOPS = [                                   # its failure keeps the add and the commit from running
    f"! grep -qE '{EACH}' a.txt && ",
    f"! grep -nE '{EACH}' -- ./a.txt && ",
    f"! grep -q -e '^{OPEN}' -e '^{MID}' -e '^{CLOSE}' a.txt && ",
    f"! egrep -q '{EACH}' b.txt a.txt && ",
    f"F=a.txt && ! grep -qE '{EACH}' $F && ",
    "! grep -qE '^[<=>]{7}' a.txt && ",
    "! grep -qE '^(<{7}|={7}|>{7})' a.txt && ",
    f"! grep -qE '^{OPEN}|^{MID}|^{CLOSE}' a.txt && ",
    f"! grep -qE '(^{OPEN}|^{MID}|^{CLOSE})' a.txt && ",
    f'! grep -qE "{EACH}" a.txt && ',
    "! grep -q '^[<=>][<=>][<=>][<=>][<=>][<=>][<=>]' a.txt && ",
    "git diff --check && ",
    "git diff --check -- a.txt && ",
    "git diff HEAD --check && ",
]
GOES_ON = [                                 # the commit runs whatever it finds, or it does not look at all of the file
    f"grep -c '{OPEN}' a.txt; ",                                           # prints a count
    f"grep -cE '{EACH}' a.txt && ",                                        # goes on only when it FOUND one
    f"! grep -qE '{EACH}' a.txt; ",                                        # one ; in between
    f"! grep -qE '{EACH}' a.txt\n",                                         # one newline in between
    f"! grep -qE '{EACH}' a.txt || ",
    f"grep -qE '{EACH}' a.txt && ",                                        # goes on only when it FOUND one, quietly
    f"! grep -qE -v '{EACH}' a.txt && ",                                   # an option as a word of its own
    f"! grep -qE -w '{EACH}' a.txt && ",
    f"! grep -qE '{EACH}' b.txt && ",                                      # another file
    f"! grep -q '^{OPEN}' a.txt && ",                                      # one kind of three
    f"! grep -q '^{OPEN}\\|^{MID}\\|^{CLOSE}' a.txt && ",                    # without -E a \\| is not the same everywhere
    f"! grep -qvE '{EACH}' a.txt && ",
    f"! grep -qE '{EACH}' a.txt | head -1 && ",
    f"(! grep -qE '{EACH}' a.txt) && ",
    f"! grep -nE '{EACH}' a.txt none.txt && ",                             # grep ends with an error, which ! turns around
    # patterns a grep reads in another way than Python does, or not at all
    *(f"! grep -qE '{p}' a.txt && " for p in (
        r"^(\<{7}|={7}|\>{7})", "^(?=[<=>]{7})", "^[<=>]{,7}", f"\\A({OPEN}|{MID}|{CLOSE})", f"\\B({OPEN}|{MID}|{CLOSE})",
        f"^(?:{OPEN}|{MID}|{CLOSE})", f"(?i)^({OPEN}|{MID}|{CLOSE})", "^[<=>]{7}?", "^[<=>]{1,7}", r"^(\x3c{7}|={7}|\x3e{7})",
        "^[[:punct:]]{7}", "^[^a-z]{7}", f"^({OPEN}|{MID}|{CLOSE}|)", f"^(|{OPEN}|{MID}|{CLOSE})", f"{EACH}|", "^[<=>]{7}{1}", "^[<->]{7}",
        "^^[<=>]{7}", "^([<=>]{7}", "^()[<=>]{7}", "^{7}[<=>]", "^[<=>]+", "^.{7}")),
    f"! grep -q '{EACH}' a.txt && ",                                       # signs that stand for themselves without -E
    "! grep -q '^[<=>]{7}' a.txt && ",
    "git diff --check --output=c.txt && ",
    "git diff --check; ",
    "! git diff --check && ",
    "git diff --check -- b.txt && ",
    "git diff --cached --check && ",
    "",                                                                    # none at all
]


@pytest.mark.parametrize("edit", ["", SCRIPT])
@pytest.mark.parametrize("checks", STOPS)
def test_a_check_that_stops_the_commit_is_believed(repo, checks, edit):
    conflicted(repo)
    (repo / "b.txt").write_text("plain\n")
    for record in ("git add a.txt && git commit -m x", "git add a.txt && git rebase --continue", "git commit -am x"):
        assert cm.check(bash(edit + checks + record, repo)) is None
    why, todo = cm.review(bash(edit + checks + "git add a.txt; git commit -m x", repo))
    assert why and "a.txt:2" in why
    if edit:                                # what to write instead is one of the forms above
        assert f"! grep -qE '{EACH}' FILE && git add FILE && git commit" in todo


@pytest.mark.parametrize("checks", GOES_ON)
def test_a_check_that_lets_the_commit_run_is_not_believed(repo, checks):
    conflicted(repo)
    (repo / "b.txt").write_text("plain\n")
    assert "a.txt:2" in cm.check(bash(SCRIPT + checks + "git add a.txt && git commit -m x", repo))
    assert not (repo / "c.txt").exists(), "a check that writes a file is never run to judge it"


def test_a_check_inside_the_program_does_not_stop_the_shell(repo):
    conflicted(repo)
    inside = SCRIPT.replace("open(p, 'w')", f"assert '{MID}' not in s\nopen(p, 'w')")
    assert "a.txt:2" in cm.check(bash(inside + "git add a.txt && git commit -m x", repo))


def test_git_s_own_check_is_not_believed_for_a_marker_it_does_not_name(repo):
    conflicted(repo)
    git(repo, "add", "a.txt")               # staged already, so the working tree does not differ from the index
    assert "a.txt:2" in cm.check(bash("git diff --check && git add a.txt && git commit -m x", repo))
    assert cm.check(bash("git diff HEAD --check && git add a.txt && git commit -m x", repo)) is None
    git(repo, "reset", "-q", "--hard")
    conflicted(repo, "new.txt")             # git knows nothing of it
    assert "new.txt:2" in cm.check(bash("git diff HEAD --check && git add new.txt && git commit -m x", repo))
    (repo / ".gitattributes").write_text("a.txt -diff\n")
    conflicted(repo)
    assert "a.txt:2" in cm.check(bash("git diff --check && git add a.txt && git commit -m x", repo))


@pytest.mark.parametrize("shell", ["bash", "sh", "zsh"])
@pytest.mark.parametrize("checks", STOPS)
def test_every_believed_check_stops_a_real_commit(repo, checks, shell):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    (repo / "b.txt").write_text("plain\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "b")
    line = checks + "git add a.txt && git -c user.name=t -c user.email=t@example.org commit -qm x"
    conflicted(repo)
    before = git(repo, "rev-parse", "HEAD").stdout
    assert cm.check(bash(line, repo)) is None
    assert subprocess.run([shell, "-c", line], cwd=repo, capture_output=True).returncode != 0
    assert git(repo, "rev-parse", "HEAD").stdout == before and not git(repo, "diff", "--cached", "--name-only").stdout
    (repo / "a.txt").write_text("settled\n")
    assert subprocess.run([shell, "-c", line], cwd=repo, capture_output=True).returncode == 0
    assert git(repo, "rev-parse", "HEAD").stdout != before


def test_a_pattern_is_judged_without_a_warning(repo):
    conflicted(repo)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert "a.txt:2" in cm.check(bash("! grep -qE '^[[:punct:]]{7}' a.txt && git add a.txt && git commit -m x", repo))


def test_a_commit_the_check_does_not_stop_is_not_freed_by_it(repo):
    conflicted(repo)
    checks = f"! grep -qE '{EACH}' a.txt && git add a.txt"
    assert "a.txt:2" in cm.check(bash(SCRIPT + checks + "; bash -c 'git commit -m x'", repo))
    assert cm.check(bash(SCRIPT + checks + " && git commit -qm x && git push -q; git log --oneline -1", repo)) is None
    # what was staged before the check is what the commit records, and the check did not read it
    early = SCRIPT + f"git add a.txt && {STRIP} && ! grep -qE '{EACH}' a.txt && git commit -m x"
    assert "a.txt:2" in cm.check(bash(early, repo))
    assert not (repo / "c.txt").exists()
