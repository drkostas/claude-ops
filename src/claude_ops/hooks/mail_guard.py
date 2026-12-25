"""Let a session draft mail freely and send it only where a rule or a one-time approval allows it
(a PreToolUse hook).

A session that can send mail can send it anywhere. A message in the inbox can ask it to, a slip can
name the wrong person, and a sent message cannot be taken back. A draft is different: a person reads
it before it goes. So this hook lets a draft through and writes one log line for it, and lets a
send through only when

- a rule allows it: the account, the thread and every recipient (To, Cc and Bcc) match one rule, or
- a one-time approval allows it: an approval record for exactly this message (the account, the
  recipients, the thread and a hash of the body, and of each attached file when the record lists
  them) that is not used yet and has not expired. The hook marks the record used, so one approval
  lets one message through.

A send or a draft with a line break in an argument that becomes a header of the message (an address, the
subject, the message it answers, what is said about an attached file) is refused before anything else is
looked at. A tool that writes it into the message as it is starts a new header there, so a subject could
carry a hidden recipient past every check of the recipients. A draft is no exception, because a hidden
header is the one thing the person who reads it does not see. Every other control character but a tab is
refused with it: no real subject or address holds one, and what a mail program makes of it is unknown.

Anything else is refused, with the reason and what would let it through. The hook does not decide
who may approve. An approval record is a JSON file that whatever the person approves with writes
into the approvals folder, for example:

    {"account": "work", "recipients": ["someone@example.org"], "thread": "",
     "body_sha256": "<hex digest of the body as UTF-8>", "expires": "2026-01-01T12:30:00+00:00",
     "attachments": [{"name": "invoice.pdf", "sha256": "<hex digest of the file's bytes>"}]}

`attachments` is optional. When a record has it, the send must attach exactly those files: the hook
reads each file the send names, and refuses on a different number of files, a file whose digest is
not an approved one, or a file it cannot read. The order and the file names do not matter, the
contents do. A path must be absolute (`~` is the home folder), since the hook cannot know which folder a
send tool reads a relative one against. An empty list approves a message with no files. A record without the field does not
look at attachments at all, as before the field existed.

⛔ A FOLDER THE SESSION CAN WRITE IS NO APPROVAL. The session runs as the same user as the approvals
folder, so it could write a record for the message it wants to send and then send it. When the
configuration has a `verify` command, the hook never reads the folder. It asks `verify` instead, with
one JSON object on its standard input:

    {"account": "work", "recipients": ["someone@example.org"], "to": ["someone@example.org"], "cc": [],
     "bcc": [], "thread": "", "subject": "Invoice 12", "body_sha256": "...",
     "attachments": [{"path": "/path/to/invoice.pdf", "sha256": "...", "options": {"filename": "12.pdf"}}],
     "options": {"html": true}, "tool": "mcp__mail__send_email", "time": "2026-01-01T12:10:00+00:00",
     "spend": true}

`attachments` always lists every file the send names, so the verifier can refuse one that was not
approved, and a send whose files the hook cannot read is refused without asking. `recipients` is every
address once, and `to`, `cc` and `bcc` say which field each one is in, since moving a hidden copy to Cc shows
that person to everybody. `options` is every other argument of the call exactly as it was given, and the same
for each file, because a send tool may take more than the hook has a name for (send the body as HTML, show a
file under another name, leave out the quoted message). The hook judges none of them: a verifier that wants
to hold the whole message refuses an option it does not know. `spend` is false in
observe mode, where the question must use nothing up. A send goes through only when `verify` exits 0
with `allow` as its first line within its time (the same contract as the permission_request hook).
Anything else refuses it, a crash and a `verify` that is no command included. The verifier has to answer
from something only the person can change, and to let one approval through once.

`mode` "observe" checks and logs every call the same way but refuses nothing, which shows what a
rule set would refuse before it is enforced. Each log line is one JSON object with the time, the
tool, the decision (draft, rule, approval, refused, would-refuse), the account, the recipients, the
thread, the subject, the body's hash, each attached file's path and hash, and the other arguments by name
(`options`), with the value only when it is true, false, a number or null, and else the word for its type.

The configuration is a JSON file:

    {
      "mode": "enforce",
      "send_tools": ["mcp__mail__send_email"],
      "draft_tools": ["mcp__mail__create_draft", "mcp__mail__update_draft"],
      "rules": [{"name": "weekly report", "account": "work", "thread": "18c2f00000000000",
                 "recipients": ["reports@example.org"]}],
      "approvals": "~/.config/claude-ops/mail-approvals",
      "verify": ["/path/to/did-they-approve"],
      "log": "~/.local/state/claude-ops/mail-guard.jsonl",
      "message": "Draft it for the person to send, or ask for an approval of this message."
    }

A rule without `account` or `thread` matches any. The tool's input is read as `account`, `to`, `cc`,
`bcc`, `thread_id`, `subject`, `body` and `attachments` (a list of paths or of `{"path": ...}` objects,
that list as a JSON string, or one path). The file is `--config`, else `CLAUDE_OPS_MAIL_GUARD_CONFIG`,
else `~/.config/claude-ops/mail-guard.json`. With no readable configuration nothing is checked: a
broken hook must never stop work.
It says so to the hook chain, which leaves a note (`claude_ops.hooks.ending`). A call of a send tool that this hook cannot read is refused, since
nothing else looks at it.

    python3 -P -m claude_ops.hooks.mail_guard [--config FILE]
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import unicodedata
from datetime import datetime, timezone
from email.utils import getaddresses
from pathlib import Path

from . import ending
from .permission_request import verified

DEFAULT_CONFIG = "~/.config/claude-ops/mail-guard.json"
DEFAULT_LOG = "~/.local/state/claude-ops/mail-guard.jsonl"


def load(argv: list[str]) -> dict | None:
    """The configuration from `--config`, the environment or the default file; None when unreadable."""
    path = None
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
    path = path or os.environ.get("CLAUDE_OPS_MAIL_GUARD_CONFIG") or DEFAULT_CONFIG
    try:
        with open(os.path.expanduser(path)) as f:
            cfg = ending.mapping(json.load(f))
    except (OSError, ValueError) as e:
        ending.unread(e, path, DEFAULT_CONFIG)
        return None
    return cfg if isinstance(cfg, dict) else None


#: the arguments the request names one by one. Every other argument of a call is one of its options
NAMED = ("account", "to", "cc", "bcc", "thread_id", "subject", "body", "attachments")


def recipients(tool_input: dict, fields: tuple[str, ...] = ("to", "cc", "bcc")) -> list[str]:
    """Every address in To, Cc and Bcc (or in the `fields` given), in lower case, once each, in order."""
    fields = [str(tool_input.get(k) or "").replace(";", ",") for k in fields]
    fields = [f for f in fields if f.strip()]
    try:
        # strict parsing (the default since Python 3.13) turns a whole list into one empty pair when
        # any part of it is unusual, which would read as "no recipients"
        pairs = getaddresses(fields, strict=False)
    except TypeError:  # an older Python without the strict argument
        pairs = getaddresses(fields)
    out: list[str] = []
    for _, addr in pairs:
        addr = addr.strip().lower()
        if addr and addr not in out:
            out.append(addr)
    return out


#: the arguments a send tool writes into the message's headers, where a line break starts another header
HEADER_ARGS = ("account", "from", "sender", "reply_to", "to", "cc", "bcc", "subject", "thread_id", "in_reply_to",
               "references", "message_id")


def _texts(value):
    """Every text in an argument, however deep in lists and objects, a JSON string of either read as what it holds."""
    if isinstance(value, str):
        yield value
        if value.strip()[:1] in ("[", "{"):
            try:
                value = json.loads(value)
            except ValueError:
                return
    if isinstance(value, dict):
        value = [*value, *value.values()]
    for item in value if isinstance(value, (list, tuple)) else ():
        yield from _texts(item)


def broken_header(tool_input: dict) -> str | None:
    """The first argument that would start a header of its own in the message, or None. The body may hold line breaks."""
    for name in (*HEADER_ARGS, "attachments"):
        if any(c != "\t" and (unicodedata.category(c) == "Cc" or c in "\u2028\u2029")
               for text in _texts(tool_input.get(name)) for c in text):
            return name
    return None


def body_hash(tool_input: dict) -> str:
    return hashlib.sha256(str(tool_input.get("body") or "").encode("utf-8")).hexdigest()


def attachment_paths(tool_input: dict) -> list[str] | None:
    """The files a call names in `attachments`, in order. None when the argument cannot be read as files
    (not a list, an item with no path, a string that is not valid JSON), which no approval can match."""
    value = tool_input.get("attachments")
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if not text.startswith("["):
            return [text]
        try:
            value = json.loads(text)
        except ValueError:
            return None
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:
        path = item if isinstance(item, str) else item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path.strip():
            return None
        out.append(path.strip())
    return out


def options(tool_input: dict) -> dict:
    """Every argument of a call that the request has no name of its own for, exactly as given."""
    return {k: v for k, v in tool_input.items() if k not in NAMED}


def file_options(tool_input: dict) -> list[dict]:
    """For each file `attachment_paths` lists, what the call says about it beside its path."""
    value = tool_input.get("attachments")
    if isinstance(value, str) and value.strip().startswith("["):
        value = json.loads(value)
    items = value if isinstance(value, list) else [value] if value else []
    return [{k: v for k, v in i.items() if k != "path"} if isinstance(i, dict) else {} for i in items]


def shown(given: dict) -> dict:
    """The options for a log: a flag, a number or null as it is, anything else only as the name of its type."""
    return {k: v if v is None or isinstance(v, (bool, int, float)) else type(v).__name__ for k, v in given.items()}


def file_digest(path: str) -> str | None:
    """The SHA-256 of a file's bytes, or None when it cannot be read."""
    h = hashlib.sha256()
    try:
        with open(os.path.expanduser(path), "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


class Attachments:
    """The files one call attaches, each read at most once, and how they compare with an approval."""

    def __init__(self, tool_input: dict):
        self.paths = attachment_paths(tool_input)
        self._digests: list[str | None] | None = None

    def digests(self) -> list[str | None]:
        if self._digests is None:
            self._digests = [file_digest(p) for p in self.paths or []]
        return self._digests

    def unreadable(self) -> str | None:
        """Why the hook cannot say which files this send attaches, or None when it can."""
        if self.paths is None:
            return "the send's attachments cannot be read as a list of files"
        for path in self.paths:
            if not os.path.isabs(os.path.expanduser(path)):
                # which file a relative path names depends on the send tool's own folder, which the guard cannot know
                return f"the attached file {path} is not an absolute path, so which file it names is unknown"
        for path, got in zip(self.paths, self.digests()):
            if got is None:
                return f"the attached file {path} cannot be read"
        return None

    def differs(self, rec: dict) -> str | None:
        """Why these files are not the ones `rec` approved, or None when they are, or when `rec` lists none."""
        if "attachments" not in rec:
            return None
        approved = rec.get("attachments")
        if not isinstance(approved, list):
            return "the approval's list of files cannot be read"
        want = sorted(str((a or {}).get("sha256") or "").lower() for a in approved if isinstance(a, dict))
        if len(want) != len(approved):
            return "the approval's list of files cannot be read"
        why = self.unreadable()
        if why:
            return why
        if len(self.paths) != len(want):
            return f"the approval lists {len(want)} file(s) and the send attaches {len(self.paths)}"
        left = list(want)
        for path, got in zip(self.paths, self.digests()):
            if got in left:
                left.remove(got)
            else:
                return f"the attached file {path} is not one of the approved files (its contents differ)"
        return None


def rule_for(cfg: dict, account: str, thread: str, to: list[str]) -> str | None:
    """The name of the first rule that allows this send, or None."""
    if not to:
        return None
    for i, r in enumerate(cfg.get("rules") or []):
        if not isinstance(r, dict):
            continue
        if r.get("account") and r["account"] != account:
            continue
        if r.get("thread") and r["thread"] != thread:
            continue
        allowed = {str(a).strip().lower() for a in r.get("recipients") or []}
        if allowed and set(to) <= allowed:
            return str(r.get("name") or f"rule {i + 1}")
    return None


def _open_approvals(cfg: dict, account: str, thread: str, to: list[str], now: datetime):
    """Each (file, record) of an unused, unexpired approval for this account, thread and recipient list,
    whatever body it approved."""
    folder = cfg.get("approvals")
    if not folder:
        return
    root = Path(os.path.expanduser(folder))
    if not root.is_dir():
        return
    for f in sorted(root.glob("*.json")):
        try:
            rec = json.loads(f.read_text())
            if not isinstance(rec, dict) or rec.get("used"):
                continue
            if datetime.fromisoformat(str(rec["expires"])) <= now:
                continue
            if (rec.get("account", "") != account or (rec.get("thread") or "") != thread
                    or sorted(str(a).strip().lower() for a in rec.get("recipients") or []) != sorted(to)):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        yield f, rec


def use_approval(cfg: dict, account: str, thread: str, to: list[str], digest: str, now: datetime,
                 *, mark: bool = True, files: Attachments | None = None) -> str | None:
    """The file name of an unused, unexpired approval for exactly this message (its files too, when the
    approval lists them), marked used; or None."""
    for f, rec in _open_approvals(cfg, account, thread, to, now):
        if rec.get("body_sha256") != digest:
            continue
        if (files or Attachments({})).differs(rec):
            continue
        if mark:
            rec["used"] = now.isoformat()
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, indent=1))
            os.replace(tmp, f)
        return f.name
    return None


def ask_verify(cfg: dict, tool: str, tool_input: dict, now: datetime, files: Attachments, *,
               spend: bool) -> tuple[bool, str]:
    """(whether the configured `verify` allows exactly this message, what it said)."""
    why = files.unreadable()
    if why:
        return False, f"{why}, so the approval check cannot be asked about this message"
    ok, said = verified(cfg, {
        "account": str(tool_input.get("account") or ""), "recipients": recipients(tool_input),
        **{k: recipients(tool_input, (k,)) for k in ("to", "cc", "bcc")},
        "thread": str(tool_input.get("thread_id") or ""), "subject": str(tool_input.get("subject") or ""),
        "body_sha256": body_hash(tool_input),
        "attachments": [{"path": p, "sha256": d, "options": o} for p, d, o in
                        zip(files.paths or [], files.digests(), file_options(tool_input))],
        "options": options(tool_input), "tool": tool, "time": now.isoformat(), "spend": spend})
    return ok, said if ok else f"the approval check did not allow this exact message ({said})"


def decide(cfg: dict, payload: dict, now: datetime | None = None) -> tuple[str, str]:
    """(decision, detail) for one tool call: "pass" for a tool the guard does not cover, "draft",
    "rule", "approval", "refused", or "would-refuse" in observe mode."""
    now = now or datetime.now(timezone.utc)
    tool = str(payload.get("tool_name") or "")
    ti = payload.get("tool_input") or {}
    draft = tool in (cfg.get("draft_tools") or [])
    if not draft and tool not in (cfg.get("send_tools") or []):
        return "pass", ""
    observe = cfg.get("mode") == "observe"
    broken = broken_header(ti)
    if broken:
        return ("would-refuse" if observe else "refused"), (
            f"the argument {broken} holds a line break or another control character, which can add a header to the "
            "message, a hidden recipient included. Write it on one line")
    if draft:
        return "draft", ""
    account, thread = str(ti.get("account") or ""), str(ti.get("thread_id") or "")
    to = recipients(ti)
    name = rule_for(cfg, account, thread, to)
    if name:
        return "rule", name
    files = Attachments(ti)
    if "verify" in cfg:                        # even one that names no command: it refuses, and never opens the folder
        ok, said = ask_verify(cfg, tool, ti, now, files, spend=not observe)
        if ok:
            return "approval", said
        why = (f"no rule allows a send from {repr(account) if account else 'this account'} to {', '.join(to) or 'nobody'}"
               + (f" in thread {thread}" if thread else "") + f", and {said}")
        return ("would-refuse" if observe else "refused"), why
    used = use_approval(cfg, account, thread, to, body_hash(ti), now, mark=not observe, files=files)
    if used:
        return "approval", used
    same_body = [rec for _, rec in _open_approvals(cfg, account, thread, to, now)
                 if rec.get("body_sha256") == body_hash(ti)]
    if same_body:
        # the approved text, and the files are what differ: say which, so the session attaches the approved files
        why = ("an unused approval for this account, these recipients, this thread and this body exists, but "
               f"{files.differs(same_body[0])}. Attach exactly the approved files, or ask for a new approval")
        return ("would-refuse" if observe else "refused"), why
    if next(_open_approvals(cfg, account, thread, to, now), None) is not None:
        # an approval for this account, thread and these recipients waits, so the body is what differs. Saying so
        # tells the session to send the approved text exactly, never to retry a send with its own wording
        why = ("an unused approval for this account, these recipients and this thread exists, but this body is not "
               "the approved one. Send the approved body exactly, character for character, or ask for a new approval")
        return ("would-refuse" if observe else "refused"), why
    why = (f"no rule allows a send from {repr(account) if account else 'this account'} to {', '.join(to) or 'nobody'}"
           + (f" in thread {thread}" if thread else "") + ", and no unused approval matches this exact message")
    return ("would-refuse" if observe else "refused"), why


def write_log(cfg: dict, payload: dict, decision: str, detail: str, now: datetime) -> None:
    ti = payload.get("tool_input") or {}
    line = {"time": now.isoformat(timespec="seconds"), "tool": payload.get("tool_name"), "decision": decision,
            "detail": detail, "account": ti.get("account"), "recipients": recipients(ti),
            "thread": ti.get("thread_id"), "subject": ti.get("subject"), "body_sha256": body_hash(ti)}
    paths = attachment_paths(ti)
    if paths is None or paths:
        line["attachments"] = (None if paths is None
                               else [{"path": p, "sha256": file_digest(p), **({"options": shown(o)} if o else {})}
                                     for p, o in zip(paths, file_options(ti))])
    if options(ti):
        line["options"] = shown(options(ti))
    path = Path(os.path.expanduser(cfg.get("log") or DEFAULT_LOG))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", errors="backslashreplace") as f:   # half a character loses no line
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def _is_enforced_send(cfg: dict, payload) -> bool:
    try:
        return payload.get("tool_name") in (cfg.get("send_tools") or []) and cfg.get("mode") != "observe"
    except Exception:  # noqa: BLE001 - no tool name to read, so no send tool
        return False


@ending.ends
def main(argv: list[str] | None = None) -> int:
    cfg = load(list(sys.argv[1:] if argv is None else argv))
    if cfg is None:
        return 0
    payload = json.load(sys.stdin)
    now = datetime.now(timezone.utc)
    try:
        decision, detail = decide(cfg, payload, now)
    except Exception as e:  # noqa: BLE001 - except a send: nothing else looks at it, and it cannot be taken back
        if _is_enforced_send(cfg, payload):
            print(f"Blocked: the mail guard could not read this send ({type(e).__name__}), so nothing checked it. "
                  "Give each argument the kind of value the tool describes and send it again. When every argument is "
                  "right, the guard's own settings or an approval record may be what it cannot read, and changing the "
                  "send does not help then.", file=sys.stderr)
            return 2
        raise
    if decision != "pass":
        try:
            write_log(cfg, payload, decision, detail, now)
        except Exception:  # noqa: BLE001 - a log line that cannot be written never turns a refusal into a pass
            pass
    if decision == "refused":
        extra = cfg.get("message") or "Draft it for the person to send, or ask for an approval of this exact message."
        print(f"Blocked: {detail}. {extra}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
