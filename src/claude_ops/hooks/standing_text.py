"""Keep a text of rules in front of every session, also after a compaction (a hook for SessionStart and UserPromptSubmit).

A compaction replaces the conversation by a summary, and a rule that only stood in the conversation is gone. This hook
adds the whole text of one file to a session, letter for letter,

- when a session begins, and at once after every compaction or /clear (SessionStart);
- in a session that runs already, at the start of its next turn (UserPromptSubmit), never in the middle of one.

It adds each version of the text once. At the start of a turn it looks for the text in the transcript, behind the newest
compaction, and adds it again when it did not arrive. So a changed file reaches every session at its next turn.

Claude Code cuts what one hook adds at 10,000 characters. So a longer text goes in parts, one hook command for each:

    "hooks": {
      "SessionStart":     [{"hooks": [{"type": "command", "timeout": 10, "command":
                            "python3 -P -m claude_ops.hooks.standing_text --file /path/to/rules.md --part 1 --of 2"},
                                      {"type": "command", "timeout": 10, "command":
                            "python3 -P -m claude_ops.hooks.standing_text --file /path/to/rules.md --part 2 --of 2"}]}],
      "UserPromptSubmit": [ the same two ]
    }

`--check` says how many parts the file needs and exits 1 when `--of` is too small. A text that outgrew its parts is never
cut in silence: its last part then names the file and asks the session to read the rest.

`--quiet S` leaves a person alone who is writing with the session: at a prompt it adds the text only when the session
last answered more than S seconds ago. `--sent REGEX` names the prompts that a program sent, which need no such rest.
`--kept FOLDER` is the folder of `claude_ops.kept_rules`. A session whose loaded copy holds the text does not get it twice.

A subagent and a session without a person (`claude -p`, the Agent SDK) get nothing. The hook never refuses anything and
always exits 0, also for a command line it cannot read. When it cannot do its work it writes one line to `faults.log` in its state folder, which is
`CLAUDE_OPS_STANDING_TEXT`, else `~/.local/state/claude-ops/standing-text`.

`--arrived TRANSCRIPT` prints what a session has, read from its transcript alone: each part, and when it arrived.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import mmap
import os
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from ..kept_rules import MOST, loaded

BOUNDARY = b'"subtype":"compact_boundary"'            # inside a text its quotes are escaped, so only the real line matches
ADDED = b'"hook_additional_context"'
ROOM = 700                                            # of MOST, for the lines around the text


def folder() -> Path:
    return Path(os.environ.get("CLAUDE_OPS_STANDING_TEXT") or Path.home() / ".local/state/claude-ops/standing-text")


def _long(text: str) -> int:
    """How long Claude Code finds it. It counts UTF-16 units, so one emoji is two."""
    return len(text.encode("utf-16-le")) // 2


def pieces(text: str, most: int = MOST - ROOM) -> list[str]:
    """The text in parts of at most `most`, cut between lines. Joined with a newline they are the text again."""
    out: list[str] = []
    now: list[str] = []
    size = 0
    for line in text.rstrip().split("\n"):
        long = _long(line) + 1
        if long > most:
            raise ValueError(f"one line of the text has {long} characters, and a part holds {most}")
        if now and size + long > most:
            out.append("\n".join(now))
            now, size = [], 0
        now.append(line)
        size += long
    return [*out, "\n".join(now)]


def part(file: Path, text: str, n: int, of: int) -> str | None:
    """What part `n` of `of` adds to a session, or None when the text needs fewer parts."""
    got = pieces(text)
    if n > len(got):
        return None
    mark = hashlib.sha256(text.encode()).hexdigest()[:12]
    head = (f"Standing rules from the person you work for, part {n} of {len(got)}, word for word from {file} (version {mark}). "
            "They hold from now on in this session, also in work you have begun, and an older version above no longer "
            "holds. Do not answer this.")
    tail = ""
    if n == of < len(got):
        tail = f"\n\nThis is not the whole text, {len(got) - of} more part(s) did not fit. Read {file} whole before you go on."
    return f"{head}\n\n{got[n - 1]}{tail}"


def _since_compaction(transcript: Path) -> Iterator[bytes]:
    """The transcript's lines behind its newest compaction, oldest first."""
    with transcript.open("rb") as f:
        if os.fstat(f.fileno()).st_size == 0:
            return
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            m.seek(max(m.rfind(BOUNDARY), 0))
            while line := m.readline():
                yield line


def _record(line: bytes) -> dict:
    try:
        got = json.loads(line)
    except ValueError:                                # the last line may be half written
        return {}
    return got if isinstance(got, dict) else {}


def _at(record: dict) -> float:
    try:
        return dt.datetime.fromisoformat(str(record.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def arrived(transcript: Path, text: str) -> float | None:
    """When a hook put exactly this text into the conversation as it is now, or None."""
    for line in _since_compaction(transcript):
        if ADDED in line:
            d = _record(line)
            content = (d.get("attachment") or {}).get("content")
            if (d.get("attachment") or {}).get("type") == "hook_additional_context" and not d.get("isSidechain") \
                    and text in (content if isinstance(content, list) else [content]):
                return _at(d)
    return None


def last_answer(transcript: Path) -> float:
    """When the session last said or did something, 0 when it did nothing since its newest compaction."""
    at = 0.0
    for line in _since_compaction(transcript):
        if b'"type":"assistant"' in line:
            d = _record(line)
            if d.get("type") == "assistant" and not d.get("isSidechain"):
                at = max(at, _at(d))
    return at


def _mark(session: str, n: int) -> Path | None:
    # a session id is a file name here, so anything that could leave the folder is refused
    return None if not session or "/" in session or session.startswith(".") else folder() / f"{session}.{n}"


def _handed(mark: Path, text: str) -> float:
    """When this text was last given to the session, 0 when it never was."""
    try:
        sha, at = mark.read_text(encoding="utf-8").split()
        return float(at) if sha == hashlib.sha256(text.encode()).hexdigest() else 0.0
    except (OSError, ValueError):
        return 0.0


def _in_copy(kept: str | None, session: str, text: str) -> bool:
    copy = loaded(kept, session) if kept else None
    try:
        return bool(copy) and text.strip() in Path(str(copy)).read_text(encoding="utf-8")
    except OSError:
        return False


def owes(payload: dict, text: str, whole: str, mark: Path, *, quiet: float, sent: str | None, kept: str | None) -> bool:
    """Whether the session has to get `text`, a part of `whole`, at this event."""
    event, session = payload.get("hook_event_name"), str(payload.get("session_id"))
    if _in_copy(kept, session, whole):
        return False
    if event == "SessionStart" and payload.get("source") in ("compact", "clear"):
        return True                                   # the conversation before it is gone, whatever the transcript says
    transcript = Path(str(payload.get("transcript_path") or ""))
    there = transcript.is_file()
    if there and arrived(transcript, text) is not None:
        return False
    if event == "SessionStart":
        return True
    answered = last_answer(transcript) if there else 0.0
    if (given := _handed(mark, text)) and answered <= given:
        return False                                  # given a moment ago, and Claude Code may not have written it yet
    by_program = sent is not None and re.search(sent, str(payload.get("prompt") or "")[:400]) is not None
    return by_program or max(time.time() - answered, 0.0) >= quiet


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _fault(why: str) -> None:
    try:
        folder().mkdir(parents=True, exist_ok=True, mode=0o700)
        with (folder() / "faults.log").open("a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now().astimezone().isoformat(timespec='seconds')} {why}\n")
    except OSError:
        pass


def _hook(args: argparse.Namespace) -> None:
    payload = json.load(sys.stdin)
    event = payload.get("hook_event_name")
    if event not in ("SessionStart", "UserPromptSubmit") or payload.get("agent_id") \
            or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return
    mark = _mark(str(payload.get("session_id") or ""), args.part)
    whole = args.file.read_text(encoding="utf-8")
    if not whole.strip():
        raise ValueError("the text is empty")
    text = part(args.file, whole, args.part, args.of)
    if mark is None or text is None or not owes(payload, text, whole, mark, quiet=args.quiet, sent=args.sent, kept=args.kept):
        return
    _write(mark, f"{hashlib.sha256(text.encode()).hexdigest()} {time.time()}")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="standing_text", description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--file", type=Path, required=True)
    ap.add_argument("--part", type=int, default=1)
    ap.add_argument("--of", type=int, default=1)
    ap.add_argument("--quiet", type=float, default=0.0, metavar="S")
    ap.add_argument("--sent", metavar="REGEX")
    ap.add_argument("--kept", metavar="FOLDER")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--arrived", type=Path, metavar="TRANSCRIPT")
    given = sys.argv[1:] if argv is None else argv
    try:
        args = ap.parse_args(given)
    except SystemExit as e:
        # ⛔ argparse ends with 2, and Claude Code reads a 2 of a prompt hook as "erase this prompt". So one wrong word in the
        # settings, or a flag that an older package does not know, would stop every session.
        if not e.code or {"--check", "--arrived"} & {a.split("=")[0] for a in given}:
            raise
        _fault(f"its command line cannot be read: {' '.join(given)}"[:300])
        return 0
    if args.check or args.arrived:
        whole = args.file.read_text(encoding="utf-8")
        need = len(pieces(whole))
        if args.check:
            print(f"{args.file} needs {need} part(s), and {args.of} are wired")
            return int(need > args.of)
        missing = 0
        for n in range(1, need + 1):
            at = arrived(args.arrived, part(args.file, whole, n, max(need, args.of)) or "")
            missing += at is None
            print(f"part {n} of {need}: " + ("missing" if at is None else
                                            f"arrived {dt.datetime.fromtimestamp(at).astimezone().isoformat(timespec='seconds')}"))
        return int(missing > 0)
    try:
        _hook(args)
    except Exception as e:                            # a broken hook must never stop work
        _fault(f"part {args.part}: {type(e).__name__}: {e}"[:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())
