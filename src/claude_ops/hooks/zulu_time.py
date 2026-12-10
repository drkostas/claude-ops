"""Write the local time beside every UTC time a command printed, so a session stops quoting UTC as local time.

Many tools print times in UTC and mark them with a Z (`2026-11-30T13:26:43Z`). Nothing in such a time
says that it is not the reader's clock, so a session that copies the digits into a report is wrong by
the zone's offset, an hour in the winter of a zone at UTC+1. This is a PostToolUse hook for Bash. It
reads what the command printed and adds one short line of context for each distinct time that ends in Z:

    2026-11-30T13:26:43Z is 14:26:43 in Europe/Berlin (UTC+01:00)

It says nothing when it has nothing to add. A time with no zone (`13:26`), a time that carries its own
offset (`+02:00`), a date with no time, a time with no date, a word that only ends in Z, and a time whose
local reading is the same as the UTC one (a machine on UTC, or a zone at offset zero on that date) are
all left alone. The offset is read for the instant itself, so a winter date and a summer date in one
output each get their own.

Settings (environment variables):
  CLAUDE_OPS_TIMEZONE   an IANA zone name such as Europe/Berlin; else TZ; else the machine's own zone
  CLAUDE_OPS_ZULU_MAX   the most times noted for one command (default 5); the rest are counted
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone, tzinfo

try:  # zoneinfo is in the standard library from Python 3.9, and a machine can still lack its data
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment,misc]

DEFAULT_MAX = 5
SCAN_CAP = 2_000_000  # characters read from one result, so a huge output cannot slow the next step

# A date, a T or a space, a time of day, then a Z that ends the word. Neither side may touch a letter or
# a digit, so `X2026-...` and `...43Zulu` are not times, and `+02:00` or no zone at all never match.
ZULU = re.compile(
    r"(?<![0-9A-Za-z])"
    r"(?P<date>\d{4}-\d{2}-\d{2})[T ]"
    r"(?P<time>\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?)"
    r"Z(?![0-9A-Za-z])")


def zone_name() -> str | None:
    """The IANA name of the zone to show times in, from the settings, else the machine's own link."""
    for key in ("CLAUDE_OPS_TIMEZONE", "TZ"):
        v = (os.environ.get(key) or "").strip().lstrip(":")
        if v:
            return v
    try:
        target = os.path.realpath("/etc/localtime")
    except OSError:
        return None
    marker = "zoneinfo/"
    return target.split(marker, 1)[1] if marker in target else None


def local_zone(name: str | None) -> tuple[tzinfo | None, str]:
    """The zone to convert into and the name to print for it. With no usable name, the machine's own rules."""
    if name and ZoneInfo is not None:
        try:
            return ZoneInfo(name), name
        except Exception:  # noqa: BLE001 - an unknown name falls back to the machine's own zone
            pass
    return None, "local time"


def parse(date: str, clock: str) -> datetime | None:
    """The UTC instant a matched date and time name, or None when the date or the time does not exist."""
    h, m, *rest = clock.replace(",", ".").split(":")
    try:
        sec = float(rest[0]) if rest else 0.0
        y, mo, d = (int(x) for x in date.split("-"))
        return datetime(y, mo, d, int(h), int(m), int(sec), tzinfo=timezone.utc)
    except ValueError:
        return None


def offset_text(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def note(raw: str, date: str, clock: str, zone: tzinfo | None, label: str) -> str | None:
    """The one line for one time, or None when the local reading would add nothing."""
    utc = parse(date, clock)
    if utc is None:
        return None
    local = utc.astimezone(zone) if zone is not None else utc.astimezone()
    delta = local.utcoffset() or timedelta(0)
    if delta == timedelta(0):
        return None
    shown = local.strftime("%H:%M:%S") if clock.count(":") >= 2 else local.strftime("%H:%M")
    if local.date() != utc.date():
        shown = f"{local:%Y-%m-%d} {shown}"
    return f"{raw} is {shown} in {label} ({offset_text(delta)})"


def times_in(text: str) -> list:
    """Each distinct time ending in Z, in the order it first appears."""
    seen, out = set(), []
    for m in ZULU.finditer(text[:SCAN_CAP]):
        key = m.group(0)
        if key not in seen:
            seen.add(key)
            out.append(m)
    return out


def result_text(event: dict) -> str:
    """What the command printed, from a tool result that is text, a mapping or a list of text blocks."""
    r = event.get("tool_response", event.get("tool_result"))
    if isinstance(r, str):
        return r
    if isinstance(r, dict):
        return "\n".join(str(r[k]) for k in ("stdout", "stderr", "output", "text") if isinstance(r.get(k), str))
    if isinstance(r, list):
        return "\n".join(str(b.get("text", "")) for b in r if isinstance(b, dict))
    return ""


def limit() -> int:
    try:
        return max(1, int(os.environ.get("CLAUDE_OPS_ZULU_MAX", DEFAULT_MAX)))
    except ValueError:
        return DEFAULT_MAX


def check(event: dict) -> dict | None:
    if event.get("tool_name") != "Bash":
        return None
    found = times_in(result_text(event))
    if not found:
        return None
    zone, label = local_zone(zone_name())
    lines = []
    for m in found:
        line = note(m.group(0), m.group("date"), m.group("time"), zone, label)
        if line:
            lines.append(line)
    if not lines:
        return None
    cap = limit()
    shown, left = lines[:cap], len(lines) - cap
    if left > 0:
        shown.append(f"{left} more time{'s' if left != 1 else ''} ending in Z not shown.")
    text = "Times ending in Z are UTC, not the local clock. " + " ".join(shown)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def main(argv: list[str] | None = None) -> int:
    try:
        out = check(json.load(sys.stdin))
        if out:
            print(json.dumps(out))
    except Exception:  # noqa: BLE001 - a hook must never break the chat
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
