"""Flows that point a session to the right way (see `claude_ops.hooks.flows`). Each answers with a sentence.

- `parked_server`: a tool search names an MCP server that is set aside and not loaded. `settings.file` is a JSON file
  whose keys under `mcpServers` (or its own keys) are those servers, and `settings.how` says how to load one.
- `repeated`: after a call whose answer holds a count of earlier ones about the same thing. `settings.key` is the
  path to the number in the answer (`same_file.open`), and the words come from `settings.from` on (2 by default).
- `ask_first`: the first command that looks for a fault, while a tool that already knows faults was not asked.
  `settings.commands` is a pattern that a command of the line must begin with, `settings.tool` the tool's name.
- `known_faults`: after a command that looks for a fault, the faults already known about what it names. The names are
  the labels of a `launchctl` line, the ports of `lsof -i`, what `pgrep` searches for and what `grep` filters out of a
  `ps`, `launchctl` or `lsof` listing. `settings.ignore` lists words that name nothing here, such as the machine's own. `settings.list` is a
  program, with its arguments, that prints one open fault a line: its address (a path or a URI), a tab, and the words
  to show. A searched name counts only when the address ends in it. `settings.commands` is as above. It says nothing
  when no line holds one of the names. A look that finds nothing ends with an error code, so the flow wants both
  events, `["PostToolUse", "PostToolUseFailure"]`. `settings.wait` (0.4 seconds) needs the flow's `seconds` above it.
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
_NOT_NAMES = {"grep", "python", "python3", "node", "bash", "zsh", "true", "false", "error", "errors", "running", "state",
              "listen", "service", "port", "full", "disk", "file", "down", "warn", "warning", "fail", "failed", "name",
              "system", "user"}
#: options of a search whose next word is their value
_VALUED = {"-A", "-B", "-C", "-m", "-f", "-g", "-t", "-T", "-d", "-D", "-u", "-U", "-P", "-s", "-F"}


def _searched(words: list[str]) -> list[str]:
    """What a `grep`, `rg` or `pgrep` searches for, as plain words."""
    program, rest, patterns = os.path.basename(words[0]), iter(words[1:]), []
    # these letters take a value for one program and none for another
    valued = _VALUED - ({"-F", "-P", "-s", "-u", "-U"} if program != "pgrep" else {"-f"})
    for word in rest:
        if word in ("-e", "--regexp"):
            patterns.append(next(rest, ""))
        elif word in valued:
            next(rest, "")
        elif not word.startswith("-"):
            patterns = patterns or [word]
            break
    parts = [part for pattern in patterns for part in re.split(r"\\?\|", pattern)]
    return [name for part in parts if (name := _plain(part))]


def _plain(part: str) -> str:
    """One searched part as a plain name, or "" when it stays a pattern that nobody knows the meaning of. Of a path only
    the last part counts."""
    part = re.sub(r"\[(\w)\]", r"\1", part).strip("^$()")
    part = re.sub(r"\\(\W)", "\\1", part)  # a backslash before a sign only says "this sign itself"
    if re.search(r"[\\*+?\[\](){}|^$]", part):
        return ""
    return part.rstrip("/").rsplit("/", 1)[-1].removesuffix(".plist")


def _ports(words: list[str]) -> set[str]:
    """The ports of `lsof -i`, in each way to write them."""
    found, after = set(), False
    for word in words[1:]:
        flag = re.match(r"-[a-zA-Z]*?i(.*)$", word)
        spec = flag.group(1) if flag else word if after else ""
        after = bool(flag) and not flag.group(1)
        listed = re.search(r":(\d{1,5}(?:,\d{1,5})*)$", spec)
        found |= set(listed.group(1).split(",")) if listed else set()
    return found


def _named(call: Call) -> set[str]:
    """What the looks of a line are about: launchd labels, ports and searched words."""
    names, ports, source = set(), set(), ""
    for cmd, _ in call.steps():
        words = cmd["words"]
        if not words:
            continue
        program = os.path.basename(words[0])
        if not cmd["piped"]:
            source = program  # whose output the rest of this pipeline filters
        if program == "launchctl":
            rest = [w for w in words[2:] if not w.startswith("-")]
            names |= {w.rstrip("/").rsplit("/", 1)[-1].removesuffix(".plist") for w in rest}
        elif program == "lsof":
            ports |= _ports(words)
        elif program == "pgrep" or program in ("grep", "egrep", "rg") and source in ("launchctl", "ps", "lsof"):
            names |= set(_searched(words))
    skip = _NOT_NAMES | {str(w).lower() for w in call.settings.get("ignore", [])}
    return {n for n in names if len(n) >= 4 and n.lower() not in skip} | ports


def _is_about(name: str, address: str, line: str) -> bool:
    """A port stands anywhere in the line, though not in a percentage or a version. Every other name has to end the
    address of the fault: its last part, or a dotted label from one of its dots on."""
    if name.isdigit():
        return re.search(rf"(?<![\w.-]){name}(?![\w%-]|\.\w)", line) is not None
    last, name = address.strip().rstrip("/").rsplit("/", 1)[-1].lower(), name.strip("/").lower()
    return bool(name) and (last == name or last.endswith("." + name))


def known_faults(call: Call):
    pattern, program = call.settings.get("commands"), call.settings.get("list")
    if not call.command or not pattern or not program:
        return None
    if not any(re.match(pattern, " ".join(cmd["words"])) for cmd, _ in call.steps()):
        return None
    names = _named(call)
    if not names:
        return None
    got = ended([os.path.expanduser(str(w)) for w in program], text=True, timeout=float(call.settings.get("wait", 0.4)))
    if got.returncode:
        raise OSError("the list of open faults was not given")  # no answer is not "no fault"
    found = [words.strip()[:200] for line in got.stdout.splitlines() if line.strip()
             for address, words in [line.split("\t", 1) if "\t" in line else (line, line)]
             if any(_is_about(n, address, line) for n in names)]
    if not found:
        return Pass()
    more = f" ({len(found) - 3} more)" if len(found) > 3 else ""
    return Hold(f"Already known about what you look at{more}: " + " / ".join(found[:3]))
