"""The unwritten-reads hook: a flag that suppresses a write, paired with a read of that write on the
same command line, is refused, while each half alone, prose about the fault, and another program's
identical flag all go through."""
import io
import json

import pytest

from claude_ops.hooks import unwritten_reads as ur


def why(command, argv=None):
    return ur.check({"tool_name": "Bash", "tool_input": {"command": command}}, argv or [])


REFUSED = [
    # the bare name, which is how the fault was first written
    "git fetch --no-write-fetch-head origin pull/1/head && git rev-parse FETCH_HEAD",
    # by path, because the record is a file and gets read as one
    "git fetch --no-write-fetch-head origin main; cat .git/FETCH_HEAD",
    # as a revision with a path after it
    "git fetch --no-write-fetch-head origin main && git show FETCH_HEAD:README.md",
    # the two halves as separate commands on one line, which every measured case was
    "git fetch --no-write-fetch-head origin x ; git log FETCH_HEAD -1",
    "git fetch --no-write-fetch-head origin x || git rev-parse FETCH_HEAD",
    # behind a leading assignment and a wrapper, which `program` is meant to see past
    "env GIT_DIR=/r/.git git fetch --no-write-fetch-head origin x && git rev-parse FETCH_HEAD",
    "/usr/bin/git fetch --no-write-fetch-head origin x && git rev-parse FETCH_HEAD",
    # the read first and the suppression second: still one line, still wrong
    "git rev-parse FETCH_HEAD; git fetch --no-write-fetch-head origin x",
]

ALLOWED = [
    # ⭐ the two halves alone are the near misses that matter: each is correct on its own, and a hook
    # that refused either would refuse ordinary work far more often than it caught the fault.
    "git fetch --no-write-fetch-head origin pull/1/head",
    "git fetch origin pull/1/head && git rev-parse FETCH_HEAD",
    "git fetch origin pull/1/head",
    # ⭐ prose about the fault, which is the false positive this hook was designed around: a first
    # attempt to measure the fault counted mostly notes describing it rather than instances of it.
    "cat > note.md <<'EOF'\nnever --no-write-fetch-head and then read FETCH_HEAD\nEOF",
    "echo 'do not use --no-write-fetch-head with FETCH_HEAD'",
    'echo "--no-write-fetch-head leaves FETCH_HEAD stale"',
    # another program that happens to take the same flag
    "sometool --no-write-fetch-head && git rev-parse FETCH_HEAD",
    # git, but not the subcommand the pair names
    "git log --no-write-fetch-head && git rev-parse FETCH_HEAD",
    # a name that merely contains the record's name
    "git fetch --no-write-fetch-head origin x && cat MY_FETCH_HEADER",
    "git status",
]


@pytest.mark.parametrize("command", REFUSED)
def test_refuses_a_suppressed_write_read_back_on_one_line(command):
    got = why(command)
    assert got, f"should refuse: {command}"
    assert "--no-write-fetch-head" in got and "FETCH_HEAD" in got
    assert "git fetch origin" in got, "the refusal shows the form to use instead"


@pytest.mark.parametrize("command", ALLOWED)
def test_allows_everything_else(command):
    assert why(command) is None, f"should allow: {command}"


def test_both_outcomes_occur():
    """The suite's own validity: the instrument answers either way, so neither list is vacuous."""
    assert any(why(c) for c in REFUSED)
    assert all(why(c) is None for c in ALLOWED)


def test_the_two_halves_separately_are_the_control():
    """⭐ The pairing is the whole rule, so prove it is the pairing being read and not either half.

    Each half alone is allowed and the two together are refused, which is the only evidence that the
    hook is not simply matching the flag, or simply matching the record's name.
    """
    flag_only = "git fetch --no-write-fetch-head origin x"
    read_only = "git rev-parse FETCH_HEAD"
    assert why(flag_only) is None
    assert why(read_only) is None
    assert why(f"{flag_only} && {read_only}")


def test_only_bash_is_read():
    cmd = "git fetch --no-write-fetch-head origin x && git rev-parse FETCH_HEAD"
    assert ur.check({"tool_name": "Edit", "tool_input": {"command": cmd}}) is None
    assert ur.check({"tool_name": "Bash", "tool_input": {}}) is None
    assert ur.check({}) is None


def test_a_config_adds_a_pair(tmp_path):
    path = tmp_path / "unwritten-reads.json"
    path.write_text(json.dumps({"pairs": [{
        "program": "sometool", "flag": "--no-record", "reads": ["LAST_RUN"],
        "instead": "sometool --record", "why": "the file keeps the previous run's value",
    }]}))
    argv = ["--config", str(path)]
    assert why("sometool --no-record && cat LAST_RUN", argv), "the configured pair is now read"
    assert why("git fetch --no-write-fetch-head origin x && git rev-parse FETCH_HEAD", argv), \
        "and the built-in pair is kept"
    assert why("sometool --no-record", argv) is None, "one half alone still goes through"


def test_a_missing_or_broken_config_still_works(tmp_path):
    cmd = "git fetch --no-write-fetch-head origin x && git rev-parse FETCH_HEAD"
    bad = tmp_path / "nope.json"
    assert why(cmd, ["--config", str(bad)]), "a missing file falls back to the built-in pairs"
    bad.write_text("{not json")
    assert why(cmd, ["--config", str(bad)]), "and so does an unreadable one"


def test_main_exits_2_with_the_package_signature(monkeypatch, capsys):
    payload = {"tool_name": "Bash", "tool_input": {
        "command": "git fetch --no-write-fetch-head origin x && git rev-parse FETCH_HEAD"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert ur.main([]) == 2
    assert capsys.readouterr().err.startswith("Blocked:")


def test_main_exits_0_on_anything_it_cannot_read(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))
    assert ur.main([]) == 0, "a broken hook must never stop work"
