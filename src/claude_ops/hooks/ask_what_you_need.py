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

A report without headings is read by how its paragraphs open. CLAUDE_OPS_ASK_DECIDE is the opening that asks for
a decision (for example "You need to decide"), and a line that starts with it is held like the section. CLAUDE_OPS_ASK_NO_DECISION
is the opening that says nothing is asked (for example "You do not need to do anything"), and it is read like a
section that starts with "Nothing". Neither has a default, and the section is read as well when they are set.

A section that starts with "Nothing" is let through, with one exception. When it says a question is
waiting for the person (by default a phrase such as "on your phone", "on your list" or "awaiting your
answer", set with CLAUDE_OPS_ASK_WAITING, a regular expression, or "off" to turn the check off), the
line must name that question's id, an 8-character hexadecimal token with at least one digit, so the
person can match the line against their own list. A line with no id is held once. A line with an id
is checked when CLAUDE_OPS_ASK_OPEN_COMMAND names a command that prints the ids of the open
questions (one per line, or any text holding them), and held once when that id is not among them.
A command that is missing, fails, times out or prints no id at all lets the turn end, as the hook
does for anything unexpected. A line that says nothing is waiting ("Nothing new. The plan will
reach you from a colleague") is left alone, and so is one that denies it ("No question from me waits on
your phone").

It is a Stop hook because the problem is a tool that was NOT called, and the end of the turn is the
only moment that can be seen. It always fails open: an unexpected input lets the turn end, because
a hook that crashes would be worse than one missed question. And it cannot loop: when the stop was
already held once (`stop_hook_active`), the second stop goes through.

With a config for `claude_ops.hooks.reply_gate`, the same hook also holds a final text that is too long for the chat,
and what that module says there (it counts its own holds, so it may hold a second stop too). An ask that is held for
is said first and alone.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

from ..transcript import ended_turn, is_tool_result

HEADING_TEXT = os.environ.get("CLAUDE_OPS_ASK_HEADING", "What I need from you")
DECIDE_TEXT = os.environ.get("CLAUDE_OPS_ASK_DECIDE", "")
NO_DECISION_TEXT = os.environ.get("CLAUDE_OPS_ASK_NO_DECISION", "")
NEXT_HEADING = re.compile(r"^\s{0,3}(?:#{1,6}\s|\*{2}[^*]+\*{2}\s*$|---\s*$)")
ASK_TOOLS = tuple(t.strip() for t in os.environ.get("CLAUDE_OPS_ASK_TOOLS", "AskUserQuestion").split(",")
                  if t.strip()) or ("AskUserQuestion",)
NOTHING = re.compile(r"^\W*(nothing|none|no asks?|nothing for now)\b", re.I)
WAITING_DEFAULT = (r"\b(?:on|to) your (?:phone|device|list)\b|\bawaiting your (?:answer|reply|decision)\b"
                   r"|\bwaits? (?:on|for) you\b|\bwaiting (?:on|for) your (?:answer|reply|decision)\b")
#: the end of a clause whose subject is "no question", "nothing" or "none of my questions". Only these small words may
#: stand between it and the waiting phrase. A comma, "the", "your", a number, "beyond" or "else" ends it, since "Nothing
#: new, your answer" and "Nothing beyond the two questions" say that something does wait.
_SMALL = (r"(?:longer|new|now|open|still|currently|yet|right|here|left|of|from|me|mine|my|them|this|chat|for|you|have|"
          r"questions?|tasks?|decisions?|approvals?|requests?|items?|plans?|is|are|waits?|waiting|"
          r"for your (?:answer|reply|decision))")
_DENIED = re.compile(rf"\b(?:no|nothing|none)(?:[ \t]+{_SMALL})*[ \t]*$", re.I)
_ONLY_SMALL = re.compile(rf"(?:[ \t]+{_SMALL})*[ \t]*", re.I)
#: a question that comes to the person on a later day, as in "On Monday the question comes back to your phone". Both must hold,
#: a verb of coming right before the "to your phone", and a day named before it in the same sentence. Without a day it may
#: be there already, and "is back on your phone" says that it is.
_COMES = re.compile(r"\b(?:comes?|goes?|returns?)(?:[ \t]+(?:back|again|out|over))*[ \t]+$", re.I)
_LATER_DAY = re.compile(r"\b(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|tomorrow|next week|\d{1,2} (?:jan|feb|mar|apr|may|jun|jul|aug|"
                        r"sep|oct|nov|dec)[a-z]*)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?][ \t\n]|\n")
#: a thing that is not there yet, as in "I write to you when the box works on your phone". The clause starts with when, until
#: or once, has no comma, and its verb stands right before the phrase, so "waits until Monday on your phone" is no such
#: clause. One that names a question or an answer is not let through.
_NOT_YET = re.compile(r"\b(?:when|until|once(?![ \t]+(?:and|or|more|again|already|by|on|in|at)\b))\b"
                      r"(?![^,.;:!?\n]*\b(?:questions?|answers?|approvals?|decisions?|requests?|tasks?)\b)"
                      r"[^,.;:!?\n]*\b(?:is|are|works?|appears?|arrives?|shows?)[ \t]+$", re.I)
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


def _comes_later(before: str) -> bool:
    """Whether the sentence so far says that something comes to the person on a named day."""
    return bool(_COMES.search(before) and _LATER_DAY.search(_SENTENCE_END.split(before)[-1]))


def says_waiting(body: str, pattern: re.Pattern) -> bool:
    """Whether `body` says that a question waits: `pattern` is in it at least once where the sentence does not deny it, name a later day for it
    or speak of a thing that is not there yet."""
    denied_to = None
    for m in pattern.finditer(body):
        if m.group(0).lower().startswith("to ") and _comes_later(body[:m.start()]):
            continue
        if m.group(0).lower().startswith("on ") and _NOT_YET.search(body[:m.start()]):
            continue
        if (_DENIED.search(body[:m.start()])
                or denied_to is not None and _ONLY_SMALL.fullmatch(body[denied_to:m.start()])):
            denied_to = m.end()
        else:
            return True
    return False


def waiting_claim(body: str, ids: set[str] | None = None, pattern: re.Pattern | None = None,
                  where: str = f"'{HEADING_TEXT}' section") -> str | None:
    """Why a "Nothing" section that says a question waits may not end the turn yet, or None.

    `ids` is the set of open question ids when it is known (a command said), else None. `where` names the part
    of the report that is meant."""
    pattern = waiting_re() if pattern is None else pattern
    if pattern is None or not says_waiting(body, pattern):
        return None
    named = [m.group(0).lower() for m in ID_TOKEN.finditer(body)]
    first = " ".join(body.split())[:160]
    if not named:
        return (
            f"From the ask-what-you-need hook. Your {where} says a question is "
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
            f"From the ask-what-you-need hook. Your {where} says a question is "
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


def opened(message: str, opening: str) -> list[str]:
    """What follows `opening` in each paragraph that has a line starting with it, outside code blocks. A bold
    mark or a list mark before it does not count."""
    words = r"\s+".join(re.escape(w) for w in opening.split())
    if not words:
        return []
    start, found, code = re.compile(rf"^[\s*_-]*{words}\b(.*)$", re.I), [], False
    lines = message.splitlines()
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            code = not code
        elif not code and (m := start.match(line)):
            body = [m.group(1)]
            for nxt in lines[i + 1:]:
                if not nxt.strip() or NEXT_HEADING.match(nxt):
                    break
                body.append(nxt)
            found.append(" ".join(body).strip(" *_"))
    return found


def _nothing(body: str, where: str) -> str | None:
    """Why a part of the report that says nothing is asked may not end the turn yet, or None."""
    pattern = waiting_re()
    if pattern is None or not says_waiting(body, pattern):
        return None
    return waiting_claim(body, open_ids() if ID_TOKEN.search(body) else None, pattern, where)


def _unasked(body: str, what: str, tools: tuple[str, ...], instead: str = "") -> str:
    """The words for a request that was written and not asked."""
    return (
        f"From the ask-what-you-need hook. Your message has {what}, and you did not call {tools[0]} this turn:\n\n"
        f"    {' '.join(body.split())[:160]}\n\n"
        f"Call {tools[0]} now, one question per real decision (up to four), each with real "
        "options and your recommendation first. If an item is yours to settle (by reading a file, "
        f"running a command or checking git), settle it instead and remove it from the text.{instead}"
    )


def check(records: list[dict], heading: str = HEADING_TEXT, tools: tuple[str, ...] = ASK_TOOLS,
          decide: str = DECIDE_TEXT, no_decision: str = NO_DECISION_TEXT) -> str | None:
    """Why this turn may not end yet, or None when it may. A call of any of `tools` counts as the ask. `decide` and
    `no_decision` are the openings of a report without headings, and an empty one is not looked for."""
    start = 0
    for i in range(len(records) - 1, -1, -1):
        if records[i].get("type") == "user" and not is_tool_result(records[i]):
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
    why, body = None, section_text(final_text, heading)
    if body is not None:
        why = (_nothing(body, f"'{heading}' section") if NOTHING.match(body)
               else _unasked(body, f"a '{heading}' section that is not 'Nothing'", tools))
    instead = (f" If it was asked in an earlier turn and still waits, start the paragraph with '{no_decision}' and name "
               "the question's id.") if no_decision else ""
    for body in opened(final_text, decide):
        where = f"paragraph that starts with '{decide}'"
        why = why or (_nothing(body, where) if NOTHING.match(body) else _unasked(body, f"a {where}", tools, instead))
    for body in opened(final_text, no_decision):
        why = why or _nothing(body, f"paragraph that starts with '{no_decision}'")
    return why


def _reply_gate(event: dict, records: list[dict]) -> str | None:
    """What `reply_gate` holds the turn for, when a config for it exists. It runs on a second stop too, because it
    counts its own holds and lets go by itself."""
    try:
        from . import reply_gate
        cfg = reply_gate.load()
        return reply_gate.check(event, cfg, records=records) if cfg else None
    except Exception:  # noqa: BLE001 - fail open
        return None


def main() -> int:
    try:
        event = json.load(sys.stdin)
        if not event.get("transcript_path"):
            return 0
        records = ended_turn(event)
    except Exception:  # noqa: BLE001 - fail open
        return 0
    why = None
    if not event.get("stop_hook_active"):
        try:
            why = check(records)
        except Exception:  # noqa: BLE001 - fail open
            why = None
    # the ask is said alone and at once: the gate runs programs of the setup, and the time a Stop hook has may end
    # before they do
    reason = why or _reply_gate(event, records)
    if reason:
        print(json.dumps(feedback(reason)))
    return 0


def feedback(reason: str) -> dict:
    """The Stop hook output that keeps the turn going with `reason`, shown as feedback, not an error."""
    return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": reason}}


if __name__ == "__main__":
    sys.exit(main())
