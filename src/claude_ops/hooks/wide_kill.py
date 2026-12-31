"""Refuse a command that signals many processes at once (a PreToolUse hook, on Bash).

One mistyped pattern or one stray `-1` can end every process a session is allowed to end, and that
includes the ones the machine's own remote access depends on (the network, the SSH daemon, the screen
sharing server). Nothing can be done from the outside once they are gone. This hook refuses the wide
shapes and has no approval path, because a person who is away cannot give one:

- `kill -1`, `kill 0`, `kill 1`, a negative pid (a process group) unless a process of that group
  descends from the Claude Code process running the hook (a background task the session started) or
  is one `claude-ops detach` recorded for this session while its leader is still the process it started,
  and a negative pid built from a variable (only `-$!` is let through; write the group's number);
- `killall`, `killall5`, `skill`, `pkill -u`/`-U` (a whole user) and `pkill -v` (everything else);
- a pattern kill (`pkill`, or `pgrep`, `ps` or `pidof` feeding `kill` through `$(...)`, backticks,
  `xargs` or a `read`, as in `pgrep x | while read p; do kill $p; done`, or through a file the line writes
  first, as in `pgrep x > f; kill $(cat f)`) whose pattern matches a protected process, or matches more than a few processes. The
  matching processes are read with `pgrep`, and a pattern that is read as a regular expression is also
  tried against the protected names, labels and paths, so a pattern that would reach one is refused
  even when it is not running. Every pattern of the line counts, since a process that matches one of them
  is signalled, and so do options written together (`-fv`, `-fu root`);
- any `kill` with more than a few targets.

It lets through what is narrow: `kill <pid>`, `kill -TERM $!`, a few literal pids, and
`lsof -ti:<port> | xargs kill`. The programs `bash -c`, `sh -c`, `zsh -c` and `eval` are read inside.
The refusal names the safe way. The pids themselves are checked by `claude_ops.killguard`, which a
tool can call before it signals anything.

The protected processes are configuration, in a JSON file (`--config`, else the environment variable
`CLAUDE_OPS_WIDE_KILL_CONFIG`, else `~/.config/claude-ops/wide-kill.json`):

    {
      "protected": {
        "names": ["sshd", "tailscaled"],
        "labels": ["com.example.tunnel"],
        "paths": ["/usr/sbin/sshd"]
      },
      "max_targets": 3,
      "message": "Anything else you want the refusal to say."
    }

Without a file the structural rules still apply and nothing is protected by name.

    python3 -P -m claude_ops.hooks.wide_kill [--config FILE]
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable

from . import ending
from .. import killguard
from . import commandline

DEFAULT_CONFIG = "~/.config/claude-ops/wide-kill.json"
SAFE_WAY = ("End one process you started by its pid (`kill <pid>`), or the server on a port with "
            "`lsof -ti:<port> | xargs kill`.")

#: programs that signal many processes by their nature
ALWAYS_WIDE = {"killall", "killall5", "skill", "slay"}
#: options of `xargs` that take a value
XARGS_VALUE = {"-n", "-L", "-l", "-I", "-i", "-P", "-s", "-d", "-E", "-e", "-a", "-J", "-R", "-S",
               "--max-args", "--max-procs", "--delimiter", "--max-lines", "--max-chars", "--arg-file"}
#: `pgrep`/`pkill` options that take a value, and the ones that select by user
PGREP_VALUE = {"-u", "-U", "-P", "-g", "-G", "-s", "-t", "-F", "-d", "--uid", "--euid", "--parent",
               "--pgroup", "--group", "--session", "--terminal", "--pidfile", "--ns", "--nslist", "--delimiter"}
PGREP_USER = {"-u", "-U", "--uid", "--euid"}
#: the letters of those options, which can also end a group (`-fu root`) or carry the value themselves (`-uroot`)
PGREP_VALUE_LETTERS = "uUPgGstFd"
#: a signal given to `pkill` (`-9`, `-TERM`, `-HUP`)
PKILL_SIGNAL = re.compile(r"-(?:\d+|[A-Z]{3,}\d*)")
MAX_DEPTH = 3
RESOLVE_TIMEOUT_S = 3


def load(path: str | None) -> dict:
    path = path or os.environ.get("CLAUDE_OPS_WIDE_KILL_CONFIG") or DEFAULT_CONFIG
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            cfg = ending.mapping(json.load(fh))
    except (OSError, ValueError) as e:
        ending.unread(e, path, DEFAULT_CONFIG)
        return {}
    return cfg if isinstance(cfg, dict) else {}


def protected(cfg: dict) -> dict[str, list[str]]:
    p = cfg.get("protected") if isinstance(cfg.get("protected"), dict) else {}
    return {k: [str(x) for x in (p.get(k) or []) if str(x)] for k in ("names", "labels", "paths")}


def max_targets(cfg: dict) -> int:
    try:
        return max(1, int(cfg.get("max_targets", killguard.MAX_TARGETS)))
    except (TypeError, ValueError):
        return killguard.MAX_TARGETS


def read_processes(args: list[str]) -> tuple[list[str] | None, str]:
    """The processes `pgrep args` lists (a line each, after the pid), and an empty reason. When the
    table cannot be read the lines are None and the reason says which way it failed: pgrep ran past
    RESOLVE_TIMEOUT_S, could not be started, or exited with an error of its own. These three need
    different fixes, so a caller or a test that only saw None could not tell them apart.
    Only this hook's own process and its parent are left out (`pgrep` never lists itself)."""
    flag = "-l" if sys.platform == "darwin" else "-a"
    try:
        out = subprocess.run(["pgrep", flag, *args], capture_output=True, text=True,
                             timeout=RESOLVE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        ending.fault("the list of processes did not come in time")
        return None, f"pgrep ran past its {RESOLVE_TIMEOUT_S} s limit"
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"pgrep could not be started ({type(e).__name__}: {e})"
    if out.returncode not in (0, 1):
        said = " ".join(out.stderr.split())[:200] or "nothing on stderr"
        return None, f"pgrep exited {out.returncode} ({said})"
    mine = {str(os.getpid()), str(os.getppid())}
    lines = []
    for line in out.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        if pid in mine:
            continue
        lines.append(rest)
    return lines, ""


def processes(args: list[str]) -> list[str] | None:
    """The processes `pgrep args` lists, or None when they cannot be read (read_processes says why)."""
    return read_processes(args)[0]


Resolver = Callable[[list[str]], "list[str] | None"]


def names_a_protected(text: str, prot: dict[str, list[str]]) -> str | None:
    """The protected entry a process line (a name, or a whole command line) names, or None."""
    for path in prot["paths"]:
        if path in text:
            return path
    for label in prot["labels"]:
        if label in text:
            return label
    for name in prot["names"]:
        if re.search(r"(?:^|/)" + re.escape(name) + r"(?:\s|$)", text):
            return name
    return None


def pattern_reaches(pattern: str, full: bool, exact: bool, fold: bool, prot: dict[str, list[str]]) -> str | None:
    """The protected entry a `pgrep`/`pkill` pattern would match, tried as a regular expression
    against the names (and, with -f, the labels and paths too), or None."""
    flags = re.IGNORECASE if fold else 0
    try:
        rx = re.compile(f"^(?:{pattern})$" if exact else pattern, flags)
    except re.error:
        return None
    for name in prot["names"]:
        if rx.search(name):
            return name
    if full:
        for entry in prot["labels"] + prot["paths"]:
            if rx.search(entry):
                return entry
    return None


def pgrep_args(args: list[str], signal_too: bool) -> tuple[list[str], list[str], bool, bool, bool, str | None]:
    """(the selection options, the patterns, -f, -x, -i, a reason this is wide) of a pgrep/pkill line. Every word
    that is no option and no option's value is a pattern, and a process that matches one of them is selected."""
    keep: list[str] = []
    patterns: list[str] = []
    full = exact = fold = False
    why = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            keep += args[i:]
            patterns += args[i + 1:]
            break
        if a in PGREP_USER or a.startswith(("--uid=", "--euid=")):
            why = "a whole user's processes"
        if a == "--inverse":
            why = "every process except the ones matching"
        if signal_too and PKILL_SIGNAL.fullmatch(a):
            i += 1
            continue
        if signal_too and a == "--signal":
            i += 2
            continue
        if a.startswith("--"):
            keep.append(a)
            if a in PGREP_VALUE and i + 1 < len(args):
                keep.append(args[i + 1])
                i += 1
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            letters = a[1:]
            at = next((k for k, c in enumerate(letters) if c in PGREP_VALUE_LETTERS), None)
            takes_next = at == len(letters) - 1 if at is not None else a in PGREP_VALUE
            if at is not None:
                why = "a whole user's processes" if letters[at] in "uU" else why
                letters = letters[:at]                      # what follows is the value and no letters
            if "v" in letters:
                why = "every process except the ones matching"
            full = full or "f" in letters
            exact = exact or "x" in letters
            fold = fold or "i" in letters
            keep.append(a)
            if takes_next and i + 1 < len(args):
                keep.append(args[i + 1])
                i += 1
            i += 1
            continue
        patterns.append(a)
        keep.append(a)
        i += 1
    return keep, patterns, full, exact, fold, why


def pattern_kill(args: list[str], what: str, cfg: dict, resolve: Resolver, signal_too: bool,
                 first_only: bool = False) -> str | None:
    keep, patterns, full, exact, fold, why = pgrep_args(args, signal_too)
    if why:
        return f"`{what}` here selects {why}"
    prot = protected(cfg)
    for pattern in patterns:
        hit = pattern_reaches(pattern, full, exact, fold, prot)
        if hit:
            return f"the pattern {pattern!r} matches the protected process {hit!r}"
    lines = None if any("__sub" in k for k in keep) else resolve(keep)
    if lines is None:
        return None
    for line in lines:
        hit = names_a_protected(line, prot)
        if hit:
            named = " or ".join(map(repr, patterns))
            return f"the pattern {named} would reach the protected process {hit!r}" if patterns else \
                f"`{what}` would reach the protected process {hit!r}"
    if len(lines) > max_targets(cfg) and not first_only:
        return f"`{what}` would signal {len(lines)} processes, more than the {max_targets(cfg)} one command may"
    return None


def kill_targets(args: list[str], stdin: bool = False) -> list[str]:
    """The target words of a `kill` command line (what is left after its signal and options). Behind
    `xargs` the pids come on standard input, so a lone `-9` is a signal there."""
    targets: list[str] = []
    signal_seen = False
    after_options = False
    i = 0
    while i < len(args):
        a = args[i]
        if after_options:
            targets.append(a)
        elif a == "--":
            after_options = True
        elif a in ("-s", "-n"):
            signal_seen = True
            i += 1
        elif a in ("-l", "-L", "--list", "--table"):
            return []
        elif re.fullmatch(r"-\d+", a):
            if signal_seen or (i + 1 >= len(args) and not stdin):
                targets.append(a)
            else:
                signal_seen = True
        elif a.startswith("-") and len(a) > 1 and not a.startswith("-$"):
            signal_seen = True
        else:
            targets.append(a)
        i += 1
    return targets


def session_groups() -> set[int] | None:
    """The process groups this session started (read once, when a command names a group), or None
    when the process table cannot be read, so nobody knows whose group it is."""
    table = killguard.process_table(commands=False)
    if not table:
        return None
    # a command detach started has left the session's process tree, so detach recorded its group
    return killguard.started_groups(table) | killguard.recorded_groups(table=table)


GROUP_HINT = "write the group's number; a group this session started is allowed"
#: an unread table refuses a group as a table without it does, and the reason says which it was: the
#: same command goes through once the list is there, and never for a group another caller started
UNREAD = ("may be yours or another caller's, because the running processes could not be listed. "
          "Run it again")


def check_kill(args: list[str], cfg: dict, stdin: bool = False,
               owns: Callable[[], set[int] | None] = session_groups) -> str | None:
    targets = kill_targets(args, stdin)
    literal: list[int] = []
    for t in targets:
        if re.fullmatch(r"-?\d+", t):
            literal.append(int(t))
        elif t.startswith("-") and "$" in t and t != "-$!":
            return f"`kill {t}` signals a process group this command did not start ({GROUP_HINT})"
    groups = [p for p in literal if p < -1]
    own = owns() if groups else set()
    if own is None:
        return f"{groups[0]} {UNREAD}"
    why = killguard.check(literal, own_groups=own, max_targets=max_targets(cfg))
    if why:
        return why
    if len(targets) > max_targets(cfg):
        return f"{len(targets)} targets is more than the {max_targets(cfg)} one command may signal"
    return None


def grep_patterns(steps: list[list[str]]) -> tuple[list[str], bool]:
    """The patterns the `grep` steps of a pipeline select with (an inverted one selects nothing), and
    whether a step keeps only the first line."""
    patterns: list[str] = []
    first_only = False
    for words in steps:
        words = commandline.unwrap(words)
        if not words:
            continue
        prog, args = os.path.basename(words[0]), words[1:]
        if prog == "rtk" and args[:1] == ["proxy"]:
            prog, args = os.path.basename(args[1]) if len(args) > 1 else "", args[2:]
        if prog in ("grep", "egrep", "rg", "pgrep") and prog != "pgrep":
            if any(a in ("-v", "--invert-match") or (a.startswith("-") and not a.startswith("--") and "v" in a[1:]
                                                       and "e" not in a[1:]) for a in args):
                continue
            plain = [a for a in args if not a.startswith("-")]
            if plain:
                patterns.append(plain[0])
        elif prog == "head" and re.search(r"(?:^| )-(?:n ?)?1(?: |$)", " ".join(args)):
            first_only = True
    return patterns, first_only


def producers(steps: list[list[str]], cfg: dict, resolve: Resolver, strict: bool = True, direct: bool = True) -> str | None:
    """Why the pipeline (a list of commands, the first one producing the pids) selects too much. With `strict`, which is when the
    output goes straight to the kill (or into a variable the kill uses), more than a few matches are refused too, and
    with `direct` (the output is the kill's own target) so is a process listing with no grep pattern; otherwise only a protected process is."""
    first_only = grep_patterns(steps)[1] or not strict
    for words in steps:
        words = commandline.unwrap(words)
        if not words:
            continue
        prog, args = os.path.basename(words[0]), words[1:]
        if prog == "pgrep":
            why = pattern_kill(args, "pgrep", cfg, resolve, signal_too=False, first_only=first_only)
        elif prog == "pidof":
            why = None
            for n in [a for a in args if not a.startswith("-")]:
                why = why or pattern_kill(["-x", n], "pidof", cfg, resolve, signal_too=False,
                                                    first_only=first_only)
        elif prog == "ps":
            if re.search(r"(?:^|\s)-?p\b|(?:^|\s)--pid\b", " ".join(args)):
                continue
            patterns = grep_patterns(steps)[0]
            if not patterns:
                if direct:
                    return "a process listing feeding kill is a pattern kill"
                continue
            why = None
            for pat in patterns:
                why = why or pattern_kill(["-f", pat], "the process listing", cfg, resolve, signal_too=False,
                                          first_only=first_only)
        elif prog == "lsof":
            why = "`lsof -u` selects everything a user has open" \
                if any(a == "-u" or (a.startswith("-u") and len(a) > 2) for a in args) else None
        else:
            continue
        if why:
            return why
    return None


def split_substitutions(command: str) -> tuple[str, list[str]]:
    """The command with each `$(...)`, `<(...)` and backtick substitution replaced by a marker word, and
    the text of each. Single-quoted text and here-document bodies are data and are never read."""
    command = commandline.without_heredoc_bodies(command)
    out: list[str] = []
    subs: list[str] = []
    n = len(command)
    i = 0
    single = double = False
    while i < n:
        c = command[i]
        if single:
            single = c != "'"
        elif c == "\\" and i + 1 < n:
            out.append(c)
            i += 1
            c = command[i]
        elif c == "'" and not double:
            single = True
        elif c == '"':
            double = not double
        elif command.startswith("$(", i) and not command.startswith("$((", i) or \
                command.startswith("<(", i) and not double and not command.startswith("<((", i):
            end = commandline.end_of_substitution(command, i + 2)
            if end is not None:
                subs.append(command[i + 2:end])
                out.append(f"__sub{len(subs) - 1}__")
                i = end + 1
                continue
        elif c == "`":
            j = command.find("`", i + 1)
            if j > 0:
                subs.append(command[i + 1:j])
                out.append(f"__sub{len(subs) - 1}__")
                i = j + 1
                continue
        out.append(c)
        i += 1
    return "".join(out), subs


#: a word that gives a variable its value, `NAME=value`, `NAME+=value` or one place of an array
_GIVES = re.compile(r"([A-Za-z_]\w*)(?:\[[^\]]*\])?\+?=(.*)", re.S)
_NAME = re.compile(r"\$\{?([A-Za-z_]\w*)")
#: what can set a variable that no `NAME=value` on the line shows. `declare`, `typeset` and `local` do with an option, since
#: `-i` reads the value as arithmetic, where a bare word is a variable, and `-n` makes the name stand for another one
_SETS_UNSEEN = {"eval", "source", ".", "let", "integer"}
_SETS_WITH_OPTION = {"declare", "typeset", "local"}
_ARITHMETIC = re.compile(r"(?<!\$)\(\(")
#: a function that the line itself defines, in both ways to write it
_DEFINES = re.compile(r"(?:^|[\s;&|({])(?:function\s+([\w.-]+)|([\w.-]+)\s*\(\s*\))")
#: programs that only show the words they are given or pass a text along. Any other one can keep a listing for later
_SHOWS = {"echo", "printf", "test", "[", "[[", ":", "true", "false", "cat", "column", "cut", "fold", "grep", "egrep", "fgrep", "rg",
          "head", "less", "nl", "paste", "rev", "sort", "tail", "tr", "uniq", "wc"}
#: programs that read only what their words name, so they give no pid of a file that somebody else wrote
_READS_NAMED = _SHOWS | {"awk", "basename", "date", "dirname", "docker", "find", "id", "jq", "launchctl", "ls", "lsof", "pgrep", "pidof",
                         "ps", "sed", "stat", "systemctl", "tmux"}
#: a file the line writes, by a redirection or by `tee`
_INTO_FILE = re.compile(r"(?:(?<![<&\d])[12&]?>>?\|?|\btee\b(?:[ \t]+-\S+)*)[ \t]*[\"']?([^\s\"';|&()<>]+)")


def _without_single_quoted(text: str) -> str:
    """`text` without what a single quote closes. Between double quotes a single quote is a letter like any other, and the
    shell still fills in a variable there (`python3 -c "print('$X')"`)."""
    out, i, double = [], 0, False
    while i < len(text):
        c = text[i]
        if c == "'" and not double:
            end = text.find("'", i + 1)
            if end >= 0:
                i = end + 1
                continue
        elif c == "\\":
            out.append(text[i:i + 2])
            i += 2
            continue
        elif c == '"':
            double = not double
        out.append(c)
        i += 1
    return "".join(out)


def _named_inside(sub: str, written: set[str]) -> str | None:
    """What of the substitution `sub` can carry the output of another one: its text without what stands in single quotes
    and without the `$(` of one inside it, whose own text is here. None when it takes its text from somewhere this does
    not follow, a here-document or a file that the line writes (one of `written`)."""
    if re.search(r"<<(?!<)", sub.replace("<<<", " ")) or _ARITHMETIC.search(sub):
        return None
    steps = commandline.parse(sub)
    for step in steps:
        words = commandline.unwrap(step["words"])
        if any(os.path.basename(w) in _SETS_UNSEEN for w in words[:1]) or written & {*step["reads"], *step["words"]}:
            return None
    return _without_single_quoted(sub).replace("$(", "(")


def _handed_on(steps: list[dict], subs: list[str], given: dict[str, list[str]], unseen: bool) -> set[int]:
    """The numbers of the substitutions whose output, or a variable that holds it, goes to a program that can keep it for
    a later one. A program that only shows it does not, and a file counts when `unseen` says that what gives the target
    may read a file the line does not name there.

    One walk back from those programs answers for all substitutions, and it reads each text once. The first version
    followed every substitution forward by itself, and a chain of 200 took seconds. A hook that runs out of time
    checks nothing, so a long line would have passed."""
    todo: list[str] = []                                       # every text that such a program is given
    for line in [steps, *(commandline.parse(sub) for sub in subs)]:
        keeps = False                                          # of this program and of each one a pipe hands its output to
        for i in range(len(line) - 1, -1, -1):
            step = line[i]
            first = (commandline.unwrap(step["words"]) or [""])[0]
            keeps = (os.path.basename(first) not in _SHOWS
                     or unseen and bool(set(step["writes"] + step["appends"]) - commandline.NOT_FILES)
                     or i + 1 < len(line) and line[i + 1]["piped"] and keeps)
            if keeps and first:
                todo += [*step["words"], *step["reads"], step["heredoc"] or ""]
    found: set[int] = set()
    seen: set[str] = set()
    while todo:
        text = todo.pop()
        names = _NAME.findall(text)
        for n in {int(n) for n in re.findall(r"__sub(\d+)__", text)} - found:
            found.add(n)
            if n < len(subs):
                names += _NAME.findall(_without_single_quoted(subs[n]))
        for name in set(names) - seen:
            seen.add(name)
            todo += given.get(name, [])
    return found


def flows(steps: list[dict], targets: list[str], subs: list[str] = (), command: str = "") -> set[int] | None:
    """The numbers of the substitutions whose output can reach the kill targets `targets` through the variables of
    the line, or None when the line does not show where a variable of theirs gets its value (a loop, a `read`, an
    array, arithmetic, `eval`, or a name that nothing here sets), so any output may be the one. A variable that stands
    inside a substitution (`subs`) reaches what that one gives, so `P=$(echo "$X" | head -9)` carries X on. One whose
    output goes to a program that can keep it (`python3 keep.py "$X"`) counts too, since a later one may give it back."""
    if not targets:
        return set()
    if _ARITHMETIC.search(commandline.without_heredoc_bodies(command)):
        return None
    defined = {a or b for a, b in _DEFINES.findall(_without_single_quoted(commandline.without_heredoc_bodies(command)))}
    unseen = False                             # whether something that gives a target may read a file not named there
    written = {m.group(1) for m in _INTO_FILE.finditer(command)} - {"/dev/null"}
    given: dict[str, list[str]] = {}
    plain: set[str] = set()
    for step in steps:
        words = step["words"]
        first = os.path.basename((commandline.unwrap(words) or [""])[0])
        if first in _SETS_UNSEEN or first in _SETS_WITH_OPTION and any(w[:1] in "-+" for w in words[1:]):
            return None
        for w in words:
            if m := _GIVES.fullmatch(w):
                given.setdefault(m.group(1), []).append(m.group(2))
            else:
                plain.add(w)
    found: set[int] = set()
    seen: set[str] = set()
    todo = [t for t in targets if t != "-$!"]
    while todo:
        text = todo.pop()
        for n in {int(n) for n in re.findall(r"__sub(\d+)__", text)} - found:
            found.add(n)
            if n < len(subs):
                inside = _named_inside(subs[n], written)
                if inside is None or defined & set(re.findall(r"[\w.-]+", inside)):   # what a function gives stands elsewhere
                    return None
                unseen = unseen or any(os.path.basename(w[0]) not in _READS_NAMED for step in commandline.parse(subs[n])
                                       if (w := commandline.unwrap(step["words"])))
                todo.append(inside)
        if "$" in _NAME.sub("", text):             # $1, $@, ${!name}: what it holds is not on the line
            return None
        for name in set(_NAME.findall(text)) - seen:
            seen.add(name)
            # a bare word of that name is `read NAME`, `for NAME in` or `printf -v NAME`; an empty value is an array's
            if name in plain or not all(given.get(name) or [""]):
                return None
            todo += given[name]
    return found | _handed_on(steps, subs, given, unseen)


#: words that open a loop, and the ones that can stand before a command of a body
_OPENS = {"while", "until", "for", "select"}
_LEADS = _OPENS | {"do", "then", "else", "elif", "if", "{", "(", "!", "time"}


def _depth_after(words: list[str], depth: int) -> int:
    """How many loops are open after a command, when `depth` were open before it."""
    if words[:1] == ["done"]:
        return depth - 1
    for w in words:
        if w not in _LEADS:
            break
        depth += w in _OPENS
    return depth


def _named_by(texts: list[str], subs: list[str], given: dict[str, list[str]]) -> set[str]:
    """Every variable that `texts` names, by itself, inside a substitution or through what another one was given."""
    found: set[str] = set()
    read: set[int] = set()
    todo = list(texts)
    while todo:
        text = todo.pop()
        for n in {int(n) for n in re.findall(r"__sub(\d+)__", text)} - read:
            read.add(n)
            if n < len(subs):
                todo.append(_without_single_quoted(subs[n]))
        for name in set(_NAME.findall(text)) - found:
            found.add(name)
            todo += given.get(name, [])
    return found


def read_kills(steps: list[dict], subs: list[str], cfg: dict, resolve: Resolver) -> str | None:
    """Why a listing that a pipe hands to `read` selects too much, when a `kill` gets what was read
    (`pgrep x | while read p; do kill $p; done`). It ends with the loop, so the same name used for something else
    further on does not count, unless a variable set inside the loop takes it out. A bare process listing is refused
    only when the kill is the first command of the body, since one that stands before it may choose among the lines."""
    if not any(st["piped"] and (commandline.unwrap(st["words"]) or [""])[0] == "read" for st in steps):
        return None
    kills: list[tuple[int, list[str]]] = []    # each kill, by its place, with the texts its targets come from
    for i, step in enumerate(steps):
        words = commandline.unwrap(step["words"])
        prog = os.path.basename((words or [""])[0])
        if prog == "kill":
            kills.append((i, kill_targets(words[1:])))
        elif prog == "xargs" and any(os.path.basename(w) == "kill" for w in words):
            k = i
            while k > 0 and steps[k]["piped"] and (commandline.unwrap(steps[k]["words"]) or [""])[0] != "read":
                k -= 1
            kills.append((i, [w for st in steps[k:i] for w in st["words"]]))
    for i, step in enumerate(steps):
        words = commandline.unwrap(step["words"])
        if not step["piped"] or words[:1] != ["read"]:
            continue
        names = {w for w in words[1:] if re.fullmatch(r"[A-Za-z_]\w*", w)} or {"REPLY"}
        end, depth = i + 1, _depth_after(step["words"], 0)
        if depth:
            while end < len(steps) and (depth := _depth_after(steps[end]["words"], depth)) > 0:
                end += 1
        else:
            end = len(steps)
        given: dict[str, list[str]] = {}
        for st in steps[i + 1:end]:
            for w in st["words"]:
                if m := _GIVES.fullmatch(w):
                    given.setdefault(m.group(1), []).append(m.group(2))
        fed = [at for at, texts in kills if at > i and
               names & (_named_by(texts, subs, given) if at < end else
                        _named_by([g for n in _named_by(texts, subs, {}) for g in given.get(n, [])], subs, given))]
        if not fed:
            continue
        k = i
        while k > 0 and steps[k]["piped"]:
            k -= 1
        first = next((j for j in range(i + 1, len(steps)) if commandline.unwrap(steps[j]["words"])), None)
        why = producers([st["words"] for st in steps[k:i]], cfg, resolve, direct=first in fed)
        if why:
            return why
    return None


def shell_script(words: list[str]) -> str | None:
    """The script given to `bash -c`, `sh -c`, `zsh -c` or `eval`, or None."""
    if not words:
        return None
    prog = os.path.basename(words[0])
    if prog == "eval":
        return " ".join(words[1:])
    if prog in ("bash", "sh", "zsh", "dash", "ksh"):
        for i, w in enumerate(words[1:], 1):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", w) and i + 1 < len(words):
                return words[i + 1]
            if not w.startswith("-"):
                return None
    return None


#: programs that list processes, and those that hand on all or a part of the file they name last
_LISTS = {"pgrep", "pidof", "ps", "lsof"}
_READS_LAST = r"(?:e|f)?grep|awk|cut|head|sed|sort|tail|tr|uniq"


def listings_in_place(command: str) -> str:
    """The line with each file that a process listing was written into earlier on it read as that listing, so
    `pgrep x > f; kill $(cat f)` becomes `pgrep x > f; kill $(pgrep x)` and is judged by the same rules. A file the
    line only reads (`kill $(cat server.pid)`) stays as it is, since nothing here says what it holds. The same goes
    for a listing that `<(...)` hands to `cat` or `xargs`."""
    command = re.sub(r"(\bxargs\b[^|;&\n<]*)<\s*<\(([^()]*)\)", r"\2 | \1", command)
    command = re.sub(r"\bcat\s+<\(([^()]*)\)", r"\1", command)
    steps = commandline.parse(split_substitutions(command)[0])
    for i, step in enumerate(steps):
        targets = [*step["writes"], *step["appends"]]
        words = commandline.unwrap(step["words"])
        if words and os.path.basename(words[0]) == "tee":
            targets += [w for w in words[1:] if not w.startswith("-")]
        first = i
        while first > 0 and steps[first]["piped"]:
            first -= 1
        line = [commandline.unwrap(st["words"]) for st in steps[first:i + 1]]
        if not any(w and os.path.basename(w[0]) in _LISTS for w in line):
            continue
        listing = " | ".join(shlex.join(w) for w in line if w and os.path.basename(w[0]) != "tee")
        for target in set(targets) - commandline.NOT_FILES:
            name = r"""["']?""" + re.escape(target) + r"""["']?(?![\w./-])"""
            wrote = re.search(r"(?:>|\btee\b(?:\s+-\w+)*)\s*" + name, command)
            if not wrote:
                continue
            rest = command[wrote.end():]
            for pattern, instead in (
                    (r"(\$\(|`)\s*(?:cat\s+|<\s*)" + name + r"\s*(\)|`)", r"\1{}\2"),
                    (r"\bcat\s+" + name + r"(?=\s*\|)", "{}"),
                    (r"\b((?:" + _READS_LAST + r")\b[^|;&\n()`]*?)\s" + name + r"(?=\s*(?:[|;&)`\n]|$))", r"{} | \1"),
                    (r"(\bxargs\b[^|;&\n<]*)<\s*" + name, r"{} | \1"),
                    (r"(?<![<\d])<\s*" + name, "< <({})")):
                rest = re.sub(pattern, lambda m, instead=instead: m.expand(instead.replace("{}", "\0")).replace("\0", listing), rest)
            command = command[:wrote.end()] + rest
    return command


def check_command(command: str, cfg: dict, resolve: Resolver, depth: int = 0,
                  owns: Callable[[], set[int] | None] = session_groups) -> str | None:
    """Why the line signals too much, or None. It is judged as it stands, and once more with `listings_in_place`."""
    if "kill" not in command or depth > MAX_DEPTH:
        return None
    why = _check_as_written(command, cfg, resolve, depth, owns)
    if why is None and (read := listings_in_place(command)) != command:
        why = _check_as_written(read, cfg, resolve, depth, owns)
    return why


def _check_as_written(command: str, cfg: dict, resolve: Resolver, depth: int,
                      owns: Callable[[], set[int] | None]) -> str | None:
    text, subs = split_substitutions(command)
    steps = commandline.parse(text)
    kills = False
    direct: set[int] = set()
    by_name: list[str] = []                    # the kill targets that stand in a variable
    for i, step in enumerate(steps):
        words = commandline.unwrap(step["words"])
        if not words:
            continue
        prog, args = os.path.basename(words[0]), words[1:]
        if prog in ALWAYS_WIDE:
            return f"`{prog}` signals every process of that name"
        if prog == "kill":
            kills = True
            why = check_kill(args, cfg, owns=owns)
            direct.update(int(m) for t in args for m in re.findall(r"__sub(\d+)__", t))
            by_name += [t for t in kill_targets(args) if "$" in t and t != "-$!"]
        elif prog == "pkill":
            why = pattern_kill(args, "pkill", cfg, resolve, signal_too=True)
        elif prog == "xargs":
            why = None
            j = 1
            while j < len(words) and words[j].startswith("-"):
                j += 2 if words[j] in XARGS_VALUE else 1
            run = commandline.unwrap(words[j:])
            if run and os.path.basename(run[0]) in ALWAYS_WIDE:
                why = f"`xargs {os.path.basename(run[0])}` signals every process of that name"
            elif run and os.path.basename(run[0]) == "kill":
                kills = True
                k = i
                while k > 0 and steps[k]["piped"]:
                    k -= 1
                why = producers([st["words"] for st in steps[k:i]], cfg, resolve) if k < i else None
                if why is None:
                    why = check_kill(run[1:], cfg, stdin=True, owns=owns)
        else:
            script = shell_script(words)
            why = check_command(script, cfg, resolve, depth + 1, owns) if script else None
        if why:
            return why
    if kills and (why := read_kills(steps, subs, cfg, resolve)):
        return why
    reached = flows(steps, by_name, subs, command)
    for n, sub in enumerate(subs):
        why = check_command(sub, cfg, resolve, depth + 1, owns)
        if why:
            return why
        if kills:
            why = producers([st["words"] for st in commandline.parse(split_substitutions(sub)[0])],
                             cfg, resolve, strict=n in direct or reached is None or n in reached, direct=n in direct)
            if why:
                return why
    return None


def check(payload: dict, cfg: dict, resolve: Resolver = processes,
          owns: Callable[[], set[int] | None] = session_groups) -> str | None:
    if payload.get("tool_name", "") != "Bash":
        return None
    return check_command(str((payload.get("tool_input") or {}).get("command", "")), cfg, resolve, owns=owns)


@ending.ends
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    path = None
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            path = argv[i + 1]
    cfg = load(path)
    why = check(json.load(sys.stdin), cfg)
    if why:
        extra = f" {cfg['message']}" if isinstance(cfg.get("message"), str) and cfg["message"] else ""
        print(f"Blocked: {why}. This command could end processes that keep the machine reachable, "
              f"and there is no approval for it. {SAFE_WAY}{extra}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
