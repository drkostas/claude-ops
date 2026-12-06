"""Ignore a GitGuardian secret incident with a reason and a note, and read it back.

GitGuardian raises an incident for every secret it finds in a commit. Some are not secrets at all
(made-up test data, an example key in documentation), and the right answer to those is to ignore the
incident with a reason, so the next reader knows why. This module does that through GitGuardian's
documented API (https://api.gitguardian.com/docs) with a personal access token, in three calls.

    from claude_ops import gitguardian
    r = gitguardian.ignore(token, 12345, "test_credential", "made-up value in a test fixture")
    r["ignored"]          # True when the read-back says IGNORED with that reason
    r["incident"]         # status fields only (gitguardian.FIELDS)

A real secret is never ignored. It is rotated where it is used, and the incident is resolved only
after the rotation. Nothing here can tell a real secret from a fake one, so that judgement stays with
the caller, and the note must say why the value is not a secret.

- The reason is one of REASONS and the note is required (at most NOTE_MAX characters). Anything else
  raises Refused before any request is sent.
- The note is added first and the incident is ignored second, so an ignore always has its note.
  A step that fails ends the call, and the answer names the step and its HTTP status.
- The incident is read back after the ignore, and the answer holds only FIELDS from it. GitGuardian's
  incident carries the secret's hash and, with occurrences, the matched text, and neither is ever
  returned, printed or put in an error. Error answers keep only their HTTP status.
- The token goes into one Authorization header and nowhere else. It is refused when it is empty or
  holds a space, a control character or a non-ASCII character. Redirects are never followed.
- `base` is the API's address (API, or API_EU for the European instance), https only.

The command line reads the token from the environment variable GITGUARDIAN_API_KEY:

    python3 -m claude_ops.gitguardian show 12345
    python3 -m claude_ops.gitguardian ignore 12345 test_credential "made-up value in a test fixture"
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Callable
from urllib.parse import urlsplit

API = "https://api.gitguardian.com"
API_EU = "https://api.eu1.gitguardian.com"
#: the reasons GitGuardian's ignore endpoint accepts for a secret incident
REASONS = ("test_credential", "false_positive", "low_risk", "invalid")
#: the longest note GitGuardian accepts
NOTE_MAX = 10000
#: the incident fields an answer may carry; nothing here can hold the secret or its hash
FIELDS = ("id", "status", "ignore_reason", "ignored_at", "resolved_at", "severity", "validity",
          "occurrences_count", "gitguardian_url")
TIMEOUT_S = 20.0
USER_AGENT = "claude-ops gitguardian"

#: send(method, url, headers, body) -> (status, parsed JSON or None); status None when nothing answered
Send = Callable[[str, str, dict, "bytes | None"], "tuple[int | None, object]"]


class Refused(ValueError):
    """An argument this module will not send, named by its rule and never by its value."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):   # noqa: ANN002, ANN003
        return None


def _send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int | None, object]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT_S) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError):
        return None, None
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def _check_token(token: str) -> None:
    if not token or any(c.isspace() or ord(c) < 32 or ord(c) > 126 for c in token):
        raise Refused("the token is empty or holds a space, a control or a non-ASCII character")


def _check_base(base: str) -> str:
    u = urlsplit(base)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.path not in ("", "/"):
        raise Refused("the API address must be https://<host> with no user, password or path")
    return base.rstrip("/")


def _check_id(incident_id) -> int:
    try:
        n = int(incident_id)
    except (TypeError, ValueError):
        raise Refused("the incident id must be a whole number") from None
    if n <= 0 or str(incident_id).strip() != str(n):
        raise Refused("the incident id must be a positive whole number")
    return n


def _fields(doc) -> dict:
    return {k: doc[k] for k in FIELDS if isinstance(doc, dict) and k in doc}


def _call(send: Send, token: str, method: str, url: str, payload: dict | None = None):
    headers = {"Authorization": f"Token {token}", "Accept": "application/json", "User-Agent": USER_AGENT}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    return send(method, url, headers, body)


def incident(token: str, incident_id, *, base: str = API, send: Send | None = None) -> dict:
    """One incident's status fields: {"ok": True, "incident": {...}} or {"ok": False, "step": "read",
    "status": <HTTP status or None>}."""
    _check_token(token)
    n, base = _check_id(incident_id), _check_base(base)
    status, doc = _call(send or _send, token, "GET", f"{base}/v1/incidents/secrets/{n}")
    if status != 200 or not isinstance(doc, dict):
        return {"ok": False, "step": "read", "status": status}
    return {"ok": True, "incident": _fields(doc)}


def ignore(token: str, incident_id, reason: str, note: str, *, base: str = API,
           send: Send | None = None) -> dict:
    """Add `note` to the incident, ignore it with `reason`, then read it back. The answer is
    {"ok", "ignored", "step", "status", "note_id", "incident"}: `ok` false names the step that failed
    (note, ignore or read) and its HTTP status; `ignored` is true only when the read-back says
    IGNORED with this reason."""
    _check_token(token)
    n, base = _check_id(incident_id), _check_base(base)
    if reason not in REASONS:
        raise Refused(f"the reason must be one of {', '.join(REASONS)}")
    text = (note or "").strip()
    if not text:
        raise Refused("a note saying why this is not a real secret is required")
    if len(text) > NOTE_MAX:
        raise Refused(f"the note is longer than {NOTE_MAX} characters")
    send = send or _send
    url = f"{base}/v1/incidents/secrets/{n}"
    status, doc = _call(send, token, "POST", f"{url}/notes", {"comment": text})
    if status not in (200, 201):
        return {"ok": False, "ignored": False, "step": "note", "status": status}
    note_id = doc.get("id") if isinstance(doc, dict) else None
    status, _doc = _call(send, token, "POST", f"{url}/ignore", {"ignore_reason": reason})
    if status != 200:
        return {"ok": False, "ignored": False, "step": "ignore", "status": status, "note_id": note_id}
    back = incident(token, n, base=base, send=send)
    if not back["ok"]:
        return {"ok": False, "ignored": False, "step": "read", "status": back["status"], "note_id": note_id}
    got = back["incident"]
    ignored = got.get("status") == "IGNORED" and got.get("ignore_reason") == reason
    return {"ok": True, "ignored": ignored, "step": "read", "status": 200, "note_id": note_id, "incident": got}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    usage = ("usage: python3 -m claude_ops.gitguardian show <incident>\n"
             "       python3 -m claude_ops.gitguardian ignore <incident> <reason> <note>\n"
             f"reasons: {', '.join(REASONS)}; the token is read from GITGUARDIAN_API_KEY")
    if not args or args[0] not in ("show", "ignore") or len(args) != (2 if args[0] == "show" else 4):
        print(usage, file=sys.stderr)
        return 2
    token = os.environ.get("GITGUARDIAN_API_KEY", "")
    base = os.environ.get("GITGUARDIAN_API_URL", API)
    try:
        if args[0] == "show":
            out = incident(token, args[1], base=base)
        else:
            out = ignore(token, args[1], args[2], args[3], base=base)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=1))
    return 0 if out.get("ok") and (args[0] == "show" or out.get("ignored")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
