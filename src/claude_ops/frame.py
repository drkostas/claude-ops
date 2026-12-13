"""The frame Claude Code draws around a session's input line, read from the text of its screen.

Claude Code draws the input line between two rules. The lower rule is a plain run of box-drawing
characters. The upper rule carries the session's title set inside it, at its right end. Every
reader of "is the input box on screen" goes through this module, so a change to how the frame is
drawn is met in one place, not in each reader separately.

This module imports nothing else from the package, so both `chat` and `update` can use it.
"""
from __future__ import annotations

import re

#: the characters Claude Code draws its rules from, box frame included
RULE_CHARS = frozenset(chr(c) for c in range(0x2500, 0x2580))
#: a dialog's choice under its cursor ("❯ 1. Yes"), which is not the input line
OPTION = re.compile(r"^❯\s*\d+\.\s")
#: the horizontal strokes a rule is drawn with, light and heavy, plain and dashed. A vertical
#: stroke (a table's "│") never ends a rule, so a table row is never read as one
_ACROSS = "─━┄┅┈┉╌╍═"
#: a title set inside the upper rule: any text, then a space and the rule's last strokes
_TITLED = re.compile(rf"\s[{_ACROSS}]+$")


def rule_line(ln: str) -> bool:
    """Whether a line is a plain rule: three characters or more, at least three in four of them box
    drawing. The rule under the input line is all box drawing, and so is the rule above it when the
    session has no title or a short one."""
    t = ln.strip()
    if len(t) < 3:
        return False
    return sum(c in RULE_CHARS for c in t) >= 0.75 * len(t)


def top_rule(ln: str) -> bool:
    """Whether a line can be the rule above the input line: a plain rule, or a line that ends in a
    space and the rule's own strokes, which is how the title is set inside it.

    The share of box drawing on that line says nothing, because the title can be any length. A title
    of 120 characters on a pane 234 wide leaves the line 44 per cent box drawing, and a title longer
    than the pane is cut with an ellipsis, so the line starts with the title and keeps one stroke at
    its end. A reader that asked for three strokes in four found no input box under either title,
    and so took no message for that session. The end of the line is the part that never changes.
    """
    t = ln.strip()
    return rule_line(t) or bool(_TITLED.search(t))


def input_line(lines: list[str]) -> int | None:
    """Where a session's input line is, found by the box's own frame rather than by counting lines.

    Claude Code frames the input line between two drawn rules, and lists a session's background
    tasks below the lower rule, one line each. So the input line's distance from the bottom of the
    screen grows with the work the session has in flight, and no fixed count can stand for "the
    input box": a session with fourteen tasks listed keeps its box nine lines up, where a reader
    that looked at the last eight lines found no input line at all and refused every message.

    Both rules are required, which is what tells the box from a "❯" written in prose or left behind
    in an answered question's echo: neither of those has a rule on both sides. The upper rule is
    read by `top_rule`, since it carries the session's title. The lower one is a plain rule.
    Everything below the lower rule is the status area and says nothing about whether a message can
    be sent.
    """
    for i in range(len(lines) - 1, -1, -1):
        ln = lines[i].strip()
        if not ln.startswith("❯") or OPTION.match(ln):
            continue
        if i and top_rule(lines[i - 1]) and i + 1 < len(lines) and rule_line(lines[i + 1]):
            return i
    return None


def title(screen: str | None) -> str | None:
    """The title set inside the rule above the input line, or None when there is no input box on the
    screen or the rule carries no title. A title too long for the pane comes back as Claude Code
    drew it, cut and ending in "…"."""
    lines = [ln for ln in (screen or "").splitlines() if ln.strip()]
    at = input_line(lines)
    if not at:
        return None
    words = lines[at - 1].strip().strip("".join(RULE_CHARS)).strip()
    return words or None


def titled(screen: str | None, name: str) -> bool:
    """Whether the session on this screen shows `name` as its title: the same text, or, when Claude
    Code cut the title to fit the pane, `name` starting with what it kept."""
    shown = title(screen)
    if not shown or not name:
        return False
    if shown == name:
        return True
    return shown.endswith("…") and len(shown) > 1 and name.startswith(shown[:-1].rstrip())
