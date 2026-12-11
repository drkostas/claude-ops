"""Stop hook. A report section that asks the user for something must be asked with AskUserQuestion.

If your chats end their reports with a section such as "What I need from you", the asks in it are
easy to miss as prose, and then they come back in the next report. This hook keeps the turn going
when that section says anything other than "Nothing" and no AskUserQuestion was called since the
user last spoke, and tells Claude why.

It answers with `hookSpecificOutput.additionalContext`, Claude Code's channel for feedback that is
not an error: the conversation continues under the same loop protections as a blocked stop, and
the terminal shows "Stop hook feedback" instead of a red "Stop hook error".

The heading is configurable with CLAUDE_OPS_ASK_HEADING (default "What I need from you"), and the
tools that count as asking with CLAUDE_OPS_ASK_TOOLS, a comma-separated list of tool names (default
"AskUserQuestion"). A setup that asks people through another tool (a task on their phone, for
example, an MCP tool) names it first, and the hook's words then tell the session to call that one.

A section that starts with "Nothing" is let through, with one exception. When it says a question is
waiting for the person (by default a phrase such as "on your phone", "on your list" or "awaiting your
answer", set with CLAUDE_OPS_ASK_WAITING, a regular expression, or "off" to turn the check off), the
line must name that question's id, an 8-character hexadecimal token with at least one digit, so the
person can match the line against their own list. A line with no id is held once. A line with an id
is checked when CLAUDE_OPS_ASK_OPEN_COMMAND names a command that prints the ids of the open
questions (one per line, or any text holding them), and held once when that id is not among them.
A command that is missing, fails, times out or prints no id at all lets the turn end, as the hook
does for anything unexpected. A line that says nothing is waiting ("Nothing new. The plan will
reach you from a colleague") is left alone.

It is a Stop hook because the problem is a tool that was NOT called, and the end of the turn is the
only moment that can be seen. It always fails open: an unexpected input lets the turn end, because
a hook that crashes would be worse than one missed question. And it cannot loop: when the stop was
already held once (`stop_hook_active`), the second stop goes through.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

HEADING_TEXT = os.environ.get("CLAUDE_OPS_ASK_HEADING", "What I need from you")
NEXT_HEADING = re.compile(r"^\s{0,3}(?:#{1,6}\s|\*{2}[^*]+\*{2}\s*$|---\s*$)")
ASK_TOOLS = tuple(t.strip() for t in os.environ.get("CLAUDE_OPS_ASK_TOOLS", "AskUserQuestion").split(",")
                  if t.strip()) or ("AskUserQuestion",)
NOTHING = re.compile(r"^\W*(nothing|none|no asks?|nothing for now)\b", re.I)
WAITING_DEFAULT = (r"\b(?:on|to) your (?:phone|device|list)\b|\bawaiting your (?:answer|reply|decision)\b"
                   r"|\bwaits? (?:on|for) you\b|\bwaiting (?:on|for) your (?:answer|reply|decision)\b")
ID_TOKEN = re.compile(r"(?<![0-9A-Za-z])(?=[0-9a-f]*[0-9])[0-9a-f]{8}(?![0-9A-Za-z])")
OPEN_COMMAND_SECONDS = 10


def waiting_re(text: str | None = None) -> re.Pattern | None:
    """The phrase that says a question waits for the person, or None when the check is off."""
    text = os.environ.get("CLAUDE_OPS_ASK_WAITING", WAITING_DEFAULT) if text is None else text
    if not text.strip() or text.strip().lower() == "off":
        return None
    try:
        return re.compile(text, re.I)
    except re.error:
        return None


def open_ids(command: str | None = None) -> set[str] | None:
    """The 8-character ids the command prints, or None when it cannot say (not set, failed, no ids)."""
    command = os.environ.get("CLAUDE_OPS_ASK_OPEN_COMMAND", "") if command is None else command
    if not command.strip():
        return None
    try:
        done = subprocess.run(shlex.split(command), capture_output=True, text=True,
                              timeout=OPEN_COMMAND_SECONDS, check=False, stdin=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 - a missing or slow command lets the turn end
        return None
    if done.returncode != 0:
        return None
    ids = {m.group(0).lower() for m in ID_TOKEN.finditer(done.stdout)}
    return ids or None


def waiting_claim(body: str, ids: set[str] | None = None, pattern: re.Pattern | None = None) -> str | None:
    """Why a "Nothing" section that says a question waits may not end the turn yet, or None.

    `ids` is the set of open question ids when it is known (a command said), else None."""
    pattern = waiting_re() if pattern is None else pattern
    if pattern is None or not pattern.search(body):
        return None
    named = [m.group(0).lower() for m in ID_TOKEN.finditer(body)]
    first = " ".join(body.split())[:160]
    if not named:
        return (
            "From the ask-what-you-need hook. Your '" + HEADING_TEXT + "' section says a question is "
            f"waiting for the person, but names no question id:\n\n    {first}\n\n"
            "Add the id (8 characters, as it shows on their list of open questions) of each question "
            "that waits, so the line can be matched against that list. If nothing is waiting, "
            "say so instead."
        )
    if ids is None:
        return None
    gone = [n for n in named if not any(i.startswith(n) or n.startswith(i) for i in ids)]
    if gone and len(gone) == len(named):
        return (
            "From the ask-what-you-need hook. Your '" + HEADING_TEXT + "' section says a question is "
            f"waiting for the person and names {', '.join(gone)}, but that id is not among the open "
            f"questions:\n\n    {first}\n\n"
            "Read the open questions again. If the question was answered or closed, do not say it "
            "waits. If it is another one, name its id."
        )
    return None


def heading_re(text: str = HEADING_TEXT) -> re.Pattern:
    words = r"\s+".join(re.escape(w) for w in text.split())
    return re.compile(rf"^\s{{0,3}}(?:#{{1,6}}\s*|\*{{1,2}}\s*)?{words}\b[:*\s]*$", re.I)


def section_text(message: str, heading: str = HEADING_TEXT) -> str | None:
    """The body of the section, or None when there is no such section."""
    pat = heading_re(heading)
    lines = message.splitlines()
    for i, line in enumerate(lines):
        if pat.match(line.strip()):
            body: list[str] = []
            for nxt in lines[i + 1:]:
                if NEXT_HEADING.match(nxt) and body:
                    break
                body.append(nxt)
            return "\n".join(body).strip()
    return None


def _is_tool_result(rec: dict) -> bool:
    """A tool result is stored as a user record, but it is not the user speaking."""
    content = (rec.get("message") or {}).get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def check(records: list[dict], heading: str = HEADING_TEXT, tools: tuple[str, ...] = ASK_TOOLS) -> str | None:
    """Why this turn may not end yet, or None when it may. A call of any of `tools` counts as the ask."""
    start = 0
    for i in range(len(records) - 1, -1, -1):
        if records[i].get("type") == "user" and not _is_tool_result(records[i]):
            start = i
            break
    asked, final_text = False, ""
    for rec in records[start:]:
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list):
            if rec.get("type") == "assistant" and isinstance(content, str):
                final_text = content
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") in tools:
                asked = True
            elif block.get("type") == "text" and rec.get("type") == "assistant":
                final_text = block.get("text") or final_text
    if asked:
        return None
    body = section_text(final_text, heading)
    if body is None:
        return None
    if NOTHING.match(body):
        pattern = waiting_re()
        if pattern is None or not pattern.search(body):
            return None
        return waiting_claim(body, open_ids() if ID_TOKEN.search(body) else None, pattern)
    first = " ".join(body.split())[:160]
    return (
        f"From the ask-what-you-need hook. Your message has a '{heading}' section that is not "
        f"'Nothing', and you did not call {tools[0]} this turn:\n\n"
        f"    {first}\n\n"
        f"Call {tools[0]} now, one question per real decision (up to four), each with real "
        "options and your recommendation first. If an item is yours to settle (by reading a file, "
        "running a command or checking git), settle it instead and remove it from the section."
    )


def main() -> int:
    try:
        event = json.load(sys.stdin)
        if event.get("stop_hook_active") or not event.get("transcript_path"):
            return 0
        with open(event["transcript_path"], encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh if line.strip()]
        reason = check(records)
    except Exception:  # noqa: BLE001 - fail open
        return 0
    if reason:
        print(json.dumps(feedback(reason)))
    return 0


def feedback(reason: str) -> dict:
    """The Stop hook output that keeps the turn going with `reason`, shown as feedback, not an error."""
    return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": reason}}


if __name__ == "__main__":
    sys.exit(main())
