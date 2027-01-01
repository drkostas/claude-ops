"""Refuse a command that takes over a device a person is holding (a PreToolUse hook, on Bash).

A phone on the network answers adb whoever holds it. A session that wants to look at an app opens a page,
taps a button or wakes the screen, and the page changes in the hand of the person who is reading there. A
program that first waits until the phone lies still does no better, because a phone that lies still may be
one somebody reads on. So a device named in the settings is not driven by a session at all, except while
the person has allowed it.

What is refused, for a named device only:

- `adb ... shell` with `input`, `monkey`, `am start` and the other verbs that open, close, press, wake or
  change something on the screen, and `adb install`, `uninstall` and `reboot`;
- `settings put` and `settings delete`, which change how the device behaves, and `rm` of the person's files on it (a
  folder, several files at once, or anything in its folders of pictures and documents). Turning auto-rotate off goes
  through, since that is how the change that `monkey` makes is taken back, and so does one file in `/data/local/tmp`;
- `claude-human android tap`, `launch`, `pinch` and `type`, and its `install` without `--only-when-free`;
- the same lines handed to `adb shell` on its standard input, by a here-document, a pipe or a file;
- a script or a program with those in it, when the command starts it and it names the device: a file given
  to a shell or to Python, one read with `source`, one started by its own path, code given inline, and all of
  them behind `bash -c`, `nohup` or `claude-ops detach`.

What goes through:

- **reading**: the version of an app, the log, the state of the screen, a screenshot, an app's texts;
- **another device**: an emulator, a television, a projector. Without `-s` a command reaches whatever is
  attached, so an act with no device named is refused with the request to name one, and a script that names
  the held device anywhere (to connect to it, say) is judged as acting on it;
- **a text**: a message, a commit or a file that only mentions such a command. What counts is the command
  that runs, so writing a script is allowed and starting it is judged;
- **a program that the current commit holds**, since it is expected to have been read and to ask the device
  itself (`claude-human android is-free`). A file that was only added with `git add` is judged like any other;
- **whatever the person allowed.** With `verify` in the settings, that command is asked, with the call's
  session, the device, the act and the apps it names as JSON on its standard input. It lets the call through by
  exit 0 with the word `allow` as its first line. Nothing else does, so an approval is never read from a file a
  session could write.

It judges what it can read. A program that puts its command together from parts while it runs is not seen,
which is why a tool that drives a device should ask it first as well.

    {"devices": [{"name": "the phone", "serials": ["192.0.2.10:5555"], "code": ["phone_link.SERIAL"]}],
     "verify": ["/path/to/did-they-allow-it"],
     "message": "Use the emulator."}

`serials` are what adb calls the device, and an address counts with any port. A tunnel on this machine
(`localhost:15555`) counts with its own port only. `code` names other ways a
program may name it. `message` ends the refusal, so say there what to do instead.

The file is `--config`, else `CLAUDE_OPS_HELD_DEVICES_CONFIG`, else `~/.config/claude-ops/held-devices.json`.
With no device in it nothing is refused.

    python3 -P -m claude_ops.hooks.held_devices [--config FILE]
"""
from __future__ import annotations

import ast
import itertools
import json
import os
import re
import shlex
import subprocess
import sys

from . import commandline, ending
from .permission_request import SAID_NO, verified

DEFAULT_CONFIG = "~/.config/claude-ops/held-devices.json"
CONFIG_ENV = "CLAUDE_OPS_HELD_DEVICES_CONFIG"

#: verbs of the device's own shell that take it over, by program; None is every use of the program
INPUT = {"tap", "swipe", "text", "keyevent", "press", "roll", "draganddrop", "motionevent", "keycombination", "scroll"}
ON_DEVICE: dict[str, set[str] | None] = {
    "input": INPUT, "monkey": None, "reboot": None,
    "am": {"start", "start-activity", "force-stop", "kill", "kill-all", "instrument"},
    "pm": {"install", "uninstall", "clear", "disable", "disable-user", "suspend", "hide"},
    "svc": {"power"}, "wm": {"dismiss-keyguard", "size", "density"},
    "cmd": {"statusbar"}, "settings": {"put", "delete", "reset"},
}
#: the storage of the device where a person's files are, and its folders that hold nothing else
STORAGE = re.compile(r"^(?:/sdcard|/storage|/mnt/sdcard|/mnt/user|/data/media)(?:[/*?\[]|$)|^/\*?$")
PERSONAL = re.compile(r"/(?:DCIM|Pictures|Movies|Music|Documents|Download|Recordings|WhatsApp|Android/media)(?:/|$)", re.I)
#: what takes back the auto-rotate that `monkey` turned on
TAKEN_BACK = ["settings", "put", "system", "accelerometer_rotation", "0"]
#: what `cmd <service>` is the long way of saying (`cmd input tap 1 2` is `input tap 1 2`)
SERVICES = {"settings": "settings", "input": "input", "activity": "am", "package": "pm", "window": "wm"}
#: the words of `cmd power` that only read. Every other one changes how the device runs or whether it sleeps
POWER_READS = ("get-", "list-", "ambient-display-available", "help", "-h")
#: `cmd` and `wm` words that only read
READS = {("wm", "size"): 2, ("wm", "density"): 2}        # with no value behind them they print the value
#: adb's own verbs that take the device over
ADB_ACTS = {"install", "install-multiple", "install-multi-package", "uninstall", "reboot", "root", "sideload"}
#: adb's options in front of its verb, and how many values each takes
ADB_OPTIONS = {"-s": 1, "-t": 1, "-H": 1, "-P": 1, "-L": 1, "-d": 0, "-e": 0, "-a": 0}
#: `claude-human android` verbs that press or open something
HUMAN_ACTS = {"tap", "launch", "pinch", "type"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
#: the shell's words for running a file in the shell that is there
SOURCES = {"source", "."}
#: programs that hand their standard input on as it is
PASS_ON = {"cat", "tee"}
#: a word that must stand in a text before it is worth reading as a script
WORTH = re.compile(r"\b(?:rm|settings|input|monkey|am|pm|svc|wm|cmd|statusbar|install|uninstall|reboot|tap|launch|pinch|type)\b")
#: the app a command names: after `-p`, `-n`, `--package` or `force-stop`
APP = re.compile(r"(?:(?<=\s)-[pn]|--package|\bforce-stop)[=\s]+['\"]?([A-Za-z]\w*(?:\.\w+)+)")
#: this machine's own address, where a device behind a tunnel answers
LOOPBACK = re.compile(r"(?:localhost|127(?:\.\d+){3}|\[::1\]):\d+$")
#: the name adb gives a device it found over wireless debugging
WIRELESS = re.compile(r"adb-(.+)-\w+\._adb-tls-connect\._tcp\.?$")
MAX_DEPTH = 4
MAX_SCRIPT = 400_000


def settings(argv: list[str]) -> dict:
    """The settings, from `--config`, the environment or the default file; {} when none is readable."""
    path = argv[argv.index("--config") + 1] if "--config" in argv[:-1] else os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            got = ending.mapping(json.load(f))
    except (OSError, ValueError) as e:
        ending.unread(e, path, DEFAULT_CONFIG)
        return {}
    return got


def devices(cfg: dict) -> list[dict]:
    out = []
    for d in cfg.get("devices") or [] if isinstance(cfg.get("devices"), list) else []:
        if isinstance(d, dict) and isinstance(d.get("serials"), list) and d["serials"]:
            out.append({"name": str(d.get("name") or d["serials"][0]), "serials": [str(s) for s in d["serials"]],
                        "code": [str(c) for c in d.get("code") or []]})
    return out


def host(serial: str) -> str:
    """An address without its port, and any other serial as it is. On this machine's own address the port stays,
    since a tunnel's port is what tells one device from the next there. A device found over wireless debugging is
    called `adb-<serial>-<letters>._adb-tls-connect._tcp`, and that is the serial inside it."""
    said = serial.strip().strip("'\"")
    if LOOPBACK.match(said):
        return said
    wireless = WIRELESS.match(said)
    return wireless.group(1) if wireless else re.sub(r":\d+$", "", said)


def named(serial: str, held: list[dict]) -> dict | None:
    return next((d for d in held if host(serial) in {host(s) for s in d["serials"]}), None)


def mentioned(text: str, held: list[dict], code: bool = False) -> dict | None:
    """The device this text names: by a serial, or by one of its `code` names when the text is a program."""
    for d in held:
        words = [host(s) for s in d["serials"]] + (d["code"] if code else [])
        if any(re.search(rf"(?<![\w.]){re.escape(w)}(?![\w]|\.\d)", text) for w in words):
            return d
    return None


def deletes_files(words: list[str], here: str) -> bool:
    """Whether this `rm` or `find` takes a person's files: one of them in their folders, or a folder or a pattern in the
    storage. `here` is the folder that a `cd` in front changed to."""
    program, args = os.path.basename(words[0]), words[1:]
    options = [w for w in args if w.startswith("-")]
    if program == "find":
        many = "-delete" in args or any(a in ("-exec", "-execdir") and b == "rm" for a, b in zip(args, args[1:]))
        targets = list(itertools.takewhile(lambda a: not a.startswith("-"), args)) if many else []
    else:
        many = any(w == "--recursive" or re.match(r"-[A-Za-z]*[rR]", w) for w in options)
        targets = [a for a in args if a not in options]
    at = ["/" + os.path.normpath(os.path.join(here, t)).lstrip("/") for t in targets if here or t.startswith("/")]
    return any(STORAGE.match(p) and (many or re.search(r"[*?\[]", p) or PERSONAL.search(p)) for p in at)


def on_device(line: str, depth: int = 0, files: bool = False) -> str | None:
    """The first act in a line given to the device's own shell, as the words that name it, or None. With `files` the
    line is sure to run there, so that its `rm` and `settings` are acts as well: the same words in another program
    may be about this machine, or only a sentence."""
    here = ""
    for cmd in commandline.parse(line):
        words = commandline.unwrap(cmd["words"])
        if not words:
            continue
        if words[0] in ("toybox", "busybox"):
            words = words[1:] or words
        inner = commandline.shell_string(words) or next((b for a, b in zip(words, words[1:]) if words[0] == "su" and a == "-c"), None)
        if inner and depth < MAX_DEPTH:
            found = on_device(inner, depth + 1, files)
            if found:
                return found
        typed = ""
        if os.path.basename(words[0]) == "cmd":
            service = [words[0], *itertools.dropwhile(lambda w: w == "-w", words[1:])]
            if service[1:2] == ["power"] and len(service) > 2 and not service[2].startswith(POWER_READS):
                return f"cmd power {service[2]}"
            if service[1:] and service[1] in SERVICES:
                typed, words = f"cmd {service[1]}", [SERVICES[service[1]], *service[2:]]
        program, verb = os.path.basename(words[0]), words[1] if len(words) > 1 else ""
        if program == "cd":
            here = os.path.join(here, verb)
        if files and program in ("rm", "find") and deletes_files(words, here):
            return program
        if program == "settings":
            words = [w for i, w in enumerate(words) if w != "--user" and words[i - 1] != "--user"]
            verb = words[1] if len(words) > 1 else ""
            if not files or words == TAKEN_BACK:
                continue
        verbs = ON_DEVICE.get(program, set())
        if verbs is None:
            return typed or program
        if program == "input" and verb in ("touchscreen", "keyboard", "mouse", "trackball", "dpad", "stylus") and len(words) > 2:
            verb = words[2]
        if not verbs or not (verb in verbs or (program == "input" and verb.startswith("$"))):
            continue
        if len(words) <= READS.get((program, verb), 0):
            continue
        return f"{typed or program} {verb}"
    return None


def adb_call(words: list[str]) -> tuple[str | None, bool, list[str]]:
    """(the serial named with -s or None, whether another kind of device was chosen, the verb and what follows it)."""
    serial, other, i = None, False, 1
    while i < len(words) and words[i].startswith("-"):
        takes = ADB_OPTIONS.get(words[i][:2], 0)
        if words[i][:2] == "-s":
            serial = words[i][2:] or (words[i + 1] if i + 1 < len(words) else "")
        other = other or words[i] == "-e"
        i += 1 + (takes if len(words[i]) == 2 else 0)
    return serial, other, words[i:]


def human_call(words: list[str]) -> list[str] | None:
    """The words after `claude-human android`, or None when this is another command."""
    if os.path.basename(words[0]) == "claude-human":
        rest = words[1:]
    else:
        run = commandline.module_run(words)
        if not run or run[0] not in ("claude_human", "claude_human.cli"):
            return None
        rest = run[1]
    return rest[1:] if rest[:1] == ["android"] else None


def option(words: list[str], *names: str) -> str | None:
    for i, w in enumerate(words):
        for n in names:
            if w == n and i + 1 < len(words):
                return words[i + 1]
            if w.startswith(n + "="):
                return w[len(n) + 1:]
    return None


def act_of(words: list[str], given: str = "") -> tuple[str, str | None, bool] | None:
    """(the act, the serial it names, whether it goes to another kind of device) when these words take a device over.
    `given` is the text on their standard input, which `adb shell` runs line by line when it is told no command."""
    if not words:
        return None
    if os.path.basename(words[0]) == "adb":
        serial, other, rest = adb_call(words)
        if not rest:
            return None
        if rest[0] in ADB_ACTS:
            return f"adb {rest[0]}", serial, other
        if rest[0] in ("shell", "exec-out"):
            line = " ".join(w for w in rest[1:] if w not in ("-n", "-t", "-tt", "-T", "-x"))
            found = on_device(given if line.strip() in ("", "sh", "sh -", "su") else line, files=True)
            return (found, serial, other) if found else None
        return None
    rest = human_call(words)
    if rest and not {"-h", "--help"} & set(rest):
        serial = option(rest, "--serial")
        if rest[0] in HUMAN_ACTS or (rest[0] == "install" and "--only-when-free" not in rest):
            return f"claude-human android {rest[0]}", serial, False
    return None


def in_program(code: str, held: list[dict]) -> str | None:
    """The first act in a program that is no shell script, from the texts it holds, or None. A text that stands by
    itself (a docstring) runs nothing. The values inside an f-string are read as one unknown word each, and a list
    or a call whose items are texts is read as one command. An act whose serial stands beside it and is another
    device's is none."""
    def text(node) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(str(v.value) if isinstance(v, ast.Constant) else "X" for v in node.values)
        return None

    def judge(line: str) -> str | None:
        try:
            words = shlex.split(line)
        except ValueError:
            words = line.split()
        found = act_of(words)
        if found and (found[2] or (found[1] and not re.search(r"X|\$", found[1]) and not named(found[1], held))):
            return None
        return found[0] if found else on_device(line)

    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return next((f for f in map(judge, commandline.script_literals(code)) if f), None)
    alone = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    for node in sorted((n for n in ast.walk(tree) if hasattr(n, "lineno")), key=lambda n: (n.lineno, n.col_offset)):
        if id(node) in alone and text(node) is not None:
            continue
        line = text(node)
        if line is None and isinstance(node, (ast.List, ast.Tuple, ast.Call)):
            items = node.args if isinstance(node, ast.Call) else node.elts
            said = [text(i) for i in items]
            while said and said[0] is None:
                said.pop(0)
            line = " ".join(shlex.quote(s) if s is not None else "X" for s in said) if len(said) > 1 else None
            if line and said[0] == "shell":
                line = "adb " + line
        found = judge(line) if line and WORTH.search(line) else None
        if found:
            return found
    return None


def committed(path: str) -> bool:
    """The commit that is checked out holds this file. `git add` alone does not do it, since nobody has read it then."""
    try:
        done = subprocess.run(["git", "-C", os.path.dirname(path) or ".", "cat-file", "-e",
                               f"HEAD:./{os.path.basename(path)}"], capture_output=True, timeout=10, check=False)
    except subprocess.TimeoutExpired:
        ending.fault("git did not answer in time")
        return False
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def script_of(words: list[str], here: str, names: dict) -> str | None:
    """The file these words run as a program (`python3 x.py`, `bash x.sh`, `. x.sh`, `./x`), as a full path, or None."""
    program = os.path.basename(words[0])
    if program in SHELLS or commandline.SCRIPT_PROGRAM.match(program):
        i = 1
        while i < len(words) and words[i].startswith("-"):
            if words[i] in ("-c", "-m", "-e", "-"):
                return None
            i += 2 if words[i] in ("-W", "-X", "-o", "-O") and program not in ("node", "ruby", "perl") else 1
        name = words[i] if i < len(words) else None
    elif program in SOURCES:
        name = words[1] if len(words) > 1 else None
    else:
        name = words[0] if "/" in words[0] else None
    if not name:
        return None
    path = os.path.join(here, commandline.expand(name, names))
    return path if os.path.isfile(path) else None


def read_script(path: str) -> str:
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_SCRIPT)
    except OSError:
        return ""
    return "" if b"\0" in raw[:4096] else raw.decode("utf-8", "replace")


def is_shell(path: str, text: str, program: str) -> bool:
    first = text.split("\n", 1)[0]
    if program in SHELLS | SOURCES or path.endswith((".sh", ".bash", ".zsh")):
        return True
    return first.startswith("#!") and any(re.search(rf"\b{s}\b", first) for s in SHELLS)


def in_script(text: str, shell: bool, held: list[dict], cwd: str, given: str, depth: int) -> tuple[dict, str] | None:
    """(the device, the act) of a script or program this call starts, or None. It must name the device itself or be
    given it (`given`, the words behind it), so a program for an emulator is left alone."""
    device = mentioned(text, held, code=not shell) or mentioned(given, held)
    if device is None or not WORTH.search(text):
        return None
    if shell:
        return first_act(text, held, cwd, depth + 1, whole=f"{text}\n{given}", script=True)
    found = in_program(text, held)
    return (device, found) if found else None


def first_act(command: str, held: list[dict], cwd: str, depth: int = 0, whole: str | None = None,
              script: bool = False) -> tuple[dict, str] | None:
    """(the device, the act) of the first step of this command line that takes a held device over, or None."""
    if depth > MAX_DEPTH:
        return None
    whole = whole or command
    said_before = ""                                  # what the step in front of a pipe prints, when the line holds it
    for cmd, here in commandline.steps(command, cwd):
        names, said = cmd.get("names") or {}, cmd["words"]
        if "{" in said[1:3]:                          # `name() { first command` comes as one step, its name in front
            said = commandline.unwrap(said[said.index("{") + 1:])
        words = [commandline.expand(w, names) if "$" in w or w.startswith("~") else w for w in said]
        if not words:
            continue
        given = cmd.get("heredoc") or (said_before if cmd.get("piped") else "") or "\n".join(map(read_script, cmd.get("stdin") or []))
        passes = os.path.basename(words[0]) in PASS_ON and cmd.get("piped") and len(words) - 1 <= words.count("-") + (
            os.path.basename(words[0]) == "tee") * len(words)
        said_before = commandline.unescape(cmd["said"]) if cmd.get("said") else given if passes else ""
        found = act_of(words, given)
        if found:
            act, serial, other = found
            if serial is None and not other:
                serial = (cmd.get("env") or {}).get("ANDROID_SERIAL") or names.get("ANDROID_SERIAL") or os.environ.get("ANDROID_SERIAL")
            if serial and "$" in serial:              # a value nothing here can read: judged by what the text names
                device = mentioned(whole, held)
            elif serial:
                device = named(serial, held)
            else:
                device = None if other else mentioned(whole, held) if script else {"name": "", "serials": []}
            if device is not None:
                return device, act
        inner = commandline.inner_line(cmd)
        if not inner and given and os.path.basename(words[0]) in SHELLS and all(w.startswith("-") for w in words[1:]):
            inner = given                             # `echo '<line>' | bash` and `bash < x.sh`
        if inner:
            got = first_act(inner, held, here, depth + 1, whole, script)
            if got:
                return got
        if os.path.basename(words[0]) == "claude-ops" and words[1:2] == ["detach"] and "--" in words:
            got = first_act(shlex.join(words[words.index("--") + 1:]), held, here, depth + 1, whole, script)
            if got:
                return got
        program, rest = os.path.basename(words[0]), " ".join(words[1:])
        if commandline.SCRIPT_PROGRAM.match(program):
            codes = [cmd["heredoc"]] if cmd.get("heredoc") else []
            codes += [words[i + 1] for i, w in enumerate(words[:-1]) if w in commandline.SCRIPT_FLAGS]
            for code in codes:
                got = in_script(code, False, held, here, rest if code not in rest else "", depth)
                if got:
                    return got
        path = script_of(words, here, names)
        if path:
            text = read_script(path)
            got = in_script(text, is_shell(path, text, program), held, here, rest, depth) if text else None
            if got and not committed(path):
                return got[0], f"{got[1]} (in {os.path.basename(path)})"
    return None


def check(payload: dict, cfg: dict) -> str | None:
    """Why this tool call is refused, or None."""
    held = devices(cfg)
    if payload.get("tool_name") != "Bash" or not held:
        return None
    command = str((payload.get("tool_input") or {}).get("command", ""))
    cwd = str(payload.get("cwd") or os.getcwd())
    got = first_act(command, held, cwd) if command else None
    if got is None:
        return None
    device, act = got
    if not device["name"]:
        return (f"`{act}` names no device, so it reaches whichever one is attached, and that may be "
                f"{held[0]['name']}. Name the device with `-s`.")
    more = str(cfg.get("message") or "")
    why = (f"`{act}` takes over {device['name']}, and somebody may be holding it. Reading it is fine, opening, "
           "pressing or waking something there is not")
    if "verify" in cfg:
        ok, said = verified(cfg, {"session_id": str(payload.get("session_id") or ""), "cwd": cwd, "device": device["name"],
                                  "act": act, "apps": sorted(set(APP.findall(command)))})
        if ok:
            return None
        # a question that got no answer is said as such, or the session would believe that the person said no
        why += (f", and nothing allows it now ({said})" if said.startswith(SAID_NO) else
                f". Whether somebody allowed it could not be read, so it waits ({said}). Try again in a moment")
    return f"{why}. {more}".rstrip()


@ending.ends
def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    why = check(json.load(sys.stdin), settings(args))
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
