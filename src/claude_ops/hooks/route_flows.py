"""Flows that point a session to the right way (see `claude_ops.hooks.flows`). Each answers with a sentence.

- `parked_server`: a tool search names an MCP server that is set aside and not loaded. `settings.file` is a JSON file
  whose keys under `mcpServers` (or its own keys) are those servers, and `settings.how` says how to load one.
- `repeated`: after a call whose answer holds a count of earlier ones about the same thing. `settings.key` is the
  path to the number in the answer (`same_file.open`), and the words come from `settings.from` on (2 by default).
- `ask_first`: the first command that looks for a fault, while a tool that already knows faults was not asked.
  `settings.commands` is a pattern that a command of the line must begin with, `settings.tool` the tool's name.
- `known_faults`: after a command that looks for a fault, the faults already known about what it names. The names are
  the labels of a `launchctl` line, the ports of `lsof -i` and what `grep` or `pgrep` search for. `settings.list` is a
  program, with its arguments, that prints one open fault a line. `settings.commands` is as above. It says nothing
  when no line holds one of the names.
"""
from __future__ import annotations

import json
import os
import re

from claude_ops.hooks.flows import Call, Hold, Pass, ended


def parked_server(call: Call):
    query = call.input.get("query")
    if not isinstance(query, str) or "mcp__" not in query:
        return None
    asked = set(re.findall(r"mcp__([A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*?)__", query))
    if not asked:
        return None
    with open(os.path.expanduser(call.settings["file"]), encoding="utf-8") as f:
        parked = json.load(f)
    parked = parked.get("mcpServers", parked)
    missing = sorted(asked & set(parked))
    if not missing:
        return Pass()
    how = str(call.settings.get("how") or "Load it first.")
    return Hold(f"The server {', '.join(missing)} is set aside and may not be loaded in this session. {how}")


def _answer(value):
    """A tool's answer as data: the value itself, or the JSON that its text holds."""
    if isinstance(value, list):
        value = "".join(x.get("text", "") for x in value if isinstance(x, dict))
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict) and "content" in value:
        return _answer(value["content"])
    return value


#: words that say nothing about what a subject is about
_COMMON = {"this", "that", "with", "from", "when", "then", "than", "into", "after", "before", "does", "says", "have", "been",
           "what", "which", "while", "still", "again", "only", "also"}


def _alike(one: str, other: str) -> bool:
    """Whether two subjects are about one thing: they share two words of four letters or more, and half of the first's."""
    one, other = " ".join(one.lower().split()), " ".join(other.lower().split())
    first, second = ({w for w in re.findall(r"[^\W\d_]{4,}", t)} - _COMMON for t in (one, other))
    shared = len(first & second)
    return bool(one) and (other == one or other.endswith(" " + one)) or shared >= 2 and 2 * shared >= len(first)


def repeated(call: Call):
    found = _answer(call.payload.get("tool_response"))
    for part in str(call.settings.get("key", "")).split("."):
        found = found.get(part) if isinstance(found, dict) else None
    field = call.settings.get("alike")
    if field and isinstance(found, list):
        found = sum(_alike(str(call.input.get(field, "")), str(x)) for x in found)
    if not isinstance(found, int) or isinstance(found, bool):
        return None
    if found < int(call.settings.get("from", 2)):
        return Pass()
    say = str(call.settings.get("say") or "This was raised before. Propose what ends it, not another single repair.")
    return Hold(f"{found} earlier about the same thing. {say}")


def ask_first(call: Call):
    pattern, tool = call.settings.get("commands"), call.settings.get("tool")
    if not call.command or not pattern or not tool:
        return None
    # at the start of a command, so that a line which only names the look (`echo`, `man`, a search) is none
    if not any(re.match(pattern, " ".join(cmd["words"])) for cmd, _ in call.steps()):
        return None
    mark = f'"name":"{tool}"'.encode()
    # a conversation file that cannot be read makes the flow broken, which holds nothing
    with open(call.payload["transcript_path"], "rb") as f:
        rest = b""
        while chunk := f.read(1 << 20):
            if mark in rest + chunk:
                return Pass()
            rest = chunk[-len(mark):]
    return Hold(str(call.settings.get("say") or f"Ask {tool} first. It may already know what is wrong."))


#: searched words that name no thing of their own
_NOT_NAMES = {"grep", "python", "python3", "node", "bash", "zsh", "true", "false", "error", "running", "state", "listen"}


def _named(call: Call) -> set[str]:
    """What the looks of a line are about: launchd labels, ports and searched words."""
    names = set()
    for cmd, _ in call.steps():
        words = cmd["words"]
        if not words:
            continue
        program = os.path.basename(words[0])
        rest = [w for w in words[1:] if not w.startswith("-")]
        if program == "launchctl":
            names |= {w.rsplit("/", 1)[-1] for w in rest if "." in w}
        elif program == "lsof":
            names |= {port for w in words[1:] for port in re.findall(r"^(?:-[a-z]*i[A-Z46]*)?:(\d{2,5})$", w)}
        elif program in ("grep", "egrep", "pgrep", "rg") and rest:
            names.add(rest[0])
    return {n for n in names if (n.isdigit() or len(n) >= 4) and n.lower() not in _NOT_NAMES}


def known_faults(call: Call):
    pattern, program = call.settings.get("commands"), call.settings.get("list")
    if not call.command or not pattern or not program:
        return None
    if not any(re.match(pattern, " ".join(cmd["words"])) for cmd, _ in call.steps()):
        return None
    names = _named(call)
    if not names:
        return None
    got = ended([os.path.expanduser(str(w)) for w in program], text=True, timeout=float(call.settings.get("wait", 0.8)))
    if got.returncode:
        raise OSError("the list of open faults was not given")  # no answer is not "no fault"
    wanted = re.compile("|".join(rf"(?<![\w-]){re.escape(n)}(?![\w-])" for n in sorted(names)), re.I)
    found = [line.strip()[:200] for line in got.stdout.splitlines() if wanted.search(line)]
    if not found:
        return Pass()
    more = f" ({len(found) - 3} more)" if len(found) > 3 else ""
    return Hold(f"Already known about what you look at{more}: " + " / ".join(found[:3]))
