"""The no-session-links hook: what it refuses in a command, in a file a command names, in a Write
and in a GitHub call, and what a `git commit` would record (staged, -a, an add on the same line).

The texts that must be refused are built at run time from parts, so that no line of this file is
itself such a text. The session id is an invented one: the tests tell the hook which ids are real.
"""
import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from claude_ops import cli
from claude_ops.hooks import chain, commandline
from claude_ops.hooks import no_session_links as nsl

FAKE_ID = "0d0e0f10-1111-4222-8333-444455556666"
OTHER_ID = "0d0e0f10-2222-4222-8333-444455556666"
LINK = "https://claude.ai/code/" + "session_" + "abc123def456"
# a trailer whose value is not a session link, so that the trailer check is the one exercised; a
# trailer that carries the link is reported as the link, which comes first
TRAILER = "Claude-" + "Session: " + "https://example.org/sessions/abc123"


@pytest.fixture(autouse=True)
def known_sessions(monkeypatch):
    monkeypatch.setattr(nsl, "_sessions", {FAKE_ID})


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          cwd=repo, check=True, capture_output=True, text=True)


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


# --- the texts ------------------------------------------------------------------------------------

def test_text_matchers_and_that_no_answer_carries_the_id():
    assert nsl.offending(LINK) == "a link to a Claude Code session"
    assert nsl.offending("note\n  " + TRAILER + "\n") == "a Claude-Session trailer"
    assert nsl.offending("a plain sentence about a session") is None
    why = nsl.real_session("see " + FAKE_ID)
    assert why == "the id of a real Claude session"
    assert FAKE_ID not in why and FAKE_ID[:8] not in why
    assert nsl.real_session("see " + OTHER_ID) is None
    assert nsl.real_session(f"cat /tmp/{FAKE_ID}/notes.md", paths_ok=True) is None
    assert nsl.real_session(f"cat /tmp/{FAKE_ID}/notes.md") is not None
    assert nsl.why_not(FAKE_ID, into_repo=False) is None
    assert nsl.why_not(FAKE_ID, into_repo=True) is not None


def test_session_ids_come_from_the_config_folder(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    (cfg / "projects" / "p1").mkdir(parents=True)
    (cfg / "projects" / "p1" / f"{OTHER_ID}.jsonl").write_text("{}\n")
    (cfg / "projects" / "p1" / "agent-1.jsonl").write_text("{}\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setattr(nsl, "_sessions", None)
    assert nsl.session_ids() == {OTHER_ID, "agent-1"}


def test_in_repo_leaves_the_config_folder_out(tmp_path, repo, monkeypatch):
    assert nsl.in_repo(str(repo / "notes" / "x.md"))
    assert not nsl.in_repo(str(tmp_path / "loose.md"))
    cfg = tmp_path / "cfg"
    (cfg / ".git").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    assert not nsl.in_repo(str(cfg / "hooks" / "x.py"))


# --- the command line -----------------------------------------------------------------------------

def test_simple_commands_split_on_operators_and_newlines_and_drop_redirections():
    cmd = "cd /a && git add f; git commit -m 'x y' 2>&1 | tee log > /dev/null\ngit push || echo no"
    assert nsl.simple_commands(cmd) == [
        ["cd", "/a"], ["git", "add", "f"], ["git", "commit", "-m", "x y"], ["tee", "log"],
        ["git", "push"], ["echo", "no"]]
    assert nsl.simple_commands("(cd /a && git commit -m x)") == [["cd", "/a"], ["git", "commit", "-m", "x"]]
    assert nsl.simple_commands("echo 'unfinished") == []


def test_unwrap_drops_assignments_and_wrappers():
    assert nsl.unwrap(["GIT_X=1", "env", "-u", "PAGER", "nohup", "git", "commit"]) == ["git", "commit"]
    assert nsl.unwrap(["{", "git", "commit", "}"]) == ["git", "commit", "}"]
    assert nsl.unwrap(["git", "commit"]) == ["git", "commit"]


def test_git_invocations_follow_cd_and_C_and_keep_other_global_options(tmp_path, monkeypatch):
    base = tmp_path / "base"
    for d in ("base/sub", "base/other", "repo", "x", "a"):
        (tmp_path / d).mkdir(parents=True)
    invs = nsl.git_invocations("cd sub && git -c a=b -C ../other --no-pager commit -am x", str(base))
    assert len(invs) == 1
    inv = invs[0]
    assert inv["dir"] == str(tmp_path / "base" / "other")
    assert inv["globals"] == ["-c", "a=b"]
    assert inv["sub"] == "commit" and inv["args"] == ["-am", "x"]
    # -C after the subcommand is the commit's own option (reuse a message), not a folder
    inv = nsl.git_invocations("git commit -C HEAD", str(base))[0]
    assert inv["dir"] == str(base) and inv["args"] == ["-C", "HEAD"]
    # ~ and $HOME are expanded, as the shell would
    monkeypatch.setenv("HOME", str(tmp_path))
    assert nsl.git_invocations("git -C ~/repo commit", str(base))[0]["dir"] == str(tmp_path / "repo")
    assert nsl.git_invocations("git -C $HOME/repo commit", str(base))[0]["dir"] == str(tmp_path / "repo")
    # a cd with options, a cd home, a cd back, and a cd to what is not a folder (a `$(...)`, an
    # unset variable, a missing path) which leaves the shell where it was
    x, a = str(tmp_path / "x"), str(tmp_path / "a")
    assert nsl.git_invocations(f"cd -P {x} && git status", str(tmp_path))[0]["dir"] == x
    assert nsl.git_invocations("cd && git status", x)[0]["dir"] == os.path.expanduser("~")
    assert nsl.git_invocations("cd - && git status", x)[0]["dir"] == x
    assert nsl.git_invocations('cd "$(git rev-parse --show-toplevel)" && git status', x)[0]["dir"] == x
    assert nsl.git_invocations("cd $NO_SUCH_VARIABLE_HERE && git status", x)[0]["dir"] == x
    assert nsl.git_invocations("git -C /no/such/folder status", x)[0]["dir"] == x
    # pushd and popd keep a stack
    dirs = [i["dir"] for i in nsl.git_invocations(f"pushd {a} && git status && popd && git log; popd; git log", x)]
    assert dirs == [a, x, x]
    # a line continuation is removed, as the shell removes it
    assert nsl.git_invocations("git commit \\\n  -am ok", x)[0]["args"] == ["-am", "ok"]
    assert nsl.simple_commands("echo a\\\\\necho b") == [["echo", "a\\"], ["echo", "b"]]
    # a here-document's body is data, not words
    cmd = "cat > n.md <<'EOF'\nit's data, with a quote\nEOF\ngit add n.md && git commit -m ok"
    assert nsl.simple_commands(cmd) == [["cat"], ["git", "add", "n.md"], ["git", "commit", "-m", "ok"]]
    # shell words that may stand before a command
    assert nsl.git_invocations("if true; then git commit -am ok; fi", x)[0]["sub"] == "commit"
    assert nsl.git_invocations("! git commit -am ok || true", x)[0]["sub"] == "commit"
    # no subcommand, and a command that is not git
    assert nsl.git_invocations("git --version; ls", "/") == []
    assert nsl.git_invocations("/usr/bin/git commit -m x", "/")[0]["sub"] == "commit"


def test_a_trailer_that_carries_the_link_is_reported_as_the_link():
    assert nsl.offending("Claude-" + "Session: " + LINK) == "a link to a Claude Code session"


def test_commit_plan_reads_all_and_pathspecs_past_the_options():
    def plan(*args):
        return nsl.commit_plan({"sub": "commit", "args": list(args)})
    assert plan("-m", "x") == {"all": False, "paths": [], "include": False}
    assert plan("-am", "x") == {"all": True, "paths": [], "include": False}
    assert plan("-a", "-m", "x", "--", "f", "g") == {"all": True, "paths": ["f", "g"], "include": False}
    assert plan("-m", "x", "a.txt") == {"all": False, "paths": ["a.txt"], "include": False}
    assert plan("-mtext", "a.txt") == {"all": False, "paths": ["a.txt"], "include": False}
    assert plan("-uall", "-m", "x") == {"all": False, "paths": [], "include": False}
    assert plan("-S", "-am", "x") == {"all": True, "paths": [], "include": False}
    assert plan("-Skey", "-a", "-m", "x") == {"all": True, "paths": [], "include": False}
    assert plan("-u", "-am", "x") == {"all": True, "paths": [], "include": False}
    assert plan("-aS", "-m", "x") == {"all": True, "paths": [], "include": False}
    assert plan("-C", "HEAD", "-c", "HEAD~1") == {"all": False, "paths": [], "include": False}
    assert plan("--author", "a <a@example.org>", "--date", "now", "-m", "x") == {"all": False, "paths": [], "include": False}
    assert plan("-i", "a.txt", "-m", "x") == {"all": False, "paths": ["a.txt"], "include": True}
    assert plan("--dry-run", "-m", "x") is None
    assert nsl.commit_plan({"sub": "add", "args": ["f"]}) is None


def test_add_plan_reads_sweeping_forms_and_pathspecs():
    def plan(*args):
        return nsl.add_plan({"sub": "add", "args": list(args)})
    assert plan("f", "g") == {"sweeping": False, "paths": ["f", "g"], "force": False}
    assert plan(".") == {"sweeping": False, "paths": ["."], "force": False}
    assert plan("-A") == {"sweeping": True, "paths": [], "force": False}
    assert plan("-u", "src") == {"sweeping": True, "paths": ["src"], "force": False}
    assert plan("-f", "--", "-weird") == {"sweeping": False, "paths": ["-weird"], "force": True}
    assert plan("--pathspec-from-file", "list.txt") == {"sweeping": False, "paths": [], "force": False}
    assert plan("-f", "ignored.log") == {"sweeping": False, "paths": ["ignored.log"], "force": True}
    assert plan("-Af") == {"sweeping": True, "paths": [], "force": True}
    assert plan("-n", "f") is None
    assert plan("--dry-run", "f") is None


def test_added_lines_keeps_the_new_file_line_numbers():
    diff = (b"diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -0,0 +1,2 @@\n+first\n+second\n"
            b"@@ -5 +7 @@\n-old\n+seventh\ndiff --git a/gone b/gone\n--- a/gone\n+++ /dev/null\n"
            b"@@ -1 +0,0 @@\n-bye\n")
    assert nsl.added_lines(diff) == [("f.txt", 1, "first"), ("f.txt", 2, "second"), ("f.txt", 7, "seventh")]


def test_a_changed_line_that_looks_like_a_diff_header_hides_nothing():
    # inside a hunk, "+++ /dev/null" is a line of the file, not a header that ends the file
    diff = (b"diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n--- a/x\n+++ /dev/null\n"
            b"@@ -3,0 +4 @@\n+leak\n")
    assert nsl.added_lines(diff) == [("a.txt", 1, "++ /dev/null"), ("a.txt", 4, "leak")]


def test_a_forged_header_in_a_real_repository_hides_nothing(repo):
    (repo / "a.txt").write_text("-- a/x\ntwo\nthree\n")
    git(repo, "commit", "-q", "-am", "base")
    (repo / "a.txt").write_text("++ /dev/null\ntwo\nthree\n" + LINK + "\n")
    git(repo, "add", "a.txt")
    assert nsl.check(bash("git commit -m ok", repo)) == \
        "this commit would record a link to a Claude Code session in a.txt:4"


# --- what a commit would record -------------------------------------------------------------------

def test_staged_leak_is_refused_with_file_and_line_and_without_the_id(repo):
    (repo / "b.txt").write_text("fine\n" + LINK + "\nalso fine\n")
    (repo / "c.txt").write_text(FAKE_ID + "\n")
    git(repo, "add", "b.txt", "c.txt")
    why = nsl.check(bash("git commit -m ok", repo))
    assert why == "this commit would record a link to a Claude Code session in b.txt:2 (and 1 more)"
    assert nsl.commit_content("git commit -m ok", str(repo)) == [
        ("a link to a Claude Code session", "b.txt", 2), ("the id of a real Claude session", "c.txt", 1)]
    git(repo, "rm", "-q", "--cached", "b.txt")
    why = nsl.check(bash("git commit -m ok", repo))
    assert why == "this commit would record the id of a real Claude session in c.txt:1"
    assert FAKE_ID not in why and FAKE_ID[:8] not in why


def test_a_clean_commit_a_dry_run_and_a_deletion_go_through(repo):
    (repo / "b.txt").write_text("nothing to see\n")
    git(repo, "add", "b.txt")
    assert nsl.check(bash("git commit -m ok", repo)) is None
    (repo / "c.txt").write_text(LINK + "\n")
    git(repo, "add", "c.txt")
    assert nsl.check(bash("git commit --dry-run -m ok", repo)) is None
    git(repo, "rm", "-q", "--cached", "c.txt")
    git(repo, "rm", "-q", "a.txt")
    assert nsl.check(bash("git commit -m 'drop a'", repo)) is None


def test_commit_a_scans_tracked_changes_that_are_not_staged(repo):
    (repo / "a.txt").write_text("one\n" + TRAILER + "\nthree\n")
    assert nsl.check(bash("git commit -m ok", repo)) is None
    assert nsl.check(bash("git commit -am ok", repo)) == \
        "this commit would record a Claude-Session trailer in a.txt:2"
    assert nsl.check(bash("git commit --all -m ok", repo)) is not None


def test_commit_with_a_pathspec_scans_that_file(repo):
    (repo / "a.txt").write_text("one\ntwo\n" + LINK + "\n")
    assert nsl.check(bash("git commit -m ok a.txt", repo)) == \
        "this commit would record a link to a Claude Code session in a.txt:3"
    assert nsl.check(bash("git commit -m ok -- a.txt", repo)) is not None
    assert nsl.check(bash("git commit -m ok other.txt", repo)) is None


def test_an_add_on_the_same_line_is_scanned_before_it_runs(repo):
    (repo / "d.txt").write_text(LINK + "\n")
    expected = "this commit would record a link to a Claude Code session in d.txt:1"
    assert nsl.check(bash("git add d.txt && git commit -m ok", repo)) == expected
    assert nsl.check(bash("git add -A && git commit -m ok", repo)) == expected
    assert nsl.check(bash("git add . && git commit -m ok", repo)) == expected
    assert nsl.check(bash("git add d.txt\ngit commit -m ok", repo)) == expected
    assert nsl.check(bash("git add -n d.txt && git commit -m ok", repo)) is None
    assert nsl.check(bash("git add other.txt && git commit -m ok", repo)) is None
    (repo / "d.txt").unlink()
    (repo / "a.txt").write_text("one\ntwo\nthree\n" + FAKE_ID + "\n")
    assert nsl.check(bash("git add a.txt && git commit -m ok", repo)) == \
        "this commit would record the id of a real Claude session in a.txt:4"
    assert nsl.check(bash("git add -u && git commit -m ok", repo)) is not None


def test_shapes_the_shell_reads_differently_from_a_plain_split(repo):
    (repo / "a.txt").write_text("one\n" + LINK + "\nthree\n")
    expected = "this commit would record a link to a Claude Code session in a.txt:2"
    assert nsl.check(bash("git commit \\\n  -am ok", repo)) == expected
    assert nsl.check(bash("git commit -m ok \\\n  -a", repo)) == expected
    assert nsl.check(bash("git commit -m ok \\\n  -- a.txt", repo)) == expected
    assert nsl.check(bash("if true; then git commit -am ok; fi", repo)) == expected
    assert nsl.check(bash("! git commit -am ok || true", repo)) == expected
    assert nsl.check(bash("git commit -S -am ok", repo)) == expected
    # a line that cannot be read as words still gets what is staged and what -a takes scanned
    assert nsl.check(bash("git commit -am ok  # don't", repo)) == expected
    assert nsl.check(bash("timeout 60 git commit -am ok", repo)) == expected
    assert nsl.check(bash('bash -c "git commit -am ok"', repo)) == expected
    assert nsl.check(bash("echo 'git commit' > note.txt", repo)) is None
    (repo / "d.txt").write_text(LINK + "\n")
    cmd = "cat > n.md <<'EOF'\nit's fine\nEOF\ngit add d.txt && git commit -m ok"
    assert nsl.check(bash(cmd, repo)) == "this commit would record a link to a Claude Code session in d.txt:1"
    assert nsl.check(bash("git add \\\n  d.txt && git commit -m ok", repo)) is not None


def test_a_first_commit_and_a_file_marked_binary_are_scanned(tmp_path, repo):
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q")
    (fresh / "f.txt").write_text("clean\n")
    git(fresh, "add", "f.txt")
    (fresh / "f.txt").write_text("clean\n" + LINK + "\n")
    assert nsl.check(bash("git commit -am ok", fresh)) == \
        "this commit would record a link to a Claude Code session in f.txt:2"
    assert nsl.check(bash("git commit -m ok f.txt", fresh)) is not None
    (repo / ".gitattributes").write_text("*.txt -diff\n")
    (repo / "b.txt").write_text("fine\n" + LINK + "\n")
    git(repo, "add", ".gitattributes", "b.txt")
    assert nsl.check(bash("git commit -m ok", repo)) == \
        "this commit would record a link to a Claude Code session in b.txt:2"
    (repo / "u.txt").write_bytes(("x\n" + LINK + "\n").encode("utf-16-le"))
    git(repo, "add", "u.txt")
    assert ("a link to a Claude Code session", "u.txt", 2) in nsl.commit_content("git commit -m ok", str(repo))


def test_a_file_named_by_a_session_id_is_refused_without_printing_it(repo):
    (repo / "notes").mkdir()
    (repo / "notes" / f"{FAKE_ID}.md").write_text("plain\n")
    git(repo, "add", ".")
    why = nsl.check(bash("git commit -m ok", repo))
    assert why == "this commit would record the id of a real Claude session in notes/<session id>.md"
    assert FAKE_ID not in why


def test_an_add_in_another_repository_is_not_this_commits(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    (other / "e.txt").write_text(LINK + "\n")
    assert nsl.check(bash(f"git -C {other} add e.txt && git commit -m ok", repo)) is None


def test_the_repository_is_found_through_C_and_cd(repo, tmp_path, monkeypatch):
    (repo / "b.txt").write_text(LINK + "\n")
    git(repo, "add", "b.txt")
    expected = "this commit would record a link to a Claude Code session in b.txt:1"
    assert nsl.check(bash(f"git -C {repo} commit -m ok", tmp_path)) == expected
    assert nsl.check(bash(f"cd {repo} && git commit -m ok", tmp_path)) == expected
    assert nsl.check(bash(f"git -C {repo} -c user.name=t commit -m ok", tmp_path)) == expected
    assert nsl.check(bash(f"GIT_X=1 nohup git -C {repo} commit -m ok 2>&1 | cat", tmp_path)) == expected
    assert nsl.check(bash(f"git -C {repo} commit -C HEAD", tmp_path)) == expected
    monkeypatch.setenv("HOME", str(tmp_path))
    assert nsl.check(bash("git -C ~/repo commit -m ok", tmp_path)) == expected


def test_a_hidden_commit_is_scanned_in_the_folder_the_line_moved_to(repo, tmp_path):
    (repo / "a.txt").write_text("one\n" + LINK + "\nthree\n")
    clean = tmp_path / "clean"
    clean.mkdir()
    git(clean, "init", "-q")
    expected = "this commit would record a link to a Claude Code session in a.txt:2"
    assert nsl.check(bash(f"cd {repo} && bash -c 'git commit -am ok'", clean)) == expected
    assert nsl.check(bash(f"cd {repo} && rtk bypass git commit -am ok", clean)) == expected
    assert nsl.check(bash(f"cd {clean} && bash -c 'git commit -am ok'", repo)) is None


def test_a_cd_inside_a_shell_string_counts_and_a_doubt_reads_both(repo, tmp_path):
    (repo / "a.txt").write_text("one\n" + LINK + "\nthree\n")
    clean = tmp_path / "clean"
    clean.mkdir()
    git(clean, "init", "-q")
    expected = "this commit would record a link to a Claude Code session in a.txt:2"
    assert nsl.check(bash(f"cd {clean} && bash -c 'cd {repo} && git commit -am ok'", clean)) == expected
    assert nsl.check(bash(f"cd {repo} && bash -c 'cd {clean} && git commit -am ok'", repo)) is None
    assert nsl.check(bash(f"cd {clean} && bash -c \"git commit -am 'ok\"", repo)) == expected


def test_outside_a_repository_or_in_a_missing_folder_the_call_goes_through(tmp_path):
    (tmp_path / "x.txt").write_text(LINK + "\n")
    assert nsl.check(bash("git commit -m ok", tmp_path)) is None
    assert nsl.check(bash("git -C /no/such/folder commit -m ok", tmp_path)) is None
    assert nsl.check(bash("git -C /no/such/folder add x && git commit -m ok", tmp_path)) is None


def test_commit_lines_gives_every_line_once_for_another_check(repo):
    (repo / "b.txt").write_text("alpha\nbeta\n")
    git(repo, "add", "b.txt")
    (repo / "a.txt").write_text("one\ntwo\nthree\nfour\n")
    rows = nsl.commit_lines("git add a.txt && git commit -am ok", str(repo))
    assert rows == [("a.txt", 4, "four"), ("b.txt", 1, "alpha"), ("b.txt", 2, "beta")]


# --- the rest of the tool call --------------------------------------------------------------------

def test_the_command_text_and_the_files_it_names_are_still_checked(repo, tmp_path):
    assert nsl.check(bash(f"git commit -m '{LINK}'", repo)) == \
        "this would put a link to a Claude Code session into git, GitHub or a file"
    assert nsl.check(bash(f"echo {LINK}", tmp_path)) is not None
    assert nsl.check(bash(f"git commit -m 'see {FAKE_ID}'", repo)) == \
        "this would put the id of a real Claude session into git, GitHub or a file"
    assert nsl.check(bash(f"git -C {repo} commit -m 'see {FAKE_ID}'", tmp_path)) is not None
    assert nsl.check(bash(f"gh pr create --body 'see {FAKE_ID}'", repo)) is not None
    assert nsl.check(bash(f"ls /tmp/{FAKE_ID}/", repo)) is None
    assert nsl.check(bash(f"git commit -m ok /tmp/{FAKE_ID}/f.txt", tmp_path)) is None
    (repo / "msg.txt").write_text("subject\n\n" + TRAILER + "\n")
    assert nsl.check(bash(f"git -C {repo} commit -F msg.txt", tmp_path)) == \
        "this would put a Claude-Session trailer from msg.txt into git or GitHub"
    (tmp_path / "body.md").write_text("body with " + FAKE_ID + "\n")
    assert nsl.check(bash("gh pr create --title t --body-file body.md", tmp_path)) is not None
    assert nsl.check(bash("gh pr create --title t --body-file=body.md", tmp_path)) is not None
    (tmp_path / "plain.md").write_text("nothing here\n")
    assert nsl.check(bash("gh pr create --title t --body-file plain.md", tmp_path)) is None


def test_writes_and_github_calls(repo, tmp_path):
    def write(path, content):
        return {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}}
    assert nsl.check(write(repo / "n.md", "see " + FAKE_ID)) is not None
    assert nsl.check(write(tmp_path / "n.md", "see " + FAKE_ID)) is None
    assert nsl.check(write(tmp_path / "n.md", LINK)) is not None
    assert nsl.check(write(repo / "n.md", "plain")) is None
    gh = {"tool_name": "mcp__github__create_issue", "tool_input": {"title": "t", "body": "see " + FAKE_ID}}
    assert nsl.check(gh) is not None
    assert nsl.check({"tool_name": "Read", "tool_input": {"file_path": str(repo / "n.md")}}) is None


def test_main_exit_codes_and_message(repo, monkeypatch, capsys):
    (repo / "b.txt").write_text("fine\n" + FAKE_ID + "\n")
    git(repo, "add", "b.txt")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("git commit -m ok", repo))))
    assert nsl.main() == 2
    err = capsys.readouterr().err
    assert "Blocked" in err and "b.txt:2" in err and "Remove it" in err
    assert FAKE_ID not in err and FAKE_ID[:8] not in err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("git status", repo))))
    assert nsl.main() == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert nsl.main() == 0


def test_the_cli_offers_the_hook(repo, monkeypatch):
    assert "claude-ops hook no-session-links" in json.dumps(cli.HOOKS["PreToolUse"])
    assert cli.HOOKS["PreToolUse"][0]["matcher"] == "Bash|Write|Edit|MultiEdit|mcp__github__.*"
    (repo / "b.txt").write_text(LINK + "\n")
    git(repo, "add", "b.txt")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("git commit -m ok", repo))))
    assert cli.main(["hook", "no-session-links"]) == 2


def test_a_push_stops_a_commit_a_script_made(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q")
    git(r, "remote", "add", "origin", str(bare))
    (r / "a.txt").write_text("one\n")
    git(r, "add", "a.txt")
    git(r, "commit", "-qm", "first")
    git(r, "push", "-q", "-u", "origin", "HEAD")
    assert nsl.check(bash("git push", r)) is None
    (r / "diag.txt").write_text("found " + FAKE_ID + "\n")     # a script writes, adds and commits it
    git(r, "add", "diag.txt")
    git(r, "commit", "-qm", "diagnostics")
    why = nsl.check(bash("git push", r))
    assert why == "this push would publish the id of a real Claude session in diag.txt:1"
    assert FAKE_ID not in why
    git(r, "reset", "-q", "--hard", "HEAD~1")
    git(r, "commit", "-q", "--allow-empty", "-m", "see " + LINK)
    assert nsl.check(bash("git push", r)) == "this push would publish a link to a Claude Code session in a commit message"


def test_an_escape_before_an_id_does_not_hide_it(repo):
    assert nsl.check(bash("git commit -m $'subject\\n" + FAKE_ID + "'", repo)) is not None


def test_redact_removes_links_trailers_and_real_ids_only():
    text = f"see {LINK}\n{TRAILER}\nchat {FAKE_ID} item {OTHER_ID}"
    out = nsl.redact(text)
    assert LINK not in out and TRAILER not in out and FAKE_ID not in out
    assert OTHER_ID in out                       # not a transcript on this machine, so kept
    assert out.count(nsl.REDACTED) == 3
    assert nsl.redact("") == "" and nsl.redact("plain words") == "plain words"


def test_a_link_in_a_file_the_command_names_says_the_file_is_read_before_the_command_runs(tmp_path, monkeypatch,
                                                                                          capsys):
    (tmp_path / "body.md").write_text("see " + LINK + "\n")
    why, note = nsl.review(bash("gh pr create --title t --body-file body.md", tmp_path))
    assert "from body.md" in why and note.startswith("That text was read from body.md as it is now")
    _, note = nsl.review(bash("sed -i '' 's/see/look at/' body.md && gh pr create --title t --body-file body.md",
                              tmp_path))
    assert note.startswith("This command also writes body.md, but the check reads body.md as it is now")
    # words of the line itself name the step that holds them. A step that only sends gets no way round
    assert nsl.review(bash(f"gh pr create --body 'see {FAKE_ID}'", tmp_path))[1] == "It stands in the words of `gh`"
    why, note = nsl.review(bash(f"unknown-tool {FAKE_ID}; gh pr close 7 --comment done", tmp_path))
    assert why and note == ("It stands in the words of `unknown-tool`. When that step publishes nothing, run it in "
                            "a call of its own")
    assert FAKE_ID not in why + note
    monkeypatch.setattr(nsl.commandline, "parse", lambda command: 1 / 0)
    assert nsl.holders(f"unknown-tool {FAKE_ID}") == ""                          # the refusal never rests on this sentence
    monkeypatch.undo()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bash("gh pr create --title t --body-file body.md",
                                                                   tmp_path))))
    assert nsl.main() == 2
    err = capsys.readouterr().err
    assert err.rstrip().endswith("Remove it. That text was read from body.md as it is now, before the command "
                                 "runs. Change body.md in a call of its own, then send the command again.")


# --- a path that only names a file the command sends is not text that is sent ------------------------

API = "gh api repos/example-owner/thing/issues/1/comments"
ISSUE = "gh issue comment 1 -R example-owner/thing"


@pytest.fixture
def sent(tmp_path):
    """A folder named for an id that holds a clean file, and a plain folder whose file holds the id."""
    named = tmp_path / f"scratch-{FAKE_ID}"
    named.mkdir()
    (named / "clean.md").write_text("A plain reply.\n")
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "with-id.md").write_text(f"see {FAKE_ID}\n")
    return named, plain


@pytest.mark.parametrize("template", [
    API + " -F body=@{named}/clean.md",                       # a field read from a file
    ISSUE + " --body-file {named}/clean.md",                  # a body file
    ISSUE + " --body-file={named}/clean.md",
    "gh release create v1 -R example-owner/thing --notes-file {named}/clean.md",
    API + " --input {named}/clean.md",                        # a request body file
])
def test_an_id_only_in_the_path_of_a_sent_file_is_not_refused(sent, tmp_path, template):
    named, _plain = sent
    assert nsl.check(bash(template.format(named=named), tmp_path)) is None


@pytest.mark.parametrize("template", [
    API + " -F body=@{plain}/with-id.md",
    ISSUE + " --body-file {plain}/with-id.md",
    ISSUE + " --body-file={plain}/with-id.md",
    "gh release create v1 -R example-owner/thing --notes-file {plain}/with-id.md",
    API + " --input {plain}/with-id.md",
    ISSUE + " -F {plain}/with-id.md",
])
def test_an_id_inside_any_file_the_command_sends_is_refused(sent, tmp_path, template):
    _named, plain = sent
    assert nsl.check(bash(template.format(plain=plain), tmp_path)) is not None


@pytest.mark.parametrize("template", [
    'D={plain}; ' + ISSUE + ' --body-file "$D/with-id.md"',
    "D={plain}; " + ISSUE + " --body-file=$D/with-id.md",
    "D={plain}\n" + ISSUE + " -F ${{D}}/with-id.md",
    "export D={plain} && gh release create v1 -R example-owner/thing --notes-file $D/with-id.md",
    "D={plain}; " + API + " -F body=@$D/with-id.md",
    "D={plain}; " + API + " --input $D/with-id.md",
    "D={plain}; git commit -F $D/with-id.md",
    "D={plain}; git commit -aF $D/with-id.md",
    "D={plain}; git tag v1 --file=$D/with-id.md",
    "D={plain}; M=$D/with-id.md; git commit -F $M",
])
def test_a_sent_file_named_through_a_variable_of_the_line_is_read(sent, tmp_path, template):
    named, plain = sent
    assert nsl.check(bash(template.format(plain=plain), tmp_path)) is not None
    # the same line with a clean file in a folder named for an id is let through: that name is not sent
    clean = template.format(plain=named).replace("with-id.md", "clean.md")
    assert nsl.check(bash(clean, tmp_path)) is None


@pytest.mark.parametrize("template", [
    API + " -f body={named}/clean.md",                        # -f sends the path itself as text
    API + " -f body=@{named}/clean.md",                       # raw text, so the @ and the path go as typed
    API + " -f body=" + FAKE_ID,
    API + " -F body=" + FAKE_ID,                              # no @, so it is text too
    "bash -c \"" + API + " -f body={named}/clean.md\"",       # hidden in a shell string, nothing is left out
])
def test_an_id_typed_as_text_is_still_refused(sent, tmp_path, template):
    named, _plain = sent
    assert nsl.check(bash(template.format(named=named), tmp_path)) is not None


def test_a_path_named_by_cd_is_still_allowed_and_the_same_name_as_text_is_not(sent, tmp_path):
    named, _plain = sent
    assert nsl.check(bash(f"cd {named} && {ISSUE} --body-file clean.md", tmp_path)) is None
    # the same path typed as a file and as a field: only the file's place is left out
    both = f"{API} -F body=@{named}/clean.md -f note={named}/clean.md"
    assert nsl.check(bash(both, tmp_path)) is not None


# --- a step that only reads, beside one that publishes -----------------------------------------------

@pytest.mark.parametrize("line", [
    "cat {named}/clean.md; gh pr view 7 --json state",
    "tail -5 {named}/clean.md; gh api repos/example-owner/thing/pulls/7 --jq .state",
    "tail -5 {named}/clean.md; " + ISSUE + " --body done",
    "echo {id}; " + ISSUE + " --body done",
    "gh pr view 7 --json state > {named}/state.json",
    "bash -c 'tail {named}/clean.md; gh pr view 7'",
    "grep -n 'gh pr create' {named}/clean.md",
    "cat {named}/clean.md | " + ISSUE + " --body-file -",
    "cat {plain}/with-id.md | grep -c see; " + ISSUE + " --body done",
    "cat {plain}/with-id.md > {named}/copy.md; git commit -m ok",
])
def test_an_id_in_a_step_that_publishes_nothing_is_not_refused(sent, repo, line):
    named, plain = sent
    assert nsl.check(bash(line.format(named=named, plain=plain, id=FAKE_ID), repo)) is None


@pytest.mark.parametrize("line", [
    "cat {plain}/with-id.md | " + ISSUE + " --body-file -",
    "cat {plain}/with-id.md | grep see | " + API + " --input -",
    "cat {plain}/with-id.md | " + API + " -F body=@-",
    ISSUE + " --body-file - < {plain}/with-id.md",
    "cat {plain}/with-id.md | git commit -F -",
    "cat {plain}/with-id.md | xargs " + ISSUE + " --body",
    ISSUE + " --body \"$(tail -1 {plain}/with-id.md)\"",
    "echo {id} | " + ISSUE + " --body-file -",
    "B='see {id}'; " + ISSUE + " --body \"$B\"",
    "for i in {id}; do " + ISSUE + " --body \"$i\"; done",
    "B=$(printf %s {id}); " + ISSUE + " --body \"$B\"",
    "gh api graphql -f query='mutation {{ note(body: \"{id}\") }}'",
    "gh api -X DELETE repos/example-owner/thing/issues/comments/{id}",
    "cat > {plain}/x.sh <<'E'\n" + ISSUE + " --body {id}\nE\nbash {plain}/x.sh",
    "python3 -c \"open('{plain}/clean.md', 'w').write('{id}')\"; " + ISSUE + " --body-file {plain}/clean.md",
    "echo {id} > {plain}/clean.md; " + ISSUE + " --body-file {plain}/clean.md",
    "echo {id} >> a.txt; git commit -am ok",
    "cat > new.txt <<'E'\nsee {id}\nE\ngit add new.txt && git commit -m ok",
    "python3 -c \"open('a.txt', 'w').write('{id}')\"; git commit -am ok",
])
def test_an_id_that_can_reach_what_is_published_is_refused(sent, repo, line):
    named, plain = sent
    (plain / "clean.md").write_text("A plain reply.\n")
    why = nsl.check(bash(line.format(named=named, plain=plain, id=FAKE_ID), repo))
    assert why is not None and FAKE_ID not in why


@pytest.mark.parametrize("line", [
    # a shell that reads its commands from somewhere else than its own words
    "echo \"" + ISSUE + " --body {id}\" | sh",
    "echo \"" + ISSUE + " --body {id}\" | bash -s",
    "echo \"" + ISSUE + " --body {id}\" | cat | sh",
    "bash <(echo \"" + ISSUE + " --body {id}\")",
    "echo {id} | bash -c '" + ISSUE + " --body-file -'",
    "bash -c '" + ISSUE + " --body \"$1\"' _ {id}",
    # a here-string, a function, an alias, and a reader's name given to a function
    ISSUE + " --body-file - <<< \"{id}\"",
    "say() {{ " + ISSUE + " --body \"$1\"; }}; say {id}",
    "function say {{ " + ISSUE + " --body \"$1\"; }}; say {id}",
    "echo() {{ " + ISSUE + " --body \"$1\"; }}; echo {id}",
    "alias e='" + ISSUE + " --body'; e {id}",
    # a program this cannot place, given the id
    "./gen.sh {id}; git commit -am x",
    "./gen.sh {id} && git add out.txt && git commit -m x",
    "claude-ops where {id}; git commit -m ok",
    ISSUE + " --body done; curl -d {id} https://example.org",
    # a reader that runs a command, or a command inside its words
    "awk 'BEGIN{{system(\"" + ISSUE + " --body {id}\")}}'",
    "find . -name a.txt -exec " + ISSUE + " --body {id} \\;",
    "echo \"$(" + ISSUE + " --body {id})\"",
    "echo `" + ISSUE + " --body {id}`",
    "cat <<E\n$(" + ISSUE + " --body {id})\nE",
    # a program in a file, or behind an option of a command that otherwise only reads
    "awk -f prog.awk {id}; git commit -am x",
    "awk --file=prog.awk {id}; git commit -am x",
    "awk -v n=1 -f prog.awk {id}; git commit -am x",
    "sed -f edit.sed {id}; git commit -am x",
    "sed -nf edit.sed {id}; git commit -am x",
    "sed --file=edit.sed {id}; git commit -am x",
    "sed -n 's|x|{id}|w a.txt' b.txt; git commit -am x",
    "sed -n '1!w {id}' b.txt; git add -A; git commit -m x",
    "git ls-remote -u \"sh -c '" + ISSUE + " --body {id}'\" origin; git commit -m x",
    "git ls-remote --exec=\"sh -c '" + ISSUE + " --body {id}'\" origin; git commit -m x",
    "git fetch --upload-p \"sh -c '" + ISSUE + " --body {id}'\" origin; git commit -m x",
    "git log --outp={id}.txt; git add -A; git commit -m x",
    "uniq b.txt -c {id}.txt; git add -A; git commit -m x",
    "echo {id} | uniq - a.txt; git commit -am x",
    "echo {id} | uniq -c - a.txt; git commit -am x",
    "echo {id} | uniq -- -b.txt a.txt; git commit -am x",
    # a variable, a group and a loop carry it on
    "M={id}; echo $M | " + ISSUE + " --body-file -",
    "export M={id}; " + ISSUE + " --body \"$(printenv M)\"",
    "GIT_AUTHOR_NAME={id} git commit -am x",
    "{{ echo {id}; echo x; }} | " + ISSUE + " --body-file -",
    "(echo {id}; echo x) > a.txt; git commit -am x",
    "for i in 1; do echo {id}; done > a.txt; git commit -am x",
    "exec 3>a.txt; echo {id} >&3; git commit -am x",
    # a file the line writes from a pipe, uploads, or names after it
    "echo {id} | tee a.txt; git commit -am x",
    "echo {id} | cat > a.txt; git commit -am x",
    "echo {id} > {plain}/n.txt; gh release create v1 {plain}/n.txt",
    "cp a.txt {id}.txt; git add {id}.txt; git commit -m x",
    # a name that is published
    "git commit -am x && git push origin HEAD:refs/heads/{id}",
    "gh label create {id}; " + ISSUE + " --body done",
])
def test_a_step_this_cannot_place_leaves_the_whole_line_to_be_judged(sent, repo, line):
    named, plain = sent
    why = nsl.check(bash(line.format(named=named, plain=plain, id=FAKE_ID), repo))
    assert why is not None and FAKE_ID not in why


@pytest.mark.parametrize("line", [
    "S={named}; tail $S/clean.md; gh pr view 7",
    "cd {named} && gh pr view 7 --json state",
    "tail {named}/clean.md; echo \"$(date)\"; gh pr checks 7",
    "for i in 1 2; do tail {named}/$i; done; gh pr view 7",
    "git -C {named} log --oneline | head -3; gh api repos/example-owner/thing/pulls/7 --jq .state",
    "./gen.sh {named}/clean.md; git commit -m ok",
    "sed -n -e '1,5p' -e '/warning/p' {named}/clean.md; gh pr view 7",
    "sed 's/the word/a|b/g; $d' {named}/clean.md | head -3; gh pr view 7",
    "awk -F: -v n=2 '{{print $1}}' {named}/clean.md; gh pr view 7",
    "git -C {named} fetch -q origin main; git -C {named} log -u -1; gh pr view 7",
])
def test_a_path_a_reading_step_names_is_not_refused(sent, repo, line):
    named, plain = sent
    assert nsl.check(bash(line.format(named=named, plain=plain, id=FAKE_ID), repo)) is None


def test_a_here_string_is_what_the_command_reads():
    from claude_ops.hooks import commandline as cl
    (cmd,) = cl.parse("cat <<< 'one line' | true")[:1]
    assert cmd["words"] == ["cat"] and cmd["heredoc"] == "one line\n"


# --- a path that becomes text ----------------------------------------------------------------------------

BECOMES_TEXT = [                            # what a reader sees holds the path, and the path holds the id
    "ls -d $D | gh pr comment 5 -R o/r -F -",
    "find $D -name '*.txt' | gh pr comment 5 -R o/r --body-file -",
    "wc -l $D/a.txt | git commit --allow-empty -F -",
    "grep -c x $D/a.txt $D/b.txt | gh issue comment 5 -R o/r -F -",
    "grep -rl x $D | gh issue comment 5 -R o/r -F -",
    "head -3 $D/a.txt $D/b.txt | gh pr comment 5 -R o/r -F -",
    "ls $D | sort | tail -3 | gh pr comment 5 -R o/r -F -",
    'gh pr comment 5 -R o/r --body "the log is at $D/a.txt"',
    'gh pr comment 5 -R o/r --body "$D/a.txt"',
    'gh api repos/o/r/issues/5/comments -f body="$D/a.txt"',
    'B=$(ls $D); gh pr comment 5 -R o/r --body "$B"',
    'gh pr comment 5 -R o/r --body "$(ls $D)"',
    'git commit --allow-empty -m "$(realpath $D/a.txt)"',
    'for f in $D/a.txt $D/b.txt; do gh pr comment 5 -R o/r --body "read $f"; done',
    "ls $D > body.md && gh pr comment 5 -R o/r -F body.md",
    "ls $D > /tmp/one.md; cat /tmp/one.md > /tmp/two.md; gh pr comment 5 -R o/r -F /tmp/two.md",
    "{ echo log; ls $D; } | gh pr comment 5 -R o/r -F -",
    "(echo log; ls $D) > body.md; gh pr comment 5 -R o/r -F body.md",
    "for f in a b; do ls $D/$f; done | gh pr comment 5 -R o/r -F -",
    'ls $D | while read f; do gh pr comment 5 -R o/r --body "$f"; done',
    "ls $D | tee body.md; gh pr comment 5 -R o/r -F body.md",
    "ls $D | xargs -I{} gh pr comment 5 -R o/r --body {}",
    "echo $D/a.txt >> notes.md && git add notes.md && git commit -m log",
    "cat $D/none.txt 2> body.md; gh pr comment 5 -R o/r -F body.md",
    "cat $D/none.txt 2>&1 | gh pr comment 5 -R o/r -F -",
    "bash -c 'ls " + "/tmp/{id} | gh pr comment 5 -R o/r -F -'",
    "./report $D/a.txt | gh pr comment 5 -R o/r -F -",       # a program nobody knows may print what it is given
    "cd $D && pwd | gh pr comment 5 -R o/r -F -",            # the folder it runs in, which no word of it names
    "cd $D && realpath a.txt | gh pr comment 5 -R o/r -F -",
    "cd $D && ./report | gh pr comment 5 -R o/r -F -",
    "git -C $D rev-parse --show-toplevel | gh pr comment 5 -R o/r -F -",
    "git -C $D log 2>&1 | gh pr comment 5 -R o/r -F -",
    "cat $D/none.txt |& gh pr comment 5 -R o/r -F -",        # errors that go with the output
    "cat $D/none.txt &> body.md; gh pr comment 5 -R o/r -F body.md",
    "cat $D/none.txt >& body.md; gh pr comment 5 -R o/r -F body.md",
    "cat $D 2>&1 | gh pr comment 5 -R o/r -F -",
    "awk '{print $1/0}' $D/a.txt 2>&1 | gh pr comment 5 -R o/r -F -",
    "sort -c $D/a.txt 2>&1 | gh pr comment 5 -R o/r -F -",
    "jq . $D/a.txt 2>&1 | gh pr comment 5 -R o/r -F -",
    "grep -c x $D/*.txt | gh pr comment 5 -R o/r -F -",      # one word that stands for several files
    "head -2 $D/*.txt | gh pr comment 5 -R o/r -F -",
    "tail -n 2 $D/{a,b}.txt | gh pr comment 5 -R o/r -F -",
    "grep word $D/bin.dat | gh pr comment 5 -R o/r -F -",    # "Binary file ... matches"
    "gh pr comment 5 -R o/r -F <(ls -d $D/*)",
    "gh pr comment 5 -R o/r -F - < <(ls -d $D/*)",
    "cat <(ls -d $D) | gh pr comment 5 -R o/r -F -",
    "cat <(ls -d $D) > body.md; gh pr comment 5 -R o/r -F body.md",
]
STAYS_A_PATH = [                            # the path only says where a file is
    "gh pr comment 5 -R o/r -F $D/a.txt",
    "gh pr comment 5 -R o/r --body-file=$D/a.txt",
    "gh api repos/o/r/issues/5/comments -F body=@$D/a.txt",
    "gh api repos/o/r/issues/5/comments --input $D/a.txt",
    "git commit --allow-empty -F $D/a.txt",
    "git commit --allow-empty -qF $D/a.txt",
    "cat $D/a.txt | gh pr comment 5 -R o/r -F -",
    "tail -3 $D/a.txt | gh pr comment 5 -R o/r -F -",
    "sed 's/x/y/' $D/a.txt > body.md && gh pr comment 5 -R o/r -F body.md",
    "gh pr comment 5 -R o/r -F - < $D/a.txt",
    "cp $D/a.txt notes.md && git add notes.md && git commit -m log",
    "ls $D; git commit --allow-empty -m plain",
    "git commit --allow-empty -m plain > $D/out.log 2>&1",
    "ls $D > $D/list.txt; git commit --allow-empty -m plain",
    "git commit --allow-empty -m plain; grep -c x $D/a.txt $D/b.txt | tail -1",
    "cd $D && cat a.txt | gh pr comment 5 -R o/r -F -",
    "cd $D && ls | gh pr comment 5 -R o/r -F -",
    "git -C $D log -1 --format=%s | gh pr comment 5 -R o/r -F -",
    "cat $D/a.txt 2>&1 | gh pr comment 5 -R o/r -F -",
    "cat $D/a.txt |& gh pr comment 5 -R o/r -F -",
    "cat $D/*.txt | gh pr comment 5 -R o/r -F -",
    "sort $D/a.txt | gh pr comment 5 -R o/r -F -",
    "grep -h x $D/*.txt | gh pr comment 5 -R o/r -F -",
    "tail -q -n 2 $D/a.txt $D/b.txt | gh pr comment 5 -R o/r -F -",
    "gh pr comment 5 -R o/r -F <(cat $D/a.txt)",
    "diff <(ls $D) <(ls $D/a.txt); git commit --allow-empty -m plain",
]


@pytest.fixture
def named_by_the_id(tmp_path):
    d = tmp_path / FAKE_ID
    d.mkdir()
    for n in "ab":
        (d / f"{n}.txt").write_text("plain words\n")
    (d / "bin.dat").write_bytes(b"\0 a word\n")
    return d


@pytest.mark.parametrize("line", BECOMES_TEXT)
def test_a_path_that_becomes_text_is_judged(repo, named_by_the_id, line):
    typed = line.replace("/tmp/{id}", str(named_by_the_id))
    for command in {typed.replace("$D", str(named_by_the_id)), typed if "$D" not in typed else f"D={named_by_the_id}; {typed}"}:
        why = nsl.check(bash(command, repo))
        assert why and FAKE_ID not in why, command.replace(FAKE_ID, "<id>")


@pytest.mark.parametrize("line", STAYS_A_PATH)
def test_a_path_that_only_names_a_file_goes_through(repo, named_by_the_id, line):
    for command in (line.replace("$D", str(named_by_the_id)), f"D={named_by_the_id}; {line}"):
        assert nsl.check(bash(command, repo)) is None, command.replace(FAKE_ID, "<id>")


def test_one_variable_is_free_as_a_file_and_judged_as_text(repo, named_by_the_id):
    line = f"D={named_by_the_id}; gh pr comment 5 -R o/r "
    assert nsl.check(bash(line + "-F $D/a.txt", repo)) is None
    assert nsl.check(bash(line + '--body "see $D/a.txt"', repo))


GIVEN_BY = [                                # how a line may come to the name of the file it sends
    "for f in $K/m.txt; do gh pr comment 5 -R o/r -F $f; done",
    "for f in $K/ok.txt $K/m.txt; do gh pr comment 5 -R o/r --body-file ${f}; done",
    "for f in $K/*.txt; do gh api repos/o/r/issues/5/comments -F body=@$f; done",
    "for n in m; do gh pr comment 5 -R o/r -F $K/$n.txt; done",
    "F=$(ls $K/m.txt); gh pr comment 5 -R o/r -F $F",
    'F="$(ls -t $K/*.txt | head -1)"; git commit --allow-empty -F "$F"',
    "ls $K | while read f; do gh pr comment 5 -R o/r -F $K/$f; done",
    "read F <<< $K/m.txt; gh pr comment 5 -R o/r -F $F",
    "gh pr comment 5 -R o/r -F ${F:-$K/m.txt}",
    "F=$K/m.txt; gh pr comment 5 -R o/r -F ${F:-none}",
    "for f in $K/*.txt; do git commit --allow-empty -qF $f; done",
]


@pytest.mark.parametrize("line", GIVEN_BY)
def test_a_sent_file_named_by_a_loop_an_output_or_a_default_is_read(repo, tmp_path, line):
    k = tmp_path / "k"
    k.mkdir()
    (k / "ok.txt").write_text("plain words\n")
    (k / "m.txt").write_text(f"see {FAKE_ID}\n")
    line = line.replace("$K", str(k))
    why = nsl.check(bash(line, repo))
    assert why and FAKE_ID not in why
    (k / "m.txt").write_text("plain words too\n")
    assert nsl.check(bash(line, repo)) is None


HANDED_OVER = [                             # how the text of a file may reach the command that sends it
    "gh pr comment 5 -R o/r -F - < $K/m.txt",
    "cat $K/m.txt | gh pr comment 5 -R o/r -F -",
    "cat $K/ok.txt $K/m.txt | gh pr comment 5 -R o/r --body-file -",
    "cat < $K/m.txt | tee copy.md | gh pr comment 5 -R o/r -F -",
    "gh api repos/o/r/issues/5/comments --input - < $K/m.txt",
    "gh api repos/o/r/issues/5/comments -F body=@- < $K/m.txt",
    "git commit --allow-empty -F - < $K/m.txt",
    "F=$K/m.txt; gh pr comment 5 -R o/r -F - < $F",
    "for f in $K/*.txt; do gh pr comment 5 -R o/r -F - < $f; done",
    'for f in $K/*.txt; do git commit --allow-empty -F - < "${f}"; done',
    "for f in $K/*.txt; do cat $f | gh pr comment 5 -R o/r -F -; done",
    "F=$(ls $K/m.txt); gh pr comment 5 -R o/r -F - < $F",
    # a shell the line starts with a line of its own
    "bash -c 'gh pr comment 5 -R o/r -F $K/m.txt'",
    "sh -lc 'cd $K && gh pr comment 5 -R o/r -F m.txt'",
    "cd $K; bash -c 'gh pr comment 5 -R o/r -F m.txt'",
    "bash -c 'git commit --allow-empty -F $K/m.txt'",
    "zsh -c 'gh pr comment 5 -R o/r -F - < $K/m.txt'",
    'eval "gh pr comment 5 -R o/r -F $K/m.txt"',
    'F=$K/m.txt; bash -c "gh pr comment 5 -R o/r -F $F"',
    "F=$K/ok.txt; bash -c 'F=$K/m.txt; gh pr comment 5 -R o/r -F $F'",
    "bash -c 'gh pr comment 5 -R o/r -F \"$1\"' _ $K/m.txt",
    "bash -c 'for f in $K/*.txt; do gh pr comment 5 -R o/r -F $f; done'",
    'for f in $K/*.txt; do bash -c "gh pr comment 5 -R o/r -F $f"; done',
    "bash -c \"bash -c 'gh pr comment 5 -R o/r -F $K/m.txt'\"",
    "bash -s <<'END'\ngh pr comment 5 -R o/r -F $K/m.txt\nEND",
    # a value joined to its option
    "gh pr comment 5 -R o/r -F$K/m.txt",
    "gh pr comment 5 -R o/r -F=$K/m.txt",
    "gh pr merge 5 -R o/r -m -F$K/m.txt",
    "gh api repos/o/r/issues/5/comments --input=$K/m.txt",
    "gh api repos/o/r/issues/5/comments -Fbody=@- < $K/m.txt",
    "gh api repos/o/r/issues/5/comments --field=body=@$K/m.txt",
    # standard input by its other names, and given in other ways
    "gh pr comment 5 -R o/r -F /dev/stdin < $K/m.txt",
    "cat $K/m.txt | git commit --allow-empty -F /dev/fd/0",
    "exec < $K/m.txt; gh pr comment 5 -R o/r -F -",
    'gh pr comment 5 -R o/r -F - <<< "$(cat $K/m.txt)"',
    "gh pr comment 5 -R o/r -F - <<END\n$(cat $K/m.txt)\nEND",
    "gh pr comment 5 -R o/r -F <(cat $K/m.txt)",
    "F=$K/m.txt; gh pr comment 5 -R o/r -F - < <(cat $F)",
    # what a group prints, and the folder it prints from
    "(cd $K && cat m.txt) | gh pr comment 5 -R o/r -F -",
    "(cd $K && cat < m.txt) | gh pr comment 5 -R o/r -F -",
    "(cat $K/m.txt; echo end) | gh pr comment 5 -R o/r -F -",
    "{ cat $K/m.txt; echo end; } | gh pr comment 5 -R o/r -F -",
    "for f in a; do (cat $K/m.txt); echo end; done | gh pr comment 5 -R o/r -F -",
    "while read l; do echo $l; done < $K/m.txt | gh pr comment 5 -R o/r -F -",
    # a program that prints its files
    "cat - $K/ok.txt < $K/m.txt | gh pr comment 5 -R o/r -F -",
    "cat $K/ok.txt | paste - $K/m.txt | gh pr comment 5 -R o/r -F -",
    "cat $K/m.txt | awk -f p.awk | gh pr comment 5 -R o/r -F -",
    "sed -n 1p $K/m.txt | sort | git commit --allow-empty -F -",
    # a name that a loop reads
    "while read f; do gh pr comment 5 -R o/r -F $f; done < <(ls $K/m.txt)",
    "while read f; do gh pr comment 5 -R o/r -F - < $f; done <<< $K/m.txt",
]


@pytest.mark.parametrize("line", HANDED_OVER)
def test_a_file_handed_over_or_sent_by_an_inner_shell_is_read(repo, tmp_path, line):
    test_a_sent_file_named_by_a_loop_an_output_or_a_default_is_read(repo, tmp_path, line)
    # this hook has a second reading of the line, and the hooks that judge the words of a text have only this one
    (tmp_path / "k" / "m.txt").write_text("the words of the file\n")
    assert any("the words of the file" in text for _where, _target, text, _source
               in commandline.published_from(line.replace("$K", str(tmp_path / "k")), str(repo)))


@pytest.mark.parametrize("line", [
    "for f in $K/*.txt; do wc -l < $f; done; git commit --allow-empty -m plain",
    "cat $K/m.txt | wc -l; gh pr comment 5 -R o/r -F $K/ok.txt",
    "bash -c 'wc -l $K/m.txt'; git commit --allow-empty -m plain",
    "gh pr comment 5 -R o/r -F - <<'END' < $K/ok.txt\nplain\nEND",
    "cat $K/m.txt; gh pr comment 5 -R o/r -F -; gh pr comment 6 -R o/r -F $K/ok.txt",
    "(cat $K/m.txt; echo end); gh pr comment 5 -R o/r -F -; gh pr comment 6 -R o/r -F $K/ok.txt",
    "exec < $K/m.txt; echo plain | gh pr comment 5 -R o/r -F -",
    'gh pr comment 5 -R o/r --body "-F$K/m.txt"',
])
def test_a_file_that_is_only_read_beside_what_is_sent_goes_through(repo, tmp_path, line):
    k = tmp_path / "k"
    k.mkdir()
    (k / "ok.txt").write_text("plain words\n")
    (k / "m.txt").write_text(f"see {FAKE_ID}\n")
    assert nsl.check(bash(line.replace("$K", str(k)), repo)) is None


@pytest.mark.parametrize("line, times", [
    ("for f in $K/*.txt; do wc -l $f; done; git commit --allow-empty -m plain", 0),
    ('for f in $K/*.txt; do gh pr comment 5 -R o/r --body "read $f"; done', 0),
    ("for f in $K/*.txt; do wc -l $f; done; git commit --allow-empty -F $K/0.txt", 0),
    ("for f in $K/*.txt; do cat $f > $K/x; done; git commit --allow-empty -m plain", 0),
    ("for f in $K/*.txt; do gh pr comment 5 -R o/r -F $f; done", 9),
])
def test_only_the_values_that_name_a_sent_file_are_followed(repo, tmp_path, line, times):
    """The line is read again for each value, so a loop over many files beside a commit would cost a second."""
    k = tmp_path / "k"
    k.mkdir()
    for n in range(8):
        (k / f"{n}.txt").write_text("plain\n")
    assert len(commandline._with_each_value(line.replace("$K", str(k)), str(repo))) == times


def test_a_loop_over_the_lines_of_a_file_names_the_files_it_sends(repo, tmp_path):
    (tmp_path / "m.txt").write_text(f"see {FAKE_ID}\n")
    (tmp_path / "names").write_text(f"{tmp_path}/m.txt\n")
    for line in ("while read f; do gh pr comment 5 -R o/r -F $f; done < $K/names",
                 "cat $K/names | while read f; do gh pr comment 5 -R o/r -F $f; done"):
        assert nsl.check(bash(line.replace("$K", str(tmp_path)), repo)), line


def test_an_inner_shell_whose_file_is_read_does_not_excuse_one_that_is_not(repo, named_by_the_id):
    """The text an `ssh` runs is read by nobody, so a path in it may be text that is sent. A file that the shell beside
    it sends was read, and that says nothing about the other."""
    (repo / "n.txt").write_text("plain\n")
    assert nsl.check(bash(f"bash -c 'gh pr comment 5 -F n.txt'; ssh h 'gh pr comment 5 -b {named_by_the_id}/a.txt'", repo))


PRINTS_NO_TEXT = [
    "wc -l $K/m.txt | gh pr comment 5 -R o/r -F -",
    "(cat $K/m.txt | wc -l) | gh pr comment 5 -R o/r -F -",
    "cat $K/m.txt; (cd /) | gh pr comment 5 -R o/r -F -",
    "cat $K/m.txt | cat /dev/null | gh pr comment 5 -R o/r -F -",      # a cat that names a file reads nothing else
]


@pytest.mark.parametrize("line", PRINTS_NO_TEXT)
def test_a_program_that_prints_none_of_a_files_text_hands_none_on(repo, tmp_path, line):
    (tmp_path / "m.txt").write_text("the words of the file\n")
    assert [t for _w, _t, t, _s in commandline.published_from(line.replace("$K", str(tmp_path)), str(repo))] == [""]


def test_a_typed_text_keeps_what_looks_like_a_command_read_as_a_file(repo):
    texts = commandline.published_from('gh pr comment 5 -R o/r -b "one <(two words) three"', str(repo))
    assert [t for _w, _t, t, _s in texts] == ["one <(two words) three"]


def test_a_named_pipe_is_not_opened(repo, tmp_path):
    """Opening one waits until somebody writes into it, and the check would run out of its time."""
    os.mkfifo(tmp_path / "pipe")
    read = []
    line = f"gh pr comment 5 -R o/r -F {tmp_path}/pipe"
    asking = threading.Thread(target=lambda: read.append(nsl.check(bash(line, repo))), daemon=True)
    asking.start()
    asking.join(20)
    assert len(read) == 1 and "cannot be read" in read[0]


def test_a_text_no_check_can_read_is_not_sent_even_when_only_a_program_knows_its_name(repo):
    """It went through until a file nobody can read was refused. What the line itself writes there is read."""
    why, note = nsl.review(bash("F=$(mktemp); date > $F; gh pr comment 5 -R o/r -F $F", repo))
    assert "cannot be read" in why and "full name" in note
    assert nsl.check(bash("F=$(mktemp); echo 'a plain text' > $F; gh pr comment 5 -R o/r -F $F", repo)) is None


@pytest.mark.parametrize("reads", [
    "gh pr checks 604 --repo example-owner/thing", "gh pr view 7", "gh --repo example-owner/thing pr list",
    "gh release view v1", "gh api repos/example-owner/thing/pulls/7",
])
def test_an_id_beside_a_gh_call_that_only_reads_goes_through(reads, tmp_path):
    """The output file of a background job stands in a folder named after the session, and a chat reads it beside the
    check it waits for, with whatever program."""
    assert nsl.check(bash(f"{reads}; cat /tmp/x/{FAKE_ID}/tasks/a.output; psql -c 'select 1'", str(tmp_path))) is None


@pytest.mark.parametrize("line", [
    "gh pr view 7; gh pr comment 7 --body {id}",
    "gh pr view 7; bash -c 'gh pr comment 7 --body {id}'",
    "gh pr view 7; ./gh-helper gh issue create --body {id}",
    "gh api repos/a/b/issues -f body={id}",
    "gh pr view 7; echo 'gh pr comment 7 --body {id}' | sh",
    "gh pr checks 7; git commit --allow-empty -m {id}",
    "gh pr view 7; X={id}; gh -R a/b pr comment 7 --body \"$X\"",
    "X={id}; gh -R a/b pr comment 7 --body \"$X\"",
    "gh pr view 7; echo {id} | gh -R a/b pr comment 7 -F -",
    "echo {id} | gh --repo a/b pr comment 7 -F -",
    "gh pr view 7; gh gist create -d {id} f",
    "gh pr view 7; gh workflow run x -f a={id}",
])
def test_an_id_a_writing_call_can_send_is_still_refused(line, tmp_path):
    assert nsl.check(bash(line.format(id=FAKE_ID), str(tmp_path)))


@pytest.mark.parametrize("line, reads", [
    ("gh pr view 7; gh api repos/a/b/pulls/7", True),
    ("gh api repos/a/b/issues -f body=x", False),            # a field makes the call a write
    ("gh api -X DELETE repos/a/b/issues/7", False),
    ("gh pr view 7; gh pr comment 7 --body x", False),
    ("gh pr view 7; echo 'gh pr comment 7' | sh", False),    # one that stands in a text is no command of the line
    ("gh -R a/b pr view 7; gh run view 5 --log; /opt/bin/gh pr checks 7 --repo a/b", True),
    ("gh pr view 7; gh -R a/b pr comment 7", False),
    ("gh pr view 7; gh workflow run x", False),
    ("gh pr view 7; gh own-extension view 7", False),
    ("gh pr view 7; ls gh-pages x.gh", True),               # a name that only holds the letters is no gh
])
def test_a_line_only_reads_when_each_gh_call_in_it_does(line, reads):
    assert commandline.gh_only_reads(line, "/") is reads


# --- a body nobody can read before the command runs -----------------------------------------------

GH_ISSUE = "gh issue create --repo octo/hello --title t "
SENDS = [
    GH_ISSUE + "--body-file {}",
    GH_ISSUE + "--body-file={}",
    "gh release create v1 --repo octo/hello --notes-file {}",
    "gh api repos/octo/hello/issues -F body=@{}",
    "gh api repos/octo/hello/issues --field body=@{}",
    "gh api repos/octo/hello/issues --input {}",
    "curl -X POST https://api.github.com/repos/octo/hello/issues --data-binary @{}",
    "curl https://api.github.com/repos/octo/hello/issues -d @{}",
    "curl https://api.github.com/repos/octo/hello/issues -d@{}",
    "curl --json @{} https://api.github.com/repos/octo/hello/issues",
    "curl --data-urlencode body@{} https://api.github.com/repos/octo/hello/issues",
    "curl -F 'body=@{};type=text/plain' https://api.github.com/repos/octo/hello/issues",
    "curl -T {} 'https://uploads.github.com/repos/octo/hello/releases/1/assets?name=a'",
]


@pytest.mark.parametrize("line", SENDS)
def test_a_sent_file_is_judged_by_its_text_and_refused_when_it_cannot_be_read(line, tmp_path):
    (tmp_path / "clean.md").write_text("a plain text")
    (tmp_path / "leak.md").write_text("see " + FAKE_ID)
    assert nsl.review(bash(line.format("clean.md"), tmp_path)) == (None, "")
    assert "the id of a real Claude session" in nsl.check(bash(line.format("leak.md"), tmp_path))
    why, note = nsl.review(bash("make-notes made.md && " + line.format("made.md"), tmp_path))
    assert "made.md" in why and "cannot be read" in why and "in one call" in note


@pytest.mark.parametrize("line", [
    "echo 'a plain text' > made.md && " + GH_ISSUE + "--body-file made.md",          # the line shows its text
    "cat > made.md <<'X'\na plain text\nX\n" + GH_ISSUE + "--body-file made.md",
    "echo hello | " + GH_ISSUE + "--body-file -",
    GH_ISSUE + "--body-file cle*.md",                                                # the one file it fits
    "for f in clean other; do " + GH_ISSUE + "--body-file $f.md; done",
    "D=. && " + GH_ISSUE + "--body-file $D/clean.md",
    GH_ISSUE + "--body 'mail me@example.org or @someone about made.md'",             # an @ that names no file
    "gh api repos/octo/hello/issues -f body=@made.md",                               # -f sends it as it stands
    "gh api repos/octo/hello/issues -F body=me@example.org",
    "gh api repos/octo/hello/issues --input /dev/null",
    "curl https://api.github.com/repos/octo/hello/issues --data-raw @made.md",
    "curl https://api.github.com/repos/octo/hello/issues -d me@example.org",
    "curl https://api.github.com/repos/octo/hello -o made.md",
    "curl https://example.org/upload --data-binary @made.md",                        # not GitHub
    "gh pr view 5 --repo octo/hello && cat made.md",
    "git commit --allow-empty -F made.md",                                           # its message is read at the push
])
def test_what_can_be_read_or_is_no_file_goes_through(line, tmp_path):
    for name in ("clean.md", "other.md"):
        (tmp_path / name).write_text("a plain text")
    assert nsl.review(bash(line, tmp_path)) == (None, "")


def test_a_name_the_line_does_not_show_is_refused_and_a_loop_reads_every_file(tmp_path):
    (tmp_path / "clean.md").write_text("a plain text")
    (tmp_path / "leak.md").write_text("see " + FAKE_ID)
    assert "cannot be read" in nsl.check(bash(GH_ISSUE + "--body-file \"$(newest-file)\"", tmp_path))
    assert "real Claude session" in nsl.check(bash("for f in clean leak; do " + GH_ISSUE + "--body-file $f.md; done", tmp_path))
    assert "cannot be read" in nsl.check(bash("for f in gone lost; do " + GH_ISSUE + "--body-file $f.md; done", tmp_path))
    assert "real Claude session" in nsl.check(bash(GH_ISSUE + "--body-file le*.md", tmp_path))


def test_a_file_made_on_the_line_from_files_that_can_be_read_is_judged_by_them(tmp_path):
    (tmp_path / "clean.md").write_text("a plain text")
    (tmp_path / "leak.md").write_text("see " + FAKE_ID)
    for made in ("sed 's/plain/short/' {}.md > made.md", "cat {}.md > made.md", "cat {}.md | sort > made.md"):
        line = made + " && " + GH_ISSUE + "--body-file made.md"
        assert nsl.check(bash(line.format("clean"), tmp_path)) is None, line
        assert nsl.check(bash(line.format("leak"), tmp_path)) is not None, line
    # a listing is no text of a file, and the names in it may be the ids
    assert "cannot be read" in nsl.check(bash("ls sessions > made.md && " + GH_ISSUE + "--body-file made.md", tmp_path))


def test_a_graphql_document_nobody_can_read_is_not_sent_and_one_that_only_asks_is(tmp_path):
    (tmp_path / "asks.txt").write_text("query { viewer { login } }")
    assert nsl.check(bash("gh api graphql -F query=@asks.txt", tmp_path)) is None
    for line in ("gh api graphql -F query=@made.txt", "gh api graphql --input made.txt"):
        assert "cannot be read" in nsl.check(bash(line, tmp_path))


def test_a_curl_that_types_its_text_is_judged_too(tmp_path):
    line = "curl https://api.github.com/repos/octo/hello/issues -d '{\"body\": \"see %s\"}'"
    assert nsl.check(bash(line % FAKE_ID, tmp_path)) is not None
    assert nsl.check(bash(line % OTHER_ID, tmp_path)) is None


def test_a_folder_of_sessions_that_cannot_be_listed_is_an_error_and_a_missing_one_is_not(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_OPS_PROJECTS", str(tmp_path / "none"))
    monkeypatch.setattr(nsl, "_sessions", None)
    assert nsl.session_ids() == set()
    monkeypatch.setattr(nsl, "_sessions", None)

    def denied(_path):
        raise PermissionError("not allowed")
    monkeypatch.setattr(nsl.os, "scandir", denied)
    with pytest.raises(PermissionError):
        nsl.session_ids()


# --- a body the line makes by itself ---------------------------------------------------------------

SEND_MADE = "; " + GH_ISSUE + "--body-file {d}/made.md"
MAKES = [
    "python3 - <<'X'\ns = open('{d}/{src}.md').read()\nopen('{d}/made.md', 'w').write(s.replace('plain', 'short'))\nX\n:",
    "python3 - <<'X'\nfrom pathlib import Path\nD = Path('{d}')\n(D / 'made.md').write_text((D / '{src}.md').read_text())\nX\n:",
    "D={d}; python3 - $D/{src}.md <<'X' > $D/made.md\nimport sys, json\nprint(json.dumps(open(sys.argv[1]).read()))\nX\n:",
    "python3 - <<'X'\nS = '{d}'\nopen(f'{S}/made.md', 'w').write(open(f'{S}/{src}.md').read())\nX\n:",
    "cat > {d}/make.py <<'X'\nopen('{d}/made.md', 'w').write(open('{d}/{src}.md').read())\nX\npython3 {d}/make.py",
    "python3 -c \"open('{d}/made.md','w').write(open('{d}/{src}.md').read())\"",
]


@pytest.mark.parametrize("make", MAKES)
def test_a_body_that_code_on_the_line_makes_is_judged_by_the_files_the_code_names(make, tmp_path):
    (tmp_path / "clean.md").write_text("a plain text about executors, requests and the input")
    (tmp_path / "leak.md").write_text("see " + FAKE_ID)
    line = (make + SEND_MADE).replace("{d}", str(tmp_path))
    assert nsl.review(bash(line.replace("{src}", "clean"), tmp_path)) == (None, "")
    assert "cannot be read" in nsl.check(bash(line.replace("{src}", "leak"), tmp_path))


@pytest.mark.parametrize("code", [
    "import os\nopen('{d}/made.md', 'w').write(str(os.listdir('/tmp')))",
    "import subprocess\nopen('{d}/made.md', 'w').write(subprocess.run(['ls'], capture_output=True, text=True).stdout)",
    "from glob import glob\nopen('{d}/made.md', 'w').write(' '.join(glob('/tmp/*')))",
])
def test_code_that_can_get_a_text_the_line_does_not_show_stays_refused(code, tmp_path):
    line = ("python3 - <<'X'\n" + code + "\nX\n:" + SEND_MADE).replace("{d}", str(tmp_path))
    assert "cannot be read" in nsl.check(bash(line, tmp_path))
    # and a second program may not hide behind the first one
    both = "python3 -c \"open('{d}/made.md','w').write('a plain text')\"; ls /tmp >> {d}/made.md"
    assert "cannot be read" in nsl.check(bash((both + SEND_MADE).replace("{d}", str(tmp_path)), tmp_path))


def test_a_variable_of_the_environment_that_code_writes_is_judged(tmp_path, monkeypatch):
    line = "python3 -c \"import os; open('made.md','w').write(os.environ['CHAT_NAME'])\"; " + GH_ISSUE + "--body-file made.md"
    monkeypatch.setenv("CHAT_NAME", "a plain name")
    assert nsl.check(bash(line, tmp_path)) is None
    monkeypatch.setenv("CHAT_NAME", FAKE_ID)
    assert nsl.check(bash(line, tmp_path)) is not None


def test_a_function_of_the_line_sends_what_each_call_names(tmp_path):
    for name in ("one", "two"):
        (tmp_path / f"{name}.md").write_text("a plain text")
    mk = "mk() { gh issue create --repo octo/hello --title \"$1\" --body-file \"${2}\" | tail -1; }; "
    calls = f"D={tmp_path}; " + mk + "A=$(mk 'the first' $D/one.md); mk 'the second' $D/two.md"
    assert nsl.review(bash(calls, tmp_path)) == (None, "")
    (tmp_path / "two.md").write_text("see " + FAKE_ID)
    assert "real Claude session" in nsl.check(bash(calls, tmp_path))
    # a file the line writes before the call is read there, and one nobody can read is refused by its name
    wrote = "cat > new.md <<'X'\n{}\nX\n" + mk + "mk 'a title' new.md"
    assert nsl.check(bash(wrote.replace("{}", "a plain text", 1), tmp_path)) is None
    assert nsl.check(bash(wrote.replace("{}", "see " + FAKE_ID, 1), tmp_path)) is not None
    assert "gone.md" in nsl.check(bash(mk + "make-notes gone.md; mk 'a title' gone.md", tmp_path))


def test_what_gh_reads_from_github_may_go_back_there(tmp_path):
    line = "gh pr view 5 --repo octo/hello --json body --jq .body > made.md; sed -i '' 's/a/b/' made.md; " + GH_ISSUE + "--body-file made.md"
    assert nsl.check(bash(line, tmp_path)) is None


@pytest.mark.parametrize("line", [
    # a function of the line excuses only the words of its own calls
    "mk() { gh issue view \"$1\"; }; mk 5; " + GH_ISSUE + "--body-file $ELSEWHERE",
    # code that reads a file of an unknown program, a file that is not there, or a path it puts together
    "make-notes > {d}/x.md; python3 -c \"open('{d}/made.md','w').write(open('{d}/x.md').read())\"" + SEND_MADE,
    "python3 -c \"open('{d}/made.md','w').write(open('{d}/gone.md').read())\"" + SEND_MADE,
    "python3 - <<'X'\nfor n in ('plain', 'other'): open('{d}/made.md','a').write(open(f'{d}/{n}.md').read())\nX\n:" + SEND_MADE,
    # a module nobody knows here, and what other programs print
    "python3 -c \"import notes; open('{d}/made.md','w').write(notes.text())\"" + SEND_MADE,
    "git log -3 > {d}/made.md" + SEND_MADE,
    "gh auth status > {d}/made.md" + SEND_MADE,
])
def test_a_body_with_a_part_nobody_can_see_stays_refused(line, tmp_path):
    (tmp_path / "plain.md").write_text("a plain text")
    assert "cannot be read" in nsl.check(bash(line.replace("{d}", str(tmp_path)), tmp_path))


def test_an_id_in_the_code_itself_is_seen(tmp_path):
    line = "python3 -c \"open('made.md','w').write('see " + FAKE_ID + "')\"; " + GH_ISSUE + "--body-file made.md"
    assert nsl.check(bash(line, tmp_path)) is not None
    assert nsl.check(bash(line.replace(FAKE_ID, "a plain text"), tmp_path)) is None


# --- a co-author trailer that names Claude ------------------------------------------------------

# built from parts, as every text here that the hook refuses
ADDRESS = "noreply@" + "anthropic.com"
COAUTHOR = "Co-Authored-" + "By: " + "Claude <" + ADDRESS + ">"
NAMES_CLAUDE = [
    COAUTHOR,
    COAUTHOR.lower(),
    COAUTHOR.upper(),
    "  Co-authored-" + "by: Claude Opus 4 <someone@example.org>",
    "Co-Authored-" + "By=Claude",
    "Co-Authored-" + "By: Helper <" + ADDRESS + ">",
    "Co-authored-" + "by: " + ADDRESS,
    "Signed-off-" + "by: Helper <" + ADDRESS.upper() + ">",
]
NAMES_NOBODY_REFUSED = [
    "Co-Authored-" + "By: Ada Lovelace <ada@example.org>",
    "Co-Authored-" + "By: Claudia Smith <claudia@example.org>",
    "Co-Authored-" + "By: Helper <noreply@example.org>",
    "Co-Authored-" + "By: Helper <" + ADDRESS + ".example.org>",
    "Claude Code reads the settings file. Ask Claude about it.",
    "Claude: a model made by Anthropic",
    "Refuse the `" + COAUTHOR + "` trailer",
    "> " + COAUTHOR,
    "Note: mail from " + ADDRESS + " lands in spam",
]


def refused(payload):
    return nsl.check(payload, refuse_coauthor=True)


@pytest.mark.parametrize("line", NAMES_CLAUDE)
def test_a_trailer_that_names_claude_is_refused_only_with_the_switch(repo, line):
    call = bash(f"git commit -m 'subject\n\n{line}'", repo)
    assert refused(call) == "this would put a co-author trailer that names Claude into git, GitHub or a file"
    assert nsl.check(call) is None


@pytest.mark.parametrize("line", NAMES_NOBODY_REFUSED)
def test_another_co_author_and_talk_about_claude_go_through(repo, line):
    assert refused(bash(f"git commit -m 'subject\n\n{line}'", repo)) is None
    (repo / "b.txt").write_text(line + "\n")
    assert refused(bash("git add b.txt && git commit -m ok", repo)) is None


@pytest.mark.parametrize("command", [
    'git commit -m subject -m "{t}"',
    'git commit -m ok --trailer "{t}"',
    'git commit -F - <<EOF\nsubject\n\n{t}\nEOF',
    'git tag -a v1 -m "{t}"',
    'gh pr create --title t --body "{t}"',
    'gh pr create --title t --body-file msg.md',
    'gh issue create --title t --body "{t}"',
    'gh issue comment 5 --body "{t}"',
    'gh release create v1 --notes "{t}"',
])
def test_every_message_a_command_sends_is_read_for_the_trailer(repo, command):
    (repo / "msg.md").write_text("subject\n\n" + COAUTHOR + "\n")
    call = bash(command.format(t=COAUTHOR), repo)
    assert "a co-author trailer that names Claude" in refused(call)
    assert nsl.check(call) is None


def test_a_file_a_write_a_github_call_and_a_push_are_judged_as_for_a_session_link(repo, tmp_path):
    (repo / "test_x.py").write_text('MESSAGE = """subject\n\n' + COAUTHOR + '\n"""\n')
    assert "test_x.py:3" in refused(bash("git add test_x.py && git commit -m ok", repo))
    write = {"tool_name": "Write", "tool_input": {"file_path": str(repo / "n.md"), "content": COAUTHOR}}
    call = {"tool_name": "mcp__github__create_pull_request", "tool_input": {"body": "text\n\n" + COAUTHOR}}
    for payload in (write, call):
        assert refused(payload) and nsl.check(payload) is None
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "commit", "-q", "--allow-empty", "-m", "subject\n\n" + COAUTHOR)
    assert refused(bash("git push origin HEAD", repo)) == \
        "this push would publish a co-author trailer that names Claude in a commit message"
    assert nsl.check(bash("git push origin HEAD", repo)) is None


def test_the_switch_is_an_argument_of_the_hook_and_lasts_one_call(repo, monkeypatch, capsys):
    payload = json.dumps(bash(f'git commit -m "{COAUTHOR}"', repo))
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert nsl.main(["--refuse-coauthor"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("Blocked:") and "names Claude as an author" in err and "session id" not in err
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert nsl.main([]) == 0
    step = [{"module": "claude_ops.hooks.no_session_links", "args": ["--refuse-coauthor"]}]
    ran = chain.run_module(step[0]["module"], step[0]["args"], payload)
    assert ran[0] == 2 and ran[2].startswith("Blocked:")


def test_the_hook_command_takes_the_switch():
    done = subprocess.run([sys.executable, "-c", "import sys; from claude_ops import cli; sys.exit(cli.main())", "hook", "no-session-links", "--refuse-coauthor"],
                          input="{}", capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(nsl.__file__)).rsplit(os.sep, 1)[0]})
    assert done.returncode == 0, done.stderr


def test_a_long_run_of_spaces_does_not_slow_the_co_author_pattern():
    began = time.monotonic()
    assert nsl.COAUTHOR.search("x:" + " " * 100_000) is None
    assert time.monotonic() - began < 1
