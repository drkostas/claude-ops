"""Keep a session's own acts away from the helpers it starts (a PreToolUse hook).

A session starts a helper (a subagent) for one step of its work. The helper often begins with a short text and on a
smaller model, so it knows none of the agreements the session works under, and a sentence such as "never send
anything" in its brief is a request and no lock. This hook is the lock. Claude Code names the helper that makes a call
(`agent_id`, and its kind in `agent_type`), and the helper cannot change that. The settings say which acts belong to
the session. In a helper they are refused with words that tell it what to do instead, and in the session itself
nothing changes at all.

    {"acts": [
       {"what": "sends a message", "commands": ["^notify send\\\\b"], "tools": "mcp__chat__.*",
        "but_tools": "mcp__chat__(?:list|read)_.*"},
       {"what": "changes the live database", "databases": ["production"], "connections": ["LIVE_DSN"]},
       {"what": "makes a commit", "commands": ["^git commit\\\\b"], "but": ["--dry-run"], "trusted_may": true},
       {"what": "deletes a file", "deletes_outside": ["/tmp"], "trusted_may": true},
       {"what": "changes a setting", "replaces_inside": ["~/.config"], "trusted_may": true}],
     "trusted": {"kinds": ["general-purpose"], "models": "opus"},
     "way": "Stop here and write in your last message what is needed. The session that started you does it."}

An act has a name (`what`, which ends the sentence "this ...") and one or more ways to know it:

- `commands`: patterns, each searched in one command of the line. The command is written the same way however it was
  typed: the program without its folder, `git` and `gh` without the options in front of their verb, a script by its
  file name also behind `bash` or `python3`, and a Python module as `python -m <module> ...`, also when the line names
  the module's file. `but` names patterns that make a command harmless again. They read it with the variables the line
  sets in front (`STAGE=test deploy.sh`), and a word that holds a space, such as a message, reads as `_` there, since
  an option that a text talks about changes nothing. A variable that the line sets and does not export reaches no
  program, so it does not count there. `from_session`, beside `acts`, names variables that count as well when the
  session was started with them;
- `tools`: a pattern for the whole name of a tool, with `but_tools` for the ones that only read;
- `databases`: the databases that may only be read. A statement for `psql` goes through when it begins with a word
  that reads (SELECT, SHOW, EXPLAIN and the like) and holds no word that writes. The same holds for a statement that a
  Python program hands to `execute`, when the program names the database or one of the `connections`, the names its
  code has for a connection to it;
- `opened_to_write`: the databases that are opened for reading only. A `psql` on one of them goes through when the line
  gives the connection `default_transaction_read_only=on` (in `PGOPTIONS` or in the address), because then the server
  itself refuses a write, also one inside a file or a function that nobody can read here. The same setting as the first
  statement does too, in a `-c` of its own or in front of the others on standard input. A statement that takes it back
  is refused, and with the first statement also a reconnect or a reset, which only the connection's own setting outlives. A Python program that names the database, or one of the `connections`, and calls `execute`
  needs the same setting, or a connection it makes read only;
- `deletes_outside`: `rm`, `unlink` and `find -delete` may only delete below these folders, and so may a Python program
  through `os` and `shutil`. A path that cannot be read from the line is refused too, because nobody can say where it
  leads.
- `replaces_inside`: folders whose files a helper leaves as they are, such as the settings of other programs. Refused is
  a line that writes, moves or links onto a file below them, or moves one away, by a redirection, `tee`, `sed -i`, `cp`,
  `mv`, `ln`, `install`, `rsync`, `touch`, `truncate`, `dd`, `curl -o`, `plutil`, `tar`, `unzip` or `chmod`, or by a
  write call of a Python program. The tools Write, Edit, MultiEdit and NotebookEdit are read too, when the hook is given their calls. A
  copy out of the folders goes through, and so does a path whose beginning cannot be read.
- `imports`: Python packages whose code acts on a live system when nothing else is said. Refused is a program that
  imports one, from the line or from a file, also a file that a commit holds, because the question is not what its code
  says but what it is pointed at. `but` names the variable that points it somewhere harmless (`\\bSTAGE=test\\b`).

Read as well are the line inside `bash -c`, `$(...)` or backticks, the command behind `xargs`, `find -exec`, `npx` or `uv run`, a
script the line starts and what a Python program starts through `subprocess` or `os.system`. A script that the checked out commit holds is left alone, because somebody has read it.

An act with `trusted_may` is open to a trusted helper. `trusted` says who that is, by kind and by model, and when both
stand there both must fit. The model is the one Claude Code names in the call, or the one in the helper's own transcript
when it names none, and one that cannot be read is not trusted.

What it does not see: a request that a program makes by itself, a path, a statement or a command that a program puts
together while it runs, what a function of another file does, a query that calls a function which writes (`opened_to_write` does), and a program in a language other
than the shell's and Python. A server that a helper must not change needs a lock of its own too.

With no settings nothing is refused. The file is `--config`, else `CLAUDE_OPS_HELPER_ACTS_CONFIG`, else
`~/.config/claude-ops/helper-acts.json`.

    python3 -P -m claude_ops.hooks.helper_acts [--config FILE]
"""
from __future__ import annotations

import ast
import functools
import glob
import json
import os
import re
import shlex
import sys
import warnings
from urllib.parse import unquote

from . import commandline, ending, no_way_back
from .wide_kill import XARGS_VALUE
from .held_devices import SHELLS, SOURCES, committed, is_shell, read_script, script_of

DEFAULT_CONFIG = "~/.config/claude-ops/helper-acts.json"
CONFIG_ENV = "CLAUDE_OPS_HELPER_ACTS_CONFIG"
MAX_DEPTH = 4
#: the keys of an act that hold one text or a list of texts
LISTS = {"commands", "but", "tools", "but_tools", "databases", "opened_to_write", "connections", "imports", "deletes_outside", "replaces_inside"}
#: how much of a transcript's end is read for the model
TAIL = 512 * 1024
#: the tools that change a file, and the field each names it in
FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
#: the short options that take a value, so that the letters behind one in the same word are its value (`-Hfoo`)
TAKES = {"curl": "AbcCdDeEFhHKmoPQrtTuUwxXyYz", "wget": "aABDeiIlOoPQRtTUwX", "tar": "bCfIKNTVX", "unzip": "dPxt"}
#: the first words of a statement that reads, or that only opens and closes a transaction
READS = {"SELECT", "SHOW", "EXPLAIN", "TABLE", "VALUES", "WITH", "SET", "RESET", "BEGIN", "START", "COMMIT", "ROLLBACK", "END",
         "ABORT", "FETCH", "DECLARE", "CLOSE", "LISTEN", "UNLISTEN", "SAVEPOINT", "RELEASE", "COPY", "DISCARD"}
#: a statement inside a reading one that writes all the same (`WITH gone AS (DELETE FROM ...) SELECT ...`)
WRITES = re.compile(r"\b(?:INSERT\s+INTO|UPDATE\s+(?:ONLY\s+)?[\w.\"]+\s+(?:(?:AS\s+)?\w+\s+)?SET|DELETE\s+FROM|MERGE\s+INTO|TRUNCATE)\b"
                    r"|\bCOPY\s+(?!\s*\()[^;]*?\bFROM\b|\bSELECT\b[^;]*?\bINTO\s+(?:TEMP\w*\s+|UNLOGGED\s+)?(?:TABLE\s+)?[\w.\"]+\s+FROM\b", re.I)
#: what opens a connection that cannot write, and what takes that back
READ_ONLY = re.compile(r"\bdefault_transaction_read_only\s*=\s*'?(\w+)", re.I)
MADE_READ_ONLY = re.compile(r"SET\s+(?:SESSION\s+)?(?:default_transaction_read_only\s*(?:=|TO\b)\s*'?(?:on|true|yes|1)\b"
                            r"|CHARACTERISTICS\s+AS\s+TRANSACTION\s+READ\s+ONLY\b)", re.I)
IN_CODE_OPTIONS = re.compile(r"\bPGOPTIONS\b['\"]?\]?\s*[:=]\s*f?['\"]([^'\"\n]*)")
#: what makes a session forget that statement, and not what its connection was opened with
LOST = re.compile(r"(?:^|\s|;)\\c(?:onnect)?\b|\bDISCARD\s+ALL\b|\bRESET\b|_read_only\s*(?:=|TO\b)\s*DEFAULT\b", re.I)
CODE_READ_ONLY = re.compile(r"\bdefault_transaction_read_only\s*(?:=|\bTO\b)\s*'?(?:on|true|yes|1)\b|\bread_?only\s*=\s*True\b"
                            r"|\bset_read_only\(\s*True\b|\bTRANSACTION\s+READ\s+ONLY\b", re.I)
WRITABLE = re.compile(r"\bREAD\s+WRITE\b|\btransaction_read_only\b['\"]?\s*(?:=|\bTO\b|,)\s*['\"]?(?:off|false|no|0)\b"
                      r"|\bdefault_transaction_read_only\b['\"]?\s*(?:=|\bTO\b|,)\s*['\"]?(?:off|false|no|0)\b|\bread_?only\s*=\s*False\b", re.I)
#: psql's own lines (`\\timing on`), which are no statement
META = re.compile(r"^\s*\\(?!c(?:onnect)?\b)[^\n]*$", re.M)
EXPORTED = re.compile(r"\b(?:export|declare\s+-\w*x\w*|typeset\s+-\w*x\w*)\s([^\n;|&]*)")
ALL_EXPORTED = re.compile(r"\bset\s+-[b-z]*a|\bset\s+-o\s+allexport\b")
#: what takes a variable away again before a program starts
TAKEN = re.compile(r"\bunset\s+(?!-f)([^\n;|&]*)|\bexport\s+-n\s+([^\n;|&]*)")
#: `env` with what stands in front of the program it starts
ENV_FRONT = re.compile(r"""\benv((?:\s+(?:-u\s*\w+|--unset[= ]\w+|-i|-|--ignore-environment|-[0v]+|\w+=(?:'[^']*'|"[^"]*"|[^\s'"])*)(?=\s))+)""")
#: what a program hands a statement to a database with
EXECUTES = {"execute", "executemany", "executescript", "execute_batch", "execute_values", "copy_expert"}
#: what a program starts another program with
STARTS = {"run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput", "system", "popen",
          "create_subprocess_exec", "create_subprocess_shell"}
#: what a program deletes a file or a folder with, each only as `os.` or `shutil.`, since a list has a `remove` too
REMOVES = {"remove", "unlink", "rmdir", "removedirs", "rmtree"}
#: programs that start the command behind them, and their options that take a value
STARTERS = {"xargs": XARGS_VALUE, "uv run": {"--with", "--python", "-p", "--project", "--directory", "--extra", "--group"},
            "npx": {"-p", "--package"}, "bunx": {"-p", "--package"}, "pnpm dlx": {"--package"}, "uvx": {"--from", "--with", "--python", "-p"}}
TICKS = re.compile(r"`([^`]+)`")


def settings(argv: list[str]) -> dict:
    """The settings, from `--config`, the environment or the default file; {} when none is readable."""
    path = argv[argv.index("--config") + 1] if "--config" in argv[:-1] else os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return ending.mapping(json.load(f))
    except (OSError, ValueError) as e:
        ending.unread(e, path, DEFAULT_CONFIG)
        return {}


class Texts(list):
    """The texts of a setting, read once."""


def texts(value: object) -> list[str]:
    if isinstance(value, Texts):
        return value
    return [value] if isinstance(value, str) else [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def found(patterns: object, text: str) -> bool:
    """Whether one of these patterns stands in the text. One that does not compile is a fault, and the others count."""
    for p in texts(patterns):
        try:
            if re.search(p, text):
                return True
        except (re.error, OverflowError, RecursionError):
            ending.fault("a pattern in its settings does not compile")
    return False


class Acts(list):
    """The acts, and beside them what lets a line that none of them names pass with one look."""

    def __init__(self, acts: list[dict]):
        super().__init__(acts)
        #: those that ask for more than the words of a command
        self.more = [a for a in acts if any(texts(a.get(k)) for k in ("databases", "opened_to_write", "deletes_outside", "replaces_inside"))]
        patterns = [p for a in acts for p in texts(a.get("commands"))]
        self.any = None
        # joined, a pattern with a group number, a name or flags of its own would mean something else
        if not any(re.search(r"\\[1-9]|\(\?(?:P|[aiLmsux-]+\)|\()", p) for p in patterns):
            try:
                for p in patterns:                                # one that does not compile alone may compile joined
                    re.compile(p)
                self.any = re.compile("|".join(f"(?:{p})" for p in patterns) or r"(?!)")
            except (re.error, OverflowError, RecursionError):
                pass

    def for_line(self, line: str) -> list[dict]:
        """The acts that can stand on this line, in their order."""
        return self if self.any is None or self.any.search(line) else self.more


def named(pattern: object, name: str) -> bool:
    return bool(texts(pattern)) and found([rf"^(?:{p})$" for p in texts(pattern)], name)


# --- who asks -----------------------------------------------------------------------------------------------------

def model_of(payload: dict) -> str:
    """The model the helper runs on, or "" when that cannot be read. Claude Code names it in each call since 2.1.345. An
    older one is read from the newest answer in the helper's own transcript, where the first call finds none yet."""
    named = payload.get("model")
    if isinstance(named, str) and named:
        return named
    ident, path = str(payload.get("agent_id") or ""), str(payload.get("transcript_path") or "")
    if not re.fullmatch(r"[\w-]+", ident) or not path:
        return ""
    if os.path.basename(path) != f"agent-{ident}.jsonl":
        inside = glob.glob(os.path.join(glob.escape(os.path.splitext(path)[0]), "subagents", "**", f"agent-{ident}.jsonl"), recursive=True)
        path = inside[0] if inside else ""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - TAIL))
            lines = f.read().splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if b'"assistant"' not in line:
            continue
        try:
            said = json.loads(line)
        except ValueError:                                        # the first line may be cut, the last one half written
            continue
        model = (said.get("message") or {}).get("model") if isinstance(said, dict) and said.get("type") == "assistant" else None
        if isinstance(model, str) and not model.startswith("<"):
            return model
    return ""


def trusted(payload: dict, cfg: dict) -> bool:
    who = cfg.get("trusted")
    if not isinstance(who, dict) or not (who.get("kinds") or who.get("models")):
        return False
    if "kinds" in who and str(payload.get("agent_type") or "") not in texts(who["kinds"]):
        return False
    model = model_of(payload) if "models" in who else ""
    return "models" not in who or bool(model) and found(who["models"], model)


# --- one command --------------------------------------------------------------------------------------------------

def only_checked(words: list[str]) -> bool:
    """`bash -n FILE`: the shell reads the script for mistakes and runs none of it."""
    if os.path.basename(words[0]) not in ("bash", "sh", "zsh", "dash", "ksh"):
        return False
    for w in words[1:]:
        if not re.fullmatch(r"-\w+|--[\w-]+", w) or w in ("-c", "-o"):
            return False
        if w[1] != "-" and "n" in w:
            return "c" not in w
    return False


def by_file(path: str) -> str:
    """How a Python file reads in a command: as `python -m <module>` when a package holds it, else by its name."""
    folder, name = os.path.split(os.path.normpath(path))
    parts = [os.path.splitext(name)[0]]
    while os.path.isfile(os.path.join(folder, "__init__.py")) and len(parts) < 20:
        folder, top = os.path.split(folder)
        parts.insert(0, top)
    return "python -m " + ".".join(parts) if len(parts) > 1 else name


def behind(words: list[str]) -> list[list[str]]:
    """The commands that this one starts with its last words (`xargs git push`, `find . -exec git add {} +`)."""
    program = os.path.basename(words[0])
    if program == "find":
        out = []
        for i, w in enumerate(words):
            if w in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((j for j in range(i + 1, len(words)) if words[j] in (";", "+")), len(words))
                if os.path.basename(words[i + 1] if i + 1 < end else "") not in ("", "rm", "unlink"):   # `deletes` reads those
                    out.append(["$INPUT" if w == "{}" else w for w in words[i + 1:end]])   # nobody knows here what it finds
        return out
    two = " ".join([program, *words[1:2]])
    name = two if two in STARTERS else program if program in STARTERS else None
    if name is None:
        return []
    i = len(name.split())
    while i < len(words) and words[i].startswith("-"):
        i += 1
        if words[i - 1] == "--":
            break
        i += words[i - 1] in STARTERS[name]
    return [words[i:]] if i < len(words) else []


def ticked(words: list[str], command: str) -> list[str]:
    """The lines in backticks that the shell runs before this command. A text in single quotes or behind a backslash is
    not run."""
    line = " ".join(words)
    if line.count("`") < 2 or "\\`" in command:
        return []
    literal = [w for w in words if "`" in w and any(f"{w[:i]}'{w[i:]}'" in command for i in range(w.index("`") + 1))]
    return [t for t in TICKS.findall(line) if not any(f"`{t}`" in w for w in literal)]


def spelled(words: list[str], here: str, names: dict) -> str:
    """The command as the patterns read it, the same for each way to type it."""
    program = os.path.basename(words[0])
    if program == "git":
        inv = commandline.parse_git(words[1:], here, names)
        return " ".join(["git", inv["sub"], *inv["args"]]) if inv else " ".join(words)
    if program == "gh":
        at = next((i for i, w in enumerate(words[1:], 1) if w in ("-R", "--repo") or w.startswith("--repo=")), None)
        if at is not None:                                        # the repository may stand in front of the verb
            words = words[:at] + words[at + (1 if "=" in words[at] else 2):]
        return " ".join(["gh", *words[1:]])
    run = commandline.module_run(words)
    if run:
        return " ".join(["python -m", run[0], *run[1]])
    if program.endswith(".py"):
        return " ".join([by_file(os.path.join(here, words[0])), *words[1:]])
    if commandline.PYTHON.match(program):
        at = 1
        while at < len(words) and words[at].startswith("-") and words[at] not in ("-", "-c"):
            at += 2 if words[at] in commandline.PYTHON_WITH_VALUE else 1
        if at < len(words) and not words[at].startswith("-"):
            return " ".join([by_file(os.path.join(here, words[at])), *words[at + 1:]])
    if program in ("bash", "sh", "zsh", "dash", "ksh", "source", "."):
        name = commandline.script_file(words)
        if name:
            return " ".join([os.path.basename(name), *words[words.index(name) + 1:]])
    return " ".join([program, *words[1:]])


def writes_to(cmd: dict, here: str, given: str, bases: list[str], options: str | None = None) -> bool:
    """Whether this `psql` hands a statement that writes to one of these databases. With `options`, the PGOPTIONS it
    starts with, the question is whether it could write there, so whether its connection is opened for more than reading."""
    program = os.path.basename(cmd["words"][0])
    if program not in ("psql", "dropdb", "createdb", "pg_restore"):
        return False
    valued = "psql" if program == "psql" else "pg_restore" if program == "pg_restore" else "dropdb"
    opts, free = no_way_back.options(valued, [commandline.expand(a, cmd["names"]) for a in cmd["words"][1:]])
    last = dict(opts)
    if program in ("dropdb", "createdb"):
        return bool(free) and free[0] in bases
    if "dbname" not in last and free and program == "psql":
        last["dbname"] = free[0]
    said = {k: cmd["env"].get(k) or cmd["names"].get(k) or "" for k in ("PGDATABASE", "PGUSER")}
    connected = no_way_back.database(last.get("dbname", "")) or said["PGDATABASE"] or last.get("username") or said["PGUSER"]
    if program == "pg_restore":
        return connected in bases
    files = [*cmd["stdin"], *(os.path.join(here, v) for o, v in opts if o == "file")]
    sql = ";\n".join([cmd["heredoc"] or "", given, *(v for o, v in opts if o == "command"), *(no_way_back.text_of(f) for f in files)])
    parts = no_way_back.by_database(sql, connected)
    if options is None:
        return any(base in bases and writing(part) for base, part in parts)
    address = unquote(last.get("dbname", ""))                     # its own options take the place of PGOPTIONS
    found_in = READ_ONLY.findall(address if "options=" in address else options)
    sql = no_way_back.NOT_SQL.sub(lambda m: " " if m.group(0).startswith(("--", "/*")) else m.group(0), sql)
    held = bool(found_in) and found_in[-1].lower() in ("on", "true", "yes", "1") and not WRITABLE.search(sql)
    if not held and not LOST.search(sql) and not {"single-transaction", "1"} & set(last) and not WRITABLE.search(sql):
        held = begins_read_only([(o, v) for o, v in opts if o in ("command", "file")], here, cmd["heredoc"] or given or "".join(map(no_way_back.text_of, cmd["stdin"])))
    return not held and (connected in bases or any(base in bases for base, _part in parts))


def begins_read_only(told_in: list[tuple[str, str]], here: str, stdin: str) -> bool:
    """Whether the first statement makes the session read only. It holds from the next transaction on, and all of one
    `-c` is one transaction, so there it has to stand alone."""
    option, value = told_in[0] if told_in else ("stdin", stdin)
    text = no_way_back.text_of(os.path.join(here, value)) if option == "file" else value
    statements = [p.strip() for p in META.sub("", no_way_back.NOT_SQL.sub(lambda m: m.group(0) if m.group(0).startswith("'") else " ", text)).split(";") if p.strip()]
    if option == "command":
        return len(statements) == 1 and len(told_in) > 1 and bool(MADE_READ_ONLY.match(statements[0]))
    first = next((p for p in statements if MADE_READ_ONLY.match(p) or not re.match(r"SET\s", p, re.I)), "")
    return bool(MADE_READ_ONLY.match(first))


def writing(sql: str) -> bool:
    text = META.sub("", no_way_back.NOT_SQL.sub(lambda m: "''" if m.group(0).startswith("'") else " ", sql))
    for statement in text.split(";"):
        first = re.match(r"[\s(]*([A-Za-z]+)", statement)
        if first and first[1] != "X" and (first[1].upper() not in READS or WRITES.search(statement)):   # X: not known
            return True
    return False


def deletes(words: list[str], here: str, names: dict, given: dict, allowed: list[str]) -> bool:
    """Whether this deletes something that is not below one of the allowed folders, or that nobody can read here."""
    program, args = os.path.basename(words[0]), words[1:]
    if program in ("rm", "unlink", "rmdir"):
        end = args.index("--") if "--" in args else len(args)
        targets = [a for a in args[:end] if not a.startswith("-")] + args[end + 1:]
    elif program == "find":
        if "-delete" not in args and not any(a in ("-exec", "-execdir", "-ok") and os.path.basename(b) in ("rm", "unlink")
                                             for a, b in zip(args, args[1:])):
            return False
        while args and re.fullmatch(r"-[HLPEXdsx]+", args[0]):
            args = args[1:]
        first = next((i for i, a in enumerate(args) if a.startswith(("-", "(", "!", "\\"))), len(args))
        targets = args[:first] or ["."]
    else:
        return False
    tops = [os.path.realpath(os.path.expanduser(t)) for t in allowed]
    for word in (w for t in targets for w in no_way_back.spelled(t, names, given)):
        unread = re.search(r"[$`]", word)
        if unread:                                                # only the folder in front of it is known
            climbs = ".." in word[unread.start():].split("/")
            word = word[:unread.start()].rpartition("/")[0]
            if not word or climbs:
                return True
            word = os.path.realpath(os.path.join(here, word))     # the folder may be a link, as /tmp is on a Mac
        full = os.path.join(here, word)
        where = glob.glob(full) or [re.split(r"[*?\[]", full)[0]]
        for p in (no_way_back.real(w) for w in where):
            if not any((rest := no_way_back.under(p, top)) or (rest == "" and unread) for top in tops):
                return True
    return False


def valued(program: str, args: list[str], letter: str) -> list[str]:
    """What a short option is given, alone (`-o FILE`), at the end of others (`-so FILE`) or in one word (`-oFILE`)."""
    out = []
    for i, a in enumerate(args):
        m = re.match(rf"-[^-{TAKES[program]}]*{letter}(.*)$", a, re.S)
        if m:
            out += [m[1]] if m[1] else args[i + 1:i + 2]
    return out


def written(cmd: dict, words: list[str]) -> list[str]:
    """What this command writes, moves or links onto, as it names it. `mv` counts what it moves away too."""
    program, args, out = os.path.basename(words[0]), words[1:], list(cmd["writes"])
    plain = [a for a in args if not a.startswith("-")]
    if program in ("tee", "touch", "truncate", "mv"):
        out += plain
    elif program in ("cp", "ln", "install", "rsync") and len(plain) > 1:
        out += plain[-1:]
    elif program in ("chmod", "chown", "chflags"):
        out += plain[1:]
    elif program == "dd":
        out += [a[3:] for a in args if a.startswith("of=")]
    elif program in ("curl", "wget"):
        out += valued(program, args, "o" if program == "curl" else "O")
        out += [b for a, b in zip(args, args[1:]) if a in ("--output", "--output-dir", "--output-document")]
        out += [a.partition("=")[2] for a in args if a.startswith(("--output=", "--output-dir=", "--output-document="))]
        if program == "curl" and any(a == "--remote-name" or re.match(rf"-[^-{TAKES['curl']}]*O", a) for a in args):
            out.append(".")                                       # `curl -O` names the file itself, in this folder
    elif program == "plutil" and any(a in ("-replace", "-insert", "-remove", "-convert") for a in args):
        out += plain[-1:]
    elif program == "tar" and args and (args[0] in ("--extract", "--get") or re.match(rf"-?[^-{TAKES['tar']}]*x", args[0])):
        out += valued(program, args, "C") or ["."]
    elif program == "unzip" and not any(re.match(r"-[a-z]*[lptvZ]", a) for a in args):
        out += valued(program, args, "d") or ["."]
    if program in ("cp", "ln", "install", "mv"):                  # `cp -t FOLDER FILE...`
        out += [b for a, b in zip(args, args[1:]) if a in ("-t", "--target-directory")]
        out += [a.partition("=")[2] for a in args if a.startswith("--target-directory=")]
    edit = commandline.in_place(words)
    return out + (edit[1] if edit else [])


def replaces(targets: list[str], here: str, names: dict, given: dict, kept: list[str]) -> bool:
    """Whether one of these paths is one of the kept folders or below one."""
    if not targets:
        return False
    tops = [os.path.realpath(os.path.expanduser(t)) for t in kept]
    for word in (w for t in targets for w in no_way_back.spelled(t, names, given)):
        unread = re.search(r"[$`]", word)
        if unread:                                                # only the folder in front of it is known
            word = word[:unread.start()].rpartition("/")[0]
        if word and any(no_way_back.under(no_way_back.real(os.path.join(here, word)), top) is not None for top in tops):
            return True
    return False


@functools.lru_cache(maxsize=256)
def handed_on(command: str) -> tuple[bool, frozenset[str], bool, tuple[str, ...]]:
    """What the whole line says about its variables: (all are exported, the names it exports, the environment is emptied,
    the names it takes away). Kept, because every command of a line asks for it, and a long line has hundreds."""
    fronts = ENV_FRONT.findall(command)
    taken = [*map(" ".join, TAKEN.findall(command)), *(n for f in fronts for n in re.findall(r"\s(?:-u\s*|--unset[= ])(\w+)", f))]
    return (bool(ALL_EXPORTED.search(command)), frozenset(re.findall(r"\w+", " ".join(EXPORTED.findall(command)))),
            any(re.search(r"\s(?:-i|-|--ignore-environment)(?=\s|$)", f) for f in fronts),
            tuple(name for t in taken for name in re.findall(r"\w+", t)))


def reaching(cmd: dict, command: str, outer: dict | None) -> dict:
    """The variables that this command is started with, as far as the line and what is around it say so."""
    out = dict(outer or {})
    every, exported, emptied, taken = handed_on(command)
    for name, value in cmd["names"].items():
        if name in out or name == "PWD" or every or name in exported:
            out[name] = commandline.expand(value, out)
    if emptied:
        out = {}
    for name in taken:
        out.pop(name, None)
    return {**out, **{name: commandline.expand(value, out) for name, value in cmd["env"].items()}}


def ends_at(text: str, i: int) -> int:
    """Where the bracket closes whose inside begins at `i`, or the end of the text."""
    deep, quote = 1, ""
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 1
        elif quote:
            quote = "" if c == quote else quote
            if quote == '"' and text.startswith("$(", i):
                i = ends_at(text, i + 2)
        elif c in "'\"":
            quote = c
        elif c in "()":
            deep += 1 if c == "(" else -1
            if not deep:
                return i
        i += 1
    return len(text)


def substituted(command: str, start: int = 0) -> list[tuple[str, str]]:
    """The lines that the shell runs inside `$(...)`, `<(...)` and `>(...)` from `start` on, each with the part of the
    command in front of the one it stands in. A text in single quotes, behind a backslash or in a heredoc is left out."""
    out, quote, i, cut = [], "", 0, 0
    while i < len(command):
        c = command[i]
        if c == "\\" and quote != "'":
            i += 1
        elif quote == "'":
            quote = "" if c == "'" else quote
        elif command.startswith("$(", i) and not command.startswith("$((", i) or not quote and command[i:i + 2] in ("<(", ">("):
            end = ends_at(command, i + 2)
            if i >= start:
                out.append((command[:cut], command[i + 2:end]))
            i = end
        elif c == '"':
            quote = "" if quote else c
        elif not quote and c == "'":
            quote = c
        elif not quote and c in ";|&\n":
            cut = i
        i += 1
    return out


def shown(command: str) -> list[str]:
    """The calls of `env` that start nothing, so they print every variable. The steps of a line leave them out."""
    out = []
    for words in commandline.simple_commands(command):
        while words and (commandline.ASSIGNMENT.match(words[0]) or words[0] in commandline.WRAPPERS):
            words = words[1:]
        if words and os.path.basename(words[0]) == "env" and all(w.startswith("-") or commandline.ASSIGNMENT.match(w) for w in words[1:]):
            out.append(" ".join(["env", *words[1:]]))
    return out


# --- a line, a script, a program ----------------------------------------------------------------------------------

def parsed(code: str) -> ast.AST | None:
    try:
        with warnings.catch_warnings():                           # what Python says of odd text is not this hook's answer
            warnings.simplefilter("ignore")
            return ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def text_in(node: ast.AST) -> str | None:
    """The text a piece of code stands for, with an X for each part that is not known, or None when it is no text."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) if isinstance(v, ast.Constant) else "X" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        left = text_in(node.left)
        return None if left is None else left if isinstance(node.op, ast.Mod) else left + (text_in(node.right) or "X")
    return None


def told(node: ast.AST, tree: ast.AST) -> str | None:
    """The same, and for a name the text that the program gives it, when it gives it one time."""
    if isinstance(node, ast.Name):
        given = [n.value for n in ast.walk(tree) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == node.id for t in n.targets)]
        return text_in(given[0]) if len(given) == 1 else None
    return text_in(node)


def path_in(node: ast.AST, tree: ast.AST) -> str | None:
    """The path that a `pathlib` expression stands for (`Path("/a") / "b"`, `Path.home() / "x"`, or a name that is given one
    time), or None when its beginning cannot be read. A later part that cannot be read becomes X."""
    if isinstance(node, ast.Name):
        given = [n.value for n in ast.walk(tree) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == node.id for t in n.targets)]
        return path_in(given[0], tree) if len(given) == 1 and not isinstance(given[0], ast.Name) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = path_in(node.left, tree)
        return None if left is None else os.path.join(left, told(node.right, tree) or "X")
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    if name in ("Path", "PosixPath"):
        parts = [told(a, tree) for a in node.args]
        return os.path.join(*(p or "X" for p in parts)) if parts and parts[0] else None
    if name in ("home", "cwd"):
        return os.path.expanduser("~") if name == "home" else "."
    inside = path_in(f.value, tree) if name in ("expanduser", "resolve", "absolute") and isinstance(f, ast.Attribute) else None
    return os.path.expanduser(inside) if inside and name == "expanduser" else inside


def removed(tree: ast.AST) -> list[str]:
    """The paths that stand as texts where this program deletes with `os`, `shutil` or `pathlib`."""
    through = [path_in(n.func.value, tree) for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("unlink", "rmdir")]
    return [t for t in through if t] + [t for c in called(tree, REMOVES) if isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name)
            and c.func.value.id in ("os", "shutil") and (t := told(c.args[0], tree))]


def put(tree: ast.AST) -> list[str]:
    """The paths where this program writes through a `pathlib` expression, or opens one to write."""
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        method = n.func.attr if isinstance(n.func, ast.Attribute) else ""
        opens = method == "open" or isinstance(n.func, ast.Name) and n.func.id == "open"
        if method in commandline.PATH_METHOD_WRITES:
            out += [path_in(n.func.value, tree)] + [path_in(a, tree) for a in n.args[:1] if method in commandline.PATH_METHOD_TARGETS]
        elif opens:
            through = path_in(n.func.value, tree) if method else None
            rest = n.args if through else n.args[1:]
            mode = rest[0] if rest else next((k.value for k in n.keywords if k.arg == "mode"), None)
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and commandline.WRITE_MODE.search(mode.value):
                out.append(through or (path_in(n.args[0], tree) if n.args else None))
    return [p for p in out if p]


def called(tree: ast.AST, names: set[str], bare: bool = False) -> list[ast.Call]:
    """The calls of one of these functions that hand something over, however the function is reached (`run`,
    `subprocess.run`). With `bare`, a call that hands nothing over by its place counts too."""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (node.args or bare):
            f = node.func
            if (f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else "") in names:
                out.append(node)
    return out


def started(tree: ast.AST) -> list[str]:
    """The command lines that a Python program starts, as far as they stand in it as texts."""
    out = []
    for call in called(tree, STARTS):
        first = call.args[0]
        items = first.elts if isinstance(first, (ast.List, ast.Tuple)) else call.args if text_in(first) and len(call.args) > 1 else None
        if items is not None:
            out.append(" ".join(shlex.quote(text_in(i) or "X") for i in items))
        elif told(first, tree):
            out.append(told(first, tree))
    return out


def changes(tree: ast.AST, bases: list[str], connections: list[str], opened: str | None = None) -> bool:
    """Whether this program hands a statement that writes to a database it names, by its name or by a connection's. With
    `opened`, its code behind the PGOPTIONS it starts with, any statement counts that is not on a read only connection."""
    known = {n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else n.name for n in ast.walk(tree)
             if isinstance(n, (ast.Name, ast.Attribute, ast.alias))}
    if not known & set(connections) and not any(
            isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 500 and no_way_back.database(n.value) in bases
            for n in ast.walk(tree)):
        return False
    handed = called(tree, EXECUTES)
    if opened is not None:                                        # a connection that is handed on counts as one that is used
        opens = any((a.id if isinstance(a, ast.Name) else a.attr if isinstance(a, ast.Attribute) else "") in connections
                    or no_way_back.database(told(a, tree) or "") in bases
                    for c in called(tree, {"connect"}, bare=True) for a in [*c.args, *(k.value for k in c.keywords)])
        return (bool(handed) or opens) and (not CODE_READ_ONLY.search(opened) or bool(WRITABLE.search(opened)))
    return any(writing(told(c.args[0], tree) or "") for c in handed)


def imported(tree: ast.AST) -> set[str]:
    """The modules that this program brings in by their names, also through `import_module` and `run_module`."""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            out.add(n.module)
    return out | {t for c in called(tree, {"import_module", "__import__", "run_module"}) if (t := told(c.args[0], tree))}


def in_code(code: str, here: str, acts: list[dict], outer: dict, depth: int) -> dict | None:
    """The first act in a Python program, or None."""
    tree = parsed(code)
    if tree is None:
        return None
    set_here = front(outer)
    brought = imported(tree) if any(texts(a.get("imports")) for a in acts) else set()
    for act in acts:
        if any(m == p or m.startswith(p + ".") for p in texts(act.get("imports")) for m in brought) and not found(act.get("but"), set_here):
            return act
        if (texts(act.get("databases")) or texts(act.get("connections")) and not texts(act.get("opened_to_write"))) and not found(act.get("but"), set_here) and changes(
                tree, texts(act.get("databases")), texts(act.get("connections"))):
            return act
        if texts(act.get("opened_to_write")) and not found(act.get("but"), set_here) and changes(
                tree, texts(act["opened_to_write"]), texts(act.get("connections")), f"{(outer or {}).get('PGOPTIONS', '')}\n{code}"):
            return act
        if texts(act.get("deletes_outside")) and any(
                deletes(["rm", "--", p], here, {}, {}, texts(act["deletes_outside"])) for p in removed(tree)):
            return act
        if texts(act.get("replaces_inside")):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                targets = commandline.code_write_targets("python3", code)
            if replaces(targets + put(tree), here, {}, {}, texts(act["replaces_inside"])):
                return act
    if given := IN_CODE_OPTIONS.findall(code):                    # `env={**os.environ, "PGOPTIONS": "..."}` for what it starts
        outer = {**(outer or {}), "PGOPTIONS": given[-1]}
    return next((h for line in started(tree) if (h := judge(line, here, acts, outer, depth + 1))), None)


def front(names: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in names.items() if k != "PWD") + " "


def judge(command: str, cwd: str, acts: list[dict], outer: dict | None = None, depth: int = 0, start: int = 0) -> dict | None:
    """The first act on this line that belongs to the session, or None. `outer` are the variables that the line
    around this one handed on. What stands in front of `start` is there for its folder and its variables, and the
    substitutions in it have been judged."""
    if depth > MAX_DEPTH or not command.strip():
        return None
    acts = acts if isinstance(acts, Acts) else Acts(acts)
    given, text, fresh = no_way_back.loops(command), "", None
    if "(" in command:
        for before, inside in substituted(commandline.strip_comments(commandline.without_heredoc_bodies(command)), start):
            if hit := judge(f"{before}\n{inside}", cwd, acts, outer, depth + 1, len(before) + 1):
                return hit
    for line in shown(command) if "env" in command else []:
        if hit := next((a for a in acts if found(a.get("commands"), line) and not found(a.get("but"), line)), None):
            return hit
    for cmd, here in commandline.steps(command, cwd):
        names, piped = cmd["names"], text if cmd["piped"] else ""
        words = [commandline.expand(w, names) if "$" in w or w.startswith("~") else w for w in cmd["words"]]
        if only_checked(words):
            text = ""
            continue
        text = cmd["said"] or ""
        line, set_here, harmless = spelled(words, here, names), reaching(cmd, command, outer), None
        for act in acts.for_line(line):
            hit = found(act.get("commands"), line) or (texts(act.get("databases")) and writes_to(cmd, here, piped, texts(act["databases"]))) or (
                texts(act.get("opened_to_write")) and writes_to(cmd, here, piped, texts(act["opened_to_write"]), set_here.get("PGOPTIONS", "")))
            if hit:
                if harmless is None:
                    harmless = front(set_here) + spelled(["_" if re.search(r"\s", w) else w for w in words], here, names)
                if not found(act.get("but"), harmless):
                    return act
            if texts(act.get("deletes_outside")) and deletes(cmd["words"], here, names, given, texts(act["deletes_outside"])):
                return act
            if texts(act.get("replaces_inside")) and replaces(written(cmd, cmd["words"]), here, names, given, texts(act["replaces_inside"])):
                return act
        program = os.path.basename(words[0])
        for more in [shlex.join(w) + (' "$INPUT"' if program == "xargs" else "") for w in behind(words)] + ticked(cmd["words"], command):
            if hit := judge(more, here, acts, set_here, depth + 1):
                return hit
        inner = commandline.inner_line(cmd)
        if not inner and piped and program in SHELLS and all(w.startswith("-") for w in words[1:]):
            inner = piped                                         # `echo '<line>' | bash`
        if program == "claude-ops" and words[1:2] == ["detach"] and "--" in words:
            inner = shlex.join(words[words.index("--") + 1:])     # the command that goes on by itself
        hit = judge(inner, here, acts, set_here, depth + 1) if inner else None
        python = commandline.PYTHON.match(program)
        if hit is None and python:
            codes = [cmd["heredoc"]] if cmd.get("heredoc") else []
            codes += [words[i + 1] for i, w in enumerate(words[:-1]) if w == "-c"]
            hit = next((h for c in codes if (h := in_code(c, here, acts, set_here, depth))), None)
        if hit is None and (python or program in SHELLS | SOURCES or "/" in words[0]):
            if fresh is None:                                     # a file that this same line writes before it starts it
                fresh = dict(commandline.writes(command, cwd, edits=False))
            path = next((p for w in words[:4] if (p := os.path.normpath(os.path.join(here, w))) in fresh), None)
            body = fresh.get(path, "")
            if path is None and (path := script_of(words, here, names)):
                body = read_script(path)
            if body and path:
                shell = is_shell(path, body, program)
                hit = judge(body, here, acts, set_here, depth + 1) if shell else in_code(body, here, acts, set_here, depth)
                if hit and path not in fresh and committed(path):
                    packages = [{k: v for k, v in a.items() if k in ("what", "way", "but", "imports", "trusted_may")} for a in acts if texts(a.get("imports"))]
                    hit = None if shell or not packages else in_code(body, here, packages, set_here, depth)
        if hit:
            return hit
    return None


def check(payload: dict, cfg: dict) -> str | None:
    """Why this call is refused, or None. A call of the session itself is never judged."""
    if not payload.get("agent_id"):
        return None
    # every command of a line asks for these lists again, so they are read here once
    acts = [{k: Texts(texts(v)) if k in LISTS else v for k, v in a.items()} for a in cfg.get("acts") or [] if isinstance(a, dict) and a.get("what")]
    tool = str(payload.get("tool_name") or "")

    def first(among: list[dict]) -> dict | None:
        if tool == "Bash":
            command = str((payload.get("tool_input") or {}).get("command") or "")
            own = {k: os.environ[k] for k in texts(cfg.get("from_session")) if k in os.environ}
            return judge(command, str(payload.get("cwd") or os.getcwd()), among, own)
        path = (payload.get("tool_input") or {}).get(FILE_TOOLS.get(tool, ""))
        if isinstance(path, str) and path:
            where = str(payload.get("cwd") or os.getcwd())
            if hit := next((a for a in among if texts(a.get("replaces_inside")) and replaces([path], where, {}, {}, texts(a["replaces_inside"]))), None):
                return hit
        return next((a for a in among if named(a.get("tools"), tool) and not named(a.get("but_tools"), tool)), None)

    act = first(acts)
    if act and act.get("trusted_may") is True and trusted(payload, cfg):
        act = first([a for a in acts if a.get("trusted_may") is not True])
    if act is None:
        return None
    way = str(act.get("way") or cfg.get("way") or "Stop here and write in your last message what is needed.").strip()
    return f"this {act['what']}, and a helper leaves that to the session that started it. {way}"


@ending.ends
def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    payload = json.load(sys.stdin)
    if not payload.get("agent_id"):
        return 0
    why = check(payload, settings(args))
    if why:
        print(f"Blocked: {why}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
