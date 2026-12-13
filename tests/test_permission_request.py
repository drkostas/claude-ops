"""The permission-request hook: a prompt is declined at once and forwarded, a one-time approval for exactly
that call lets it through once, every prompt is one log line, and with no readable configuration the hook
says nothing so Claude Code shows its own prompt."""
import io
import json
import sys
import time
from datetime import datetime, timedelta, timezone

from claude_ops.hooks import permission_request as pr

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def payload(command="touch /tmp/x", session="s-1", tool="Bash"):
    return {"hook_event_name": "PermissionRequest", "session_id": session, "cwd": "/work", "permission_mode": "default",
            "transcript_path": "/t.jsonl", "tool_name": tool, "tool_input": {"command": command}}


def config(tmp_path, **more):
    cfg = {"log": str(tmp_path / "log.jsonl"), "approvals": str(tmp_path / "approvals")}
    cfg.update(more)
    (tmp_path / "approvals").mkdir(exist_ok=True)
    return cfg


def approve(tmp_path, name="a.json", *, session="s-1", tool="Bash", command="touch /tmp/x", expires=NOW + timedelta(minutes=30)):
    rec = {"session_id": session, "tool_name": tool, "input_sha256": pr.input_sha256({"command": command}),
           "expires": expires.isoformat(), "request": "r-1"}
    (tmp_path / "approvals" / name).write_text(json.dumps(rec))
    return tmp_path / "approvals" / name


def log_lines(tmp_path):
    p = tmp_path / "log.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_a_prompt_is_declined_with_words_that_send_the_session_on(tmp_path):
    out = pr.decide(payload(), config(tmp_path), NOW)["hookSpecificOutput"]
    assert out["hookEventName"] == "PermissionRequest" and out["decision"]["behavior"] == "deny"
    msg = out["decision"]["message"]
    assert "could not be sent" in msg and "Carry on with other work" in msg   # no forward configured
    line, = log_lines(tmp_path)
    assert line["decision"] == "declined" and line["detail"] == "no forward command is configured"
    assert line["tool_name"] == "Bash" and json.loads(line["tool_input"]) == {"command": "touch /tmp/x"}


def test_the_forward_command_gets_the_request_and_is_not_waited_for(tmp_path):
    got = tmp_path / "forwarded.json"
    slow = tmp_path / "forward.py"
    slow.write_text("import sys, time\ndata = sys.stdin.read()\ntime.sleep(2)\n"
                    f"open({str(got)!r}, 'w').write(data)\n")
    cfg = config(tmp_path, forward=[sys.executable, str(slow)])
    started = time.monotonic()
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert time.monotonic() - started < 1.5, "the hook waited for the forward command"
    assert out["behavior"] == "deny" and "was sent to the person as request " in out["message"]
    for _ in range(60):
        if got.exists() and got.read_text():
            break
        time.sleep(0.1)
    req = json.loads(got.read_text())
    assert req["session_id"] == "s-1" and req["tool_input"] == {"command": "touch /tmp/x"}
    assert req["input_sha256"] == pr.input_sha256({"command": "touch /tmp/x"}) and req["request"] in out["message"]
    assert log_lines(tmp_path)[0]["detail"] == "forwarded"


def test_a_forward_that_cannot_start_still_declines_and_says_why(tmp_path):
    cfg = config(tmp_path, forward=[str(tmp_path / "no-such-program")])
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out["behavior"] == "deny" and "could not be sent to the person (forward did not start" in out["message"]


def test_an_approval_for_exactly_this_call_lets_it_through_once(tmp_path):
    cfg = config(tmp_path)
    f = approve(tmp_path)
    first = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert first == {"behavior": "allow"}
    assert json.loads(f.read_text())["used"] == NOW.isoformat()
    again = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert again["behavior"] == "deny", "one approval let two calls through"
    assert [x["decision"] for x in log_lines(tmp_path)] == ["allowed", "declined"]


def test_an_approval_for_a_near_miss_lets_nothing_through(tmp_path):
    cfg = config(tmp_path)
    approve(tmp_path, "other-session.json", session="s-2")
    approve(tmp_path, "other-command.json", command="touch /tmp/y")
    approve(tmp_path, "other-tool.json", tool="Write")
    approve(tmp_path, "expired.json", expires=NOW - timedelta(seconds=1))
    (tmp_path / "approvals" / "broken.json").write_text("{not json")
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out["behavior"] == "deny"
    assert not any("used" in json.loads(p.read_text()) for p in (tmp_path / "approvals").glob("*.json")
                   if p.name != "broken.json")


def test_the_hash_ignores_key_order_and_sees_any_change():
    assert pr.input_sha256({"a": 1, "b": "x"}) == pr.input_sha256({"b": "x", "a": 1})
    assert pr.input_sha256({"command": "ls"}) != pr.input_sha256({"command": "ls "})


def test_a_long_input_is_cut_in_the_log(tmp_path):
    pr.decide(payload(command="x" * 10000), config(tmp_path), NOW)
    assert len(log_lines(tmp_path)[0]["tool_input"]) == pr.LOG_INPUT_CHARS


def test_with_no_readable_configuration_the_hook_says_nothing(tmp_path, monkeypatch, capsys):
    for argv in ([], ["--config", str(tmp_path / "missing.json")]):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload())))
        monkeypatch.delenv(pr.CONFIG_ENV, raising=False)
        assert pr.main(argv) == 0 and capsys.readouterr().out == ""


def test_main_prints_the_decision_for_claude_code(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps(config(tmp_path)))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload())))
    assert pr.main(["--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["decision"]["behavior"] == "deny"


def test_another_event_is_left_alone(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps(config(tmp_path)))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({**payload(), "hook_event_name": "PreToolUse"})))
    assert pr.main(["--config", str(cfg)]) == 0 and capsys.readouterr().out == ""
