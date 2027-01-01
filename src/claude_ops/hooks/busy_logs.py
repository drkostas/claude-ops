"""Stop the second look within ten minutes at the log of a running `claude-ops detach` job (a tool hook). Only a call
that does nothing but read such logs is judged. `--wake-check CMD` gets the log path as its last argument and the
session's id as CLAUDE_OPS_SESSION_ID, with no shell. It should exit 0 only for a wake that this session will receive
and that has not fired yet, and exit 0 within five seconds refuses the look. Else it passes with a note. The refusal
comes once per log and session in ten minutes, and the same call sent again passes, as does any read of that log in
the ten minutes after it. Each refusal and each call sent again after one is a line in busy-logs/count.jsonl (time,
kind, program name), and `--count [--since ISO]` prints the two numbers."""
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


def COUNT() -> str:  # noqa: N802 - a place, read when it is used so that a test can move the state folder
    return os.path.join(killguard.state_dir(), "busy-logs", "count.jsonl")


def _memory(session: str) -> str:
    return os.path.join(killguard.state_dir(), "busy-logs", re.sub(r"[^A-Za-z0-9_-]", "_", session)[:100] + ".json")


def _recall(path: str) -> dict:
    """{"start|log": [last read, job pid, refused at or 0, sent again counted]}. A file that cannot be read counts as empty."""
    try:
        with open(path) as f:
            kept = json.load(f)
        return {k: v for k, v in kept.items()
                if isinstance(v, list) and len(v) in (2, 3, 4) and isinstance(v[0], (int, float))}
    except (OSError, ValueError, AttributeError):
        return {}


def _remember(path: str, memory: dict, now: float) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    for entry in os.scandir(folder):
        if entry.name.endswith((".json", ".tmp")) and entry.path != path and now - entry.stat().st_mtime > KEEP_S:
            os.unlink(entry.path)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:     # the user's alone, as jobs' files
        json.dump(memory, f)
    os.replace(tmp, path)


def _counted(kind: str, name: str, now: float) -> None:
    """One line of the count: the time, the kind and the program's name, never the command or the path."""
    line = {"at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"), "kind": kind, "program": name}
    os.makedirs(os.path.dirname(COUNT()), mode=0o700, exist_ok=True)
    with open(os.open(COUNT(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
        f.write(json.dumps(line) + "\n")


def count(since: str | None = None) -> dict[str, int]:
    """How many refusals and calls sent again the count holds, from `since` (an ISO time) on."""
    after, got = None, {"refused": 0, "sent again": 0}
    if since:
        after = datetime.fromisoformat(since.replace("Z", "+00:00"))
        after = after if after.tzinfo else after.astimezone()
    try:
        with open(COUNT()) as f:
            for line in f:
                row = json.loads(line)
                if row.get("kind") in got and (after is None or datetime.fromisoformat(row["at"]) >= after):
                    got[row["kind"]] += 1
    except FileNotFoundError:
        pass
    return got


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


def _wakes(command: str | None, log: str, session: str) -> bool:
    try:
        argv = [os.path.expanduser(a) for a in shlex.split(command or "")]
        return bool(argv) and subprocess.run([*argv, log], capture_output=True, timeout=WAKE_S, check=False,
                                             stdin=subprocess.DEVNULL,
                                             env={**os.environ, "CLAUDE_OPS_SESSION_ID": session}).returncode == 0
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
    refused = {k: memory[k][2] if again and len(memory[k]) > 2 else 0 for k in keys.values()}
    excused = again and all(now - r < AGAIN_S for r in refused.values())
    name = ", ".join(program(rows[p].get("argv") or []) for p in paths)
    said = "; ".join(_fact(rows[p], memory, p, now) for p in paths) if again and not excused else ""
    if said and all(_wakes(wake_check, p, session) for p in paths):
        memory.update({k: [memory[k][0], memory[k][1], now] for k in keys.values()})
        _remember(path, memory, now)
        _counted("refused", name, now)
        return 2, (f"Blocked: {said}. A wake waits for it, and a read is free again {_span(AGAIN_S)} after the last "
                   "one. The same call may be sent again when you need it now.")
    counted = excused and all(len(memory[k]) > 3 and memory[k][3] for k in keys.values())
    memory.update({keys[p]: [now, rows[p].get("pid"), refused[keys[p]], 1 if excused else 0] for p in paths})
    _remember(path, memory, now)
    if excused and not counted:         # the call sent again once, never every read in the free minutes after it
        _counted("sent again", name, now)
    if not said:
        return 0, ""
    ask = ("No wake waits for it, and you can ask to be told when the job ends." if wake_check is not None else
           "No wake was found for it, so set one up and give this hook --wake-check to ask for it.")
    return 0, f"This is a second read within {_span(AGAIN_S)}: {said}. {ask}"


@ending.ends(by_hand=("--count",))
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--wake-check", nargs="?")
    parser.add_argument("--count", action="store_true")
    parser.add_argument("--since")
    given = parser.parse_known_args(sys.argv[1:] if argv is None else argv)[0]
    if given.count:
        got = count(given.since)
        print(f"refused {got['refused']}\nsent again {got['sent again']}")
        return 0
    wake = given.wake_check
    code, words = check(payload := json.load(sys.stdin), wake)
    if code:
        print(words, file=sys.stderr)
    elif words:
        event = payload.get("hook_event_name") or "PreToolUse"
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": words}}))
    return code


if __name__ == "__main__":
    sys.exit(main())
