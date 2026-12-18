"""The permission-request hook: a prompt is declined and forwarded, the session is told what forward did
(sent, failed and why, or still sending at the hook's own limit), a call runs only when the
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


def wait_for(path, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if path.exists() and path.read_text():
            return path.read_text()
        time.sleep(0.05)
    return ""


def test_a_forward_that_asks_the_person_is_read_and_the_session_is_told_it_was_sent(tmp_path):
    got = tmp_path / "forwarded.json"
    cfg = config(tmp_path, forward=script(tmp_path, "forward.py",
                                          f"open({str(got)!r}, 'w').write(sys.stdin.read())\nprint('asked')\n"))
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert out["behavior"] == "deny" and "It was sent to the person as request " in out["message"]
    req = json.loads(got.read_text())   # forward has ended, so the request is there now
    assert req["session_id"] == "s-1" and req["tool_input"] == {"command": "touch /tmp/x"}
    assert req["input_sha256"] == pr.input_sha256({"command": "touch /tmp/x"}) and req["request"] in out["message"]
    line, = log_lines(tmp_path)
    assert line["forward"] == "sent" and line["detail"].endswith("; forward exited 0")


def test_a_forward_that_fails_is_never_reported_as_sent(tmp_path):
    # the case that set this: forward refused (the person was already asked about another call) and exited 1,
    # while the session was told the call had been sent
    cfg = config(tmp_path, forward=script(tmp_path, "forward.py", "sys.stdin.read()\n"
                 "print(json.dumps({'ok': False, 'detail': 'another session already asked about this'}))\n"
                 "sys.exit(1)\n"))
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert "was sent" not in out["message"] and "being sent" not in out["message"]
    assert ("It could not be sent to the person (forward exited 1, another session already asked about this)"
            in out["message"])
    line, = log_lines(tmp_path)
    assert line["forward"] == "failed" and line["detail"].endswith("forward exited 1, another session already asked about this")


def test_a_failing_forward_says_why_from_its_last_line_or_its_errors(tmp_path):
    plain = config(tmp_path, forward=script(tmp_path, "plain.py", "sys.stdin.read()\nprint('first')\n"
                                            "print('the person has no device')\nsys.exit(3)\n"))
    msg = pr.decide(payload(), plain, NOW)["hookSpecificOutput"]["decision"]["message"]
    assert "(forward exited 3, the person has no device)" in msg
    errs = config(tmp_path, forward=script(tmp_path, "errs.py", "sys.stdin.read()\n"
                                           "sys.stderr.write('cannot reach the server\\n')\nsys.exit(2)\n"))
    msg = pr.decide(payload(), errs, NOW)["hookSpecificOutput"]["decision"]["message"]
    assert "(forward exited 2, cannot reach the server)" in msg
    # near miss: a JSON line without a detail is shown as it is, never as an empty reason
    bare = config(tmp_path, forward=script(tmp_path, "bare.py", "sys.stdin.read()\nprint('{\"ok\": false}')\nsys.exit(1)\n"))
    msg = pr.decide(payload(), bare, NOW)["hookSpecificOutput"]["decision"]["message"]
    assert '(forward exited 1, {"ok": false})' in msg


def test_a_forward_still_running_at_the_limit_is_left_to_finish_and_the_session_is_told_so(tmp_path):
    got = tmp_path / "forwarded.json"
    cfg = config(tmp_path, timeout=pr.MARGIN_S + 0.5,
                 forward=script(tmp_path, "forward.py", f"data = sys.stdin.read()\ntime.sleep(2)\n"
                                                        f"open({str(got)!r}, 'w').write(data)\n"))
    out = pr.decide(payload(), cfg, NOW)["hookSpecificOutput"]["decision"]
    # forward sleeps 2s and the wait is 0.5s, so "sending" and no file yet mean the hook did not wait for it
    # (a wait that ignored the margin, 3.5s here, would have read forward's exit and said sent)
    assert "It is being sent to the person as request " in out["message"] and "ask them another way" in out["message"]
    assert not got.exists()
    req = json.loads(wait_for(got))   # it carried on alone after the hook answered
    assert req["request"] in out["message"]
    line, = log_lines(tmp_path)
    assert line["forward"] == "sending" and "forward had not finished after 0.5s" in line["detail"]


def test_the_wait_is_what_the_limit_leaves_after_the_time_already_used(tmp_path):
    # `started` stands for time already used (verify's, the interpreter's), so no test sleeps to use it and
    # a busy machine cannot change the answer
    def run(used):
        cfg = config(tmp_path, timeout=pr.MARGIN_S + 5.0,
                     forward=script(tmp_path, "forward.py", "sys.stdin.read()\ntime.sleep(0.3)\n"))
        pr.decide(payload(), cfg, NOW, started=time.monotonic() - used)
        return log_lines(tmp_path)[-1]["forward"]
    assert run(4.95) == "sending"   # 0.05s left of the limit, forward needs 0.3s
    assert run(0.0) == "sent"       # near miss: the same forward with the whole limit left is read


def test_a_forward_that_ends_without_reading_a_large_request_is_reported_as_failed_not_unstarted(tmp_path):
    # a request past a pipe's buffer, and a forward that refuses at once without reading it
    cfg = config(tmp_path, forward=script(tmp_path, "forward.py", "print('refused at once')\nsys.exit(1)\n"))
    out = pr.decide(payload(command="x" * 300_000), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert "did not start" not in out["message"]
    assert "It could not be sent to the person (forward exited 1, refused at once)" in out["message"]


def test_a_forward_that_never_reads_a_large_request_cannot_hold_the_hook(tmp_path):
    got = tmp_path / "done"
    cfg = config(tmp_path, timeout=pr.MARGIN_S + 0.5,
                 forward=script(tmp_path, "forward.py", f"time.sleep(2)\nopen({str(got)!r}, 'w').write('x')\n"))
    pr.decide(payload(command="x" * 300_000), cfg, NOW)
    # had the hook waited on the write, it would have waited until forward ended and then read its exit
    line, = log_lines(tmp_path)
    assert line["forward"] == "sending" and not got.exists()
    assert wait_for(got) == "x"


def test_a_large_input_reaches_forward_whole(tmp_path):
    got = tmp_path / "forwarded.json"
    big = "x" * 300_000   # well past a pipe's buffer, so a write cut short by a wait would show
    cfg = config(tmp_path, forward=script(tmp_path, "forward.py", f"open({str(got)!r}, 'w').write(sys.stdin.read())\n"))
    out = pr.decide(payload(command=big), cfg, NOW)["hookSpecificOutput"]["decision"]
    assert "It was sent to the person" in out["message"]
    assert json.loads(got.read_text())["tool_input"]["command"] == big


def test_the_limit_is_the_configured_timeout_when_it_is_a_positive_number():
    assert pr.timeout_of({"timeout": 45}) == 45.0 and pr.timeout_of({"timeout": 12.5}) == 12.5
    for bad in (None, 0, -5, "30", True, [30]):
        assert pr.timeout_of({"timeout": bad}) == pr.TIMEOUT_S, bad
    assert pr.timeout_of({}) == pr.TIMEOUT_S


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
