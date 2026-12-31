"""Stop the second look within ten minutes at the log of a running `claude-ops detach` job (a tool hook). Only a call
that does nothing but read such logs is judged. `--wake-check CMD` gets the log path as its last argument, with no
shell, and exit 0 within five seconds means that a wake waits, so that look is refused. Else it passes with a note."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime

from .. import jobs, killguard
from . import commandline, ending

AGAIN_S, WAKE_S, KEEP_S, TAIL = 600.0, 5.0, 86400.0, 1024 * 1024       # TAIL: how much of a log is searched
# READERS: each program this hook reads, with its short options that take a value. VALUED: the same for a wrapper
READERS = {"tail": "ncbs", "cat": "", "head": "nc", "grep": "efmABCdD", "wc": "", "sed": "ef", "ls": "", "stat": "fct"}
UNREAD = re.compile(r"[$*?\[{`]")
SHELLS = re.compile(r"^(?:env|bash|sh|python[0-9.]*)$")
PLAIN_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._+-]{0,40}$")
VALUED = {"env": ("-u", "-C"), "bash": ("-o", "-eo", "-euo"), "sh": ("-o", "-eo", "-euo")}
END = re.compile(rb"^detach end: .* at (\S+) \(pid (\d+)\)\s*$", re.M)


def _operands(words: list[str]) -> list[str] | None:
    """The files a reader's words name, or None when they cannot be told."""
    prog = os.path.basename(words[0])
    patterned = prog in ("grep", "sed")
    files, scripted, rest = [], False, iter(words[1:])
    for w in rest:
        if w == "--":
            files += rest
        elif w.startswith("--"):
            if patterned and w.split("=")[0] in ("--regexp", "--file", "--expression"):
                return None
        elif w.startswith("-") and len(w) > 1:
            at = next((i for i in range(1, len(w)) if w[i] in READERS[prog]), None)
            if at:
                value = w[at + 1:] or next(rest, "")
                scripted = scripted or patterned and w[at] in "ef"
                files += [value] if patterned and w[at] == "f" else []
        else:
            files.append(w)
    return files[1:] if patterned and not scripted else files


def only_read(payload: dict) -> list[str]:
    """The files the call reads, absolute, when reading is all it does. Else []."""
    given, tool = payload.get("tool_input") or {}, payload.get("tool_name")
    cwd = str(payload.get("cwd") or "/")
    names = _bash_files(str(given.get("command") or ""), cwd) if tool == "Bash" else [
        str(given["file_path"])] if tool == "Read" and given.get("file_path") else []
    return list(dict.fromkeys(os.path.normpath(os.path.join(cwd, os.path.expanduser(n))) for n in names))


#: an error-output redirection into a file, which the write checks above do not see (`2>/dev/null` and `2>&1` write none)
ERR_FILE = re.compile(r"(?<![\w&])\d*&?>>?(?!\s*(?:/dev/null\b|&\d))")


def _bash_files(command: str, cwd: str) -> list[str]:
    if "$(" in command or "<(" in command or UNREAD.search(commandline.without_quoted(command)):
        return []
    found = []
    for cmd in commandline.parse(command):
        words = commandline.unwrap(cmd["words"])
        prog = os.path.basename(words[0]) if words else ""
        quiet = prog != "sed" or any(re.match(r"-[a-zE]*n|--quiet|--silent", w) for w in words)
        reads = prog in READERS and cmd["heredoc"] is None and quiet and commandline._only_reads(words)
        files = _operands(words) if reads else None
        if files is None or not (files or cmd["reads"] or cmd["piped"]):     # else it reads a folder, or something else
            return []
        found += files + cmd["reads"]
    wrote = commandline.writes(command, cwd) or commandline.written_paths(command, cwd) or ERR_FILE.search(command)
    return [] if wrote or any(map(UNREAD.search, found)) else found


def running(paths: list[str]) -> dict[str, dict]:
    """For each of these paths that is the log of a running job, the row of the newest such job."""
    wanted = {os.path.realpath(p): p for p in paths}
    rows = [r for r in jobs.kept() if os.path.realpath(str(r.get("log") or "")) in wanted]      # oldest first
    return {wanted[os.path.realpath(r["log"])]: r for r in rows if not jobs.is_lost(r)}


def program(argv: list) -> str:
    """The name of the program of a job, and never any other word of its command."""
    words = [str(w) for w in argv] or [""]
    while SHELLS.match(os.path.basename(words[0])):
        wrapper, rest = os.path.basename(words[0]), words[1:]
        valued = VALUED.get(wrapper, ("-W", "-X"))
        while rest and (rest[0].startswith("-") or wrapper == "env" and "=" in rest[0]):
            option = rest.pop(0)
            if option == "-m" and wrapper.startswith("python"):
                break
            if option.startswith("-S") or wrapper != "env" and not option.startswith("--") and "c" in option:
                rest = []                         # what follows is a text to run, so it has no script
            elif option in valued:
                rest = rest[1:]
        words = rest or words
        if not rest:
            break
    name = os.path.basename(words[0])
    return name if PLAIN_NAME.match(name) else "a program"


def _memory(session: str) -> str:
    return os.path.join(killguard.state_dir(), "busy-logs", re.sub(r"[^A-Za-z0-9_-]", "_", session)[:100] + ".json")


def _recall(path: str) -> dict:
    """{"start|log": [time of the last read, pid of the job]}. A file that cannot be read counts as empty."""
    try:
        with open(path) as f:
            kept = json.load(f)
        return {k: v for k, v in kept.items() if isinstance(v, list) and len(v) == 2 and isinstance(v[0], (int, float))}
    except (OSError, ValueError, AttributeError):
        return {}


def _remember(path: str, memory: dict, now: float) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    for entry in os.scandir(folder):
        if entry.path != path and now - entry.stat().st_mtime > KEEP_S:
            os.unlink(entry.path)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:     # the user's alone, as jobs' files
        json.dump(memory, f)
    os.replace(tmp, path)


def earlier_length(memory: dict, log: str, started: float) -> float | None:
    """How long the run before this one took, when its start was remembered and the log holds its end line."""
    before = [(float(k.split("|", 1)[0]), v[1]) for k, v in memory.items() if k.split("|", 1)[1:] == [log]]
    start, pid = max((b for b in before if b[0] < started), key=lambda b: b[0], default=(None, None))
    try:
        with open(log, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL))
            found = [when for when, of in END.findall(f.read()) if int(of) == pid]
        length = datetime.strptime(found[-1].decode(), "%Y-%m-%dT%H:%M:%S%z").timestamp() - start
    except (OSError, ValueError, IndexError, TypeError):
        return None
    return length if 0 <= length <= started + 1 - start else None


def _span(seconds: float) -> str:
    return f"{round(seconds)} seconds" if seconds < 90 else f"{round(seconds / 60)} minutes"


def _fact(row: dict, memory: dict, log: str, now: float) -> str:
    since, today = time.localtime(row["started"]), time.localtime(now)[:3]
    at = time.strftime("%H:%M" if since[:3] == today else "%Y-%m-%d %H:%M", since)
    fact = f"{program(row.get('argv') or [])} has run since {at} and writes this log"
    length = earlier_length(memory, os.path.realpath(log), row["started"])
    return fact if length is None else f"{fact}, its last earlier run here took {_span(length)}"


def _wakes(command: str | None, log: str) -> bool:
    try:
        argv = [os.path.expanduser(a) for a in shlex.split(command or "")]
        return bool(argv) and subprocess.run([*argv, log], capture_output=True, timeout=WAKE_S, check=False,
                                             stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def check(payload: dict, wake_check: str | None = None, now: float | None = None) -> tuple[int, str]:
    """(exit code, words): 2 and the refusal, or 0 and what to add to the session's context, often ""."""
    paths, session = only_read(payload), str(payload.get("session_id") or "")
    rows = running(paths) if paths and session else {}
    if not rows or len(rows) != len(paths):
        return 0, ""
    now, path = time.time() if now is None else now, _memory(session)
    memory = _recall(path)
    keys = {p: f"{rows[p]['started']}|{os.path.realpath(p)}" for p in paths}
    again = all(k in memory and now - memory[k][0] < AGAIN_S for k in keys.values())
    said = "; ".join(_fact(rows[p], memory, p, now) for p in paths) if again else ""
    if again and all(_wakes(wake_check, p) for p in paths):
        return 2, f"Blocked: {said}. A wake waits for it, and a read is free again {_span(AGAIN_S)} after the last one."
    memory.update({keys[p]: [now, rows[p].get("pid")] for p in paths})
    _remember(path, memory, now)
    return 0, "" if not again else (f"This is a second read within {_span(AGAIN_S)}: {said}. No wake was found for it, "
                                    "so set one up and give this hook --wake-check to ask for it.")


@ending.ends
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--wake-check", nargs="?")
    wake = parser.parse_known_args(sys.argv[1:] if argv is None else argv)[0].wake_check
    code, words = check(payload := json.load(sys.stdin), wake)
    if code:
        print(words, file=sys.stderr)
    elif words:
        event = payload.get("hook_event_name") or "PreToolUse"
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": words}}))
    return code


if __name__ == "__main__":
    sys.exit(main())
