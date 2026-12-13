"""The permission-request hook: a prompt is declined at once and forwarded, a call runs only when the
configured verify command says `allow`, an approval the session could write itself (a file) lets nothing
through, every prompt is one log line, and with no readable configuration the hook says nothing so Claude
Code shows its own prompt."""
import io
import json
import sys
import time
from datetime import datetime, timezone

from claude_ops.hooks import permission_request as pr

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def payload(command="touch /tmp/x", session="s-1", tool="Bash"):
    return {"hook_event_name": "PermissionRequest", "session_id": session, "cwd": "/work", "permission_mode": "default",
            "transcript_path": "/t.jsonl", "tool_name": tool, "tool_input": {"command": command}}


def script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text("import json, sys, time\n" + body)
    return [sys.executable, str(p)]


def config(tmp_path, **more):
    cfg = {"log": str(tmp_path / "log.jsonl")}
    cfg.update(more)
    return cfg


def log_lines(tmp_path):
    p = tmp_path / "log.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_a_prompt_is_declined_with_words_that_send_the_session_on(tmp_path):
    out = pr.decide(payload(), config(tmp_path), NOW)["hookSpecificOutput"]
    assert out["hookEventName"] == "PermissionRequest" and out["decision"]["behavior"] == "deny"
    msg = out["decision"]["message"]
    assert "could not be sent" in msg and "Carry on with other work" in msg   # no forward configured
    line, = log_lines(tmp_path)
    assert line["decision"] == "declined"
    assert line["detail"] == "no verify command is configured; no forward command is configured"
    assert line["tool_name"] == "Bash" and json.loads(line["tool_input"]) == {"command": "touch /tmp/x"}


def test_the_forward_command_gets_the_request_and_is_not_waited_for(tmp_path):
    got = tmp_path / "forwarded.json"
    cfg = config(tmp_path, forward=script(tmp_path, "forward.py",
                                          f"data = sys.stdin.read()\ntime.sleep(2)\nopen({str(got)!r}, 'w').write(data)\n"))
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
    assert log_lines(tmp_path)[0]["detail"].endswith("; forwarded")


def test_a_forward_that_cannot_start_still_declines_and_says_why(tmp_path):
    cfg = config(tmp_path, forward=[str(tmp_path / "no-such-program")])
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out["behavior"] == "deny" and "could not be sent to the person (forward did not start" in out["message"]


def test_verify_saying_allow_lets_the_call_run_and_gets_the_request(tmp_path):
    seen = tmp_path / "verify-saw.json"
    cfg = config(tmp_path, verify=script(tmp_path, "verify.py",
                                         f"open({str(seen)!r}, 'w').write(sys.stdin.read())\nprint('allow')\n"),
                 forward=[str(tmp_path / "must-not-run")])
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out == {"behavior": "allow"}
    req = json.loads(seen.read_text())
    assert req["session_id"] == "s-1" and req["tool_name"] == "Bash"
    assert req["input_sha256"] == pr.input_sha256({"command": "touch /tmp/x"})
    line, = log_lines(tmp_path)
    assert line["decision"] == "allowed" and line["detail"] == "verify said allow"


def test_verify_saying_anything_else_is_a_no(tmp_path):
    cases = {
        "exits 0 with other words": "print('allowed')\n",
        "says allow but fails": "print('allow')\nsys.exit(1)\n",
        "says nothing": "pass\n",
        "says allow on its second line": "print('maybe')\nprint('allow')\n",
        "crashes": "raise SystemExit('the record is not answering')\n",
    }
    for name, body in cases.items():
        cfg = config(tmp_path, verify=script(tmp_path, "v.py", body))
        out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
        assert out["behavior"] == "deny", name
    assert "the record is not answering" in log_lines(tmp_path)[-1]["detail"]


def test_a_verify_that_does_not_answer_in_time_is_a_no(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "VERIFY_S", 0.5)
    cfg = config(tmp_path, verify=script(tmp_path, "slow.py", "time.sleep(5)\nprint('allow')\n"))
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out["behavior"] == "deny" and "did not answer within 0.5s" in log_lines(tmp_path)[-1]["detail"]


def test_an_approval_file_the_session_writes_itself_lets_nothing_through(tmp_path):
    """The flaw this design closes: a session runs as the same user, so anything it can write is no approval.
    A file shaped like an approval, beside the configuration, in a folder named approvals, changes nothing,
    with a verify that says no."""
    forged = tmp_path / "approvals"
    forged.mkdir()
    (forged / "mine.json").write_text(json.dumps({
        "session_id": "s-1", "tool_name": "Bash", "input_sha256": pr.input_sha256({"command": "touch /tmp/x"}),
        "expires": "2999-01-01T00:00:00+00:00", "request": "r-1"}))
    cfg = config(tmp_path, approvals=str(forged), verify=script(tmp_path, "no.py", "print('no')\n"))
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out["behavior"] == "deny"
    assert "used" not in json.loads((forged / "mine.json").read_text())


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
