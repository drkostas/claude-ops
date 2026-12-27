"""PermissionRequest hook. A permission prompt never waits in the terminal: it is sent to the person,
and the session carries on with other work.

Claude Code raises a permission prompt before a tool call it will not run unasked. The prompt waits in
the terminal, so a session that runs while nobody sits at that terminal stops there, holding whatever it
holds, until someone walks over and answers. This happens even in bypassPermissions mode for some calls,
and a session cannot tell in advance which.

With this hook, each prompt is answered at once instead:

- the configured `verify` command is asked first, with the request on its standard input. When it
  exits 0 and its first line is exactly `allow`, the call runs. It is the verifier's job to say
  whether the person approved exactly this call (the session, the tool and a hash of its input), and
  to let one approval through once;
- anything else is declined, and the configured `forward` command is started with the request on its
  standard input, so it can ask the person (a task on a phone, a ticket, a chat message). The hook
  waits for it only as long as its own time limit allows, and the message to the session says what
  forward did: the call was sent to the person, it could not be sent (and why), or it was still being
  sent when the hook had to answer. The session is told to carry on with other work. When the person
  approves, the session is told to run the call again, and `verify` then says yes.

`forward` exits 0 when the person was asked. Any other exit means they were not, and the last line of
its output (or of its error output) says why, or the `detail` string of that line when it is a JSON
object. One that is still running when the hook answers is left to finish on its own.

⛔ The approval is never something the hook reads from a place the session can write. A file in a
folder, an environment variable or a flag would be written by the session itself, which runs as the
same user, and it would approve its own prompt. So the hook only asks `verify`, and the verifier asks
whatever only the person can change (a record that only their own device can write, for example).

Every prompt is one line in the log: its time, the request id, the session, its folder, the tool, the
input, the decision and what forward did (`sent`, `failed` or `sending`).

The configuration is a JSON file (`--config`, else `CLAUDE_OPS_PERMISSION_REQUEST_CONFIG`):

    {
      "log": "~/.local/state/claude-ops/permission-requests.jsonl",
      "verify": ["/path/to/did-they-approve"],
      "forward": ["/path/to/ask-the-person", "--quiet"],
      "message": "Optional words added to the decline.",
      "timeout": 30
    }

`timeout` is the time limit, in seconds, the settings file gives this hook (TIMEOUT_S when it is not
set). The hook answers MARGIN_S before it, so the wait for forward is what is left of it after verify.

The request on `verify`'s and `forward`'s standard input is one JSON object: the request id, its time,
the session, its folder and transcript, the permission mode, the tool, its input and the input's hash
(`input_sha256(tool_input)`, SHA-256 of the input as canonical JSON). `verify` has VERIFY_S seconds to
answer; one that does not, fails or prints anything else is a no, and the call is declined.

With no readable configuration the hook says nothing, and Claude Code shows its own prompt as it would
without the hook: a broken hook must never be worse than no hook.

    python3 -P -m claude_ops.hooks.permission_request --config FILE
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

CONFIG_ENV = "CLAUDE_OPS_PERMISSION_REQUEST_CONFIG"
#: how much of a tool's input one log line keeps, so a pasted file cannot grow the log without bound
LOG_INPUT_CHARS = 4000
#: how long `verify` may take; the session waits for it, so it must be a quick question
VERIFY_S = 15.0
#: the hook's own time limit when the configuration does not give it (`timeout`); keep it equal to the
#: timeout the settings file gives this hook, because Claude Code stops a hook that runs past it
TIMEOUT_S = 30.0
#: kept back from the time limit for the interpreter's start and the answer itself
MARGIN_S = 3.0
#: how much of forward's last line the session and the log are told
WHY_CHARS = 200


def load_config(argv: list[str]) -> dict | None:
    """The configuration, or None when none is readable."""
    path = None
    if "--config" in argv and argv.index("--config") + 1 < len(argv):
        path = argv[argv.index("--config") + 1]
    path = path or os.environ.get(CONFIG_ENV)
    if not path:
        return None
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def input_sha256(tool_input) -> str:
    """The hash an approval names: the tool's input as canonical JSON (sorted keys, no spaces)."""
    text = json.dumps(tool_input if tool_input is not None else {}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _words(cmd) -> list[str] | None:
    """A configured command as a list of words, or None when it is not one."""
    if isinstance(cmd, str):
        cmd = [cmd]
    if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) and x for x in cmd):
        return None
    return [os.path.expanduser(cmd[0]), *cmd[1:]]


#: how `verified` begins when the command printed an answer and it was no. Every other refusal is a question that got no answer
SAID_NO = "verify said no"


def verified(cfg: dict, req: dict) -> tuple[bool, str]:
    """(whether `verify` said yes, what it said). Yes only on exit 0 with `allow` as the first line."""
    cmd = _words(cfg.get("verify"))
    if cmd is None:
        return False, "no verify command is configured"
    try:
        out = subprocess.run(cmd, input=json.dumps(req, ensure_ascii=False), capture_output=True, text=True,
                             timeout=VERIFY_S)
    except subprocess.TimeoutExpired:
        return False, f"verify did not answer within {VERIFY_S:g}s"
    except (OSError, ValueError) as e:
        return False, f"verify did not start ({type(e).__name__}: {e})"
    first = (out.stdout or "").strip().splitlines()[:1]
    if out.returncode == 0 and first == ["allow"]:
        return True, "verify said allow"
    if first:
        return False, f"{SAID_NO} (exit {out.returncode}, {first[0][:200]})"
    # a command that ended without a word has not answered, it broke
    err = (out.stderr or "").strip().splitlines()
    return False, f"verify gave no answer (exit {out.returncode}{', ' + err[-1][:200] if err else ''})"


def request_of(payload: dict, now: datetime) -> dict:
    """The request forward receives and the log keeps, from the hook's input."""
    ti = payload.get("tool_input")
    return {"request": str(uuid.uuid4()), "at": now.isoformat(), "session_id": str(payload.get("session_id") or ""),
            "cwd": str(payload.get("cwd") or ""), "transcript_path": str(payload.get("transcript_path") or ""),
            "permission_mode": str(payload.get("permission_mode") or ""), "tool_name": str(payload.get("tool_name") or ""),
            "tool_input": ti if ti is not None else {}, "input_sha256": input_sha256(ti)}


def log_line(cfg: dict, req: dict, decision: str, detail: str = "", forward: str = "") -> None:
    """One line in the log for this prompt; a log that cannot be written is skipped."""
    path = cfg.get("log")
    if not path:
        return
    line = {k: req[k] for k in ("at", "request", "session_id", "cwd", "permission_mode", "tool_name", "input_sha256")}
    line["tool_input"] = json.dumps(req["tool_input"], ensure_ascii=False)[:LOG_INPUT_CHARS]
    line["decision"] = decision
    if detail:
        line["detail"] = detail
    if forward:
        line["forward"] = forward
    try:
        p = Path(os.path.expanduser(str(path)))
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass


def timeout_of(cfg: dict) -> float:
    """The hook's time limit in seconds: the configuration's `timeout` when it is a positive number."""
    t = cfg.get("timeout")
    return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0 else TIMEOUT_S


def _why(out: bytes, err: bytes) -> str:
    """Why forward failed, in its own words: the last line of its output or else of its error output, or
    that line's `detail` when it is a JSON object that has one."""
    for raw in (out, err):
        lines = [x.strip() for x in raw.decode("utf-8", "replace").splitlines() if x.strip()]
        if not lines:
            continue
        last = lines[-1]
        try:
            obj = json.loads(last)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("detail"), str) and obj["detail"].strip():
            last = " ".join(obj["detail"].split())
        return last[:WHY_CHARS]
    return ""


def run_forward(cfg: dict, req: dict, wait: float) -> tuple[str, str]:
    """Start the forward command with the request on its standard input and wait for it at most `wait`
    seconds. Returns (what it did, in words): "sent" when it exited 0, "failed" when it did not start or
    exited otherwise, and "sending" when it was still running, in which case it carries on alone (its own
    session, and output files that vanish once it ends, so it never waits on the hook).

    The request reaches forward as a file rather than a pipe. Written into a pipe, a request larger than
    the pipe's buffer blocks the hook until forward reads it, so a forward that never reads (or reads
    late) would hold the hook past its own limit, and one that exits without reading would make the write
    fail as if forward had never started. A file is written whole before forward starts and read at
    forward's own pace, even after the hook has answered."""
    if not cfg.get("forward"):
        return "failed", "no forward command is configured"
    cmd = _words(cfg.get("forward"))
    if cmd is None:
        return "failed", "forward is not a list of words"
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        inp.write(json.dumps(req, ensure_ascii=False).encode("utf-8"))
        inp.seek(0)
        try:
            proc = subprocess.Popen(cmd, stdin=inp, stdout=out, stderr=err, start_new_session=True)
        except (OSError, ValueError) as e:
            return "failed", f"forward did not start ({type(e).__name__}: {e})"
        try:
            code = proc.wait(timeout=max(0.0, wait))
        except subprocess.TimeoutExpired:
            return "sending", f"forward had not finished after {max(0.0, wait):.1f}s"
        if code == 0:
            return "sent", "forward exited 0"
        out.seek(0)
        err.seek(0)
        why = _why(out.read(), err.read())
        return "failed", f"forward exited {code}" + (f", {why}" if why else "")


def decide(payload: dict, cfg: dict, now: datetime | None = None, started: float | None = None) -> dict:
    """The hook's answer for one prompt: allow when `verify` says the person approved it, else decline and
    forward. `started` is when the hook began (time.monotonic()), so the wait for forward ends MARGIN_S
    before the hook's time limit."""
    started = time.monotonic() if started is None else started
    now = now or datetime.now(timezone.utc)
    req = request_of(payload, now)
    ok, said = verified(cfg, req)
    if ok:
        log_line(cfg, req, "allowed", said)
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}
    state, why = run_forward(cfg, req, timeout_of(cfg) - (time.monotonic() - started) - MARGIN_S)
    log_line(cfg, req, "declined", f"{said}; {why}", forward=state)
    again = " If they allow it, you will be told to run it again, and the same call will then go through."
    sent = {"sent": "It was sent to the person as request " + req["request"] + "." + again,
            "sending": "It is being sent to the person as request " + req["request"] + ", which had not "
                       "finished when this answer was given, so if no answer comes, ask them another way." + again,
            }.get(state, "It could not be sent to the person (" + why + "), so ask them another way if you need it.")
    words = ("This call needs a person's approval, and the session does not wait at the terminal for one. "
             + sent + " Carry on with other work in the meantime.")
    extra = " ".join(str(cfg.get("message") or "").split())
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                   "decision": {"behavior": "deny", "message": words + (" " + extra if extra else "")}}}


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    argv = sys.argv[1:] if argv is None else argv
    try:
        cfg = load_config(argv)
        if cfg is None:
            return 0
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict) or payload.get("hook_event_name", "PermissionRequest") != "PermissionRequest":
            return 0
        print(json.dumps(decide(payload, cfg, started=started)))
    except Exception:  # noqa: BLE001 - a broken hook must never be worse than no hook
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
