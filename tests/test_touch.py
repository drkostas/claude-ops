"""Keeping a closed conversation cached: the line that reads it, what it says, and that nothing of it stays running."""
import json
import os
import shlex
import stat
import sys
import time

import pytest

from claude_ops import chat, kept_rules, touch, waiting

CID = "0d0e0f10-1111-4222-8333-444455556666"


def after(words, flag):
    return words[words.index(flag) + 1]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def fake(tmp_path, body):
    p = tmp_path / "claude"
    p.write_text(f"#!{sys.executable}\nimport json, os, sys, time, subprocess\n{body}\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return shlex.join([str(p), "--resume", CID, "--model", "m"])


def start(read, new, plain=2):
    use = {"cache_read_input_tokens": read, "cache_creation_input_tokens": new, "input_tokens": plain}
    return "print(json.dumps(" + repr({"type": "stream_event", "event": {"type": "message_start", "message": {"model": "m", "usage": use}}}) + "), flush=True)"


def test_the_touch_begins_like_the_session_and_leaves_out_what_only_a_session_needs(tmp_path):
    rules = tmp_path / "CLAUDE.md"
    rules.write_text("# Rules\n")
    k = kept_rules.keep([rules], tmp_path / "kept")
    words = touch.line_of(chat.resume_command("build", CID, "bypassPermissions", model="claude-opus-5-6", effort="high",
                                              mcp_config="/x/servers.json", kept=k))
    assert after(words, "--resume") == CID and after(words, "--model") == "claude-opus-5-6" and after(words, "--effort") == "high"
    assert after(words, kept_rules.FILE_FLAG) == k.file and kept_rules.SHARE_FLAG in words
    s = json.loads(after(words, "--settings"))
    assert s["claudeMdExcludes"] == [str(rules)] and s["disableAllHooks"] is True and "hooks" not in s
    assert after(words, "--mcp-config") == '{"mcpServers":{}}' and "/x/servers.json" not in words
    assert "--fork-session" in words and "--no-session-persistence" in words
    assert not {"--remote-control", "-n", "build", "--permission-mode", "bypassPermissions"} & set(words)


def test_ultracode_stays_as_the_session_has_it():
    words = touch.line_of(chat.resume_command("build", CID, None, ultracode=True))
    assert json.loads(after(words, "--settings"))["ultracode"] is True


@pytest.mark.parametrize("line, why", [
    (f"claude --resume {CID} --agents x", "--agents"),
    ("claude --model m", "--resume"),
    (f"tmux new claude --resume {CID}", "does not start claude"),
    ("claude --resume", "no value"),
    (f"claude --resume {CID} --settings " + shlex.quote('{"env": {"ANTHROPIC_BASE_URL": "http://192.0.2.1"}}'), "env"),
])
def test_a_line_whose_prompt_could_begin_otherwise_is_refused(line, why):
    with pytest.raises(ValueError, match=why):
        touch.line_of(line)


def test_what_was_read_and_what_was_written_is_said_and_the_program_is_ended_at_once(tmp_path):
    pid = tmp_path / "pid"
    line = fake(tmp_path, f"child = subprocess.Popen(['sleep', '300'])\nopen({str(pid)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
                + start(280000, 1500) + "\ntime.sleep(300)")
    t = time.monotonic()
    got = touch.touch(line, tmp_path, wait=60)
    assert (got.read, got.loaded, got.model, got.why, got.found_nothing) == (280000, 1502, "m", None, False)
    assert time.monotonic() - t < 50
    ran = [int(one) for one in pid.read_text().split()]
    assert len(ran) == 2 and waiting.until(lambda: not any(alive(one) for one in ran), most=10), "a program of the touch still runs"


def test_a_conversation_that_was_not_cached_any_more_is_told_from_one_that_grew(tmp_path):
    assert touch.touch(fake(tmp_path, start(22000, 103000)), tmp_path).found_nothing
    assert not touch.touch(fake(tmp_path, start(103000, 22000)), tmp_path).found_nothing


def test_no_answer_is_never_a_reading(tmp_path):
    got = touch.touch(fake(tmp_path, "print('Not logged in'); sys.exit(1)"), tmp_path)
    assert got.read is None and "Not logged in" in got.why and not got.found_nothing
    got = touch.touch(fake(tmp_path, "print(json.dumps({'type': 'result', 'result': 'limit reached'}))"), tmp_path)
    assert got.read is None and "limit reached" in got.why
    got = touch.touch(fake(tmp_path, "time.sleep(300)"), tmp_path, wait=1)
    assert got.read is None and "within 1 s" in got.why
