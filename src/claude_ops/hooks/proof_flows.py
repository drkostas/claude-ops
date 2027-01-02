"""Flows that ask for a proof which is younger than the change (see `claude_ops.hooks.flows`).

    {"flows": {
      "failed-tests": {"function": "claude_ops.hooks.proof_flows:tests_before_commit", "tools": "Bash", "seconds": 1},
      "ungated-tests": {"function": "claude_ops.hooks.proof_flows:ungated_tests", "tools": "Bash", "seconds": 1,
                        "once": 10, "settings": {"red": true, "late": true}},
      "seen-change": {"function": "claude_ops.hooks.proof_flows:picture_after_edit", "tools": "Bash|",
                      "events": ["PreToolUse", "Stop"], "seconds": 2}}}

- `tests_before_commit`: at a `git commit`, the last run of tests after the last edit in that repository failed.
  A line that is gated by its own tests passes: each commit on it happens only when the tests in front of it pass.
- `ungated_tests`: the last run of tests failed in that same sense, and the line of the `git commit` runs tests whose
  result does not decide the commit (a pipe, `;`, `||`, `&`), or runs them only after it. A line with no run of tests
  passes. Setting `red`: false judges the form alone, whatever the last run was, to count how often it occurs.
  Setting `late`: false passes a line whose only runs of tests stand behind the commit. The `tag` of a hold is `front`
  (a run in front of the commit does not decide it) or `behind` (the only runs stand behind it).
- `picture_after_edit`: a file that changes what can be seen was edited, and no picture was taken and opened after
  that. At a `git commit`, unless it is certain that the commit does not take the file, and at the end of a turn for the edits of that turn. A file of tests is
  nothing that can be seen. Setting `visual`: the file endings.
- `moments`: a plain function for another program that runs at the end of a turn. It answers when the words say done
  and the proof that fits the kind of the changed files is missing.

Each reads the conversation file from its end, at most `READ_BYTES` of it.
"""
from __future__ import annotations

import datetime
import json
import os
import re

from claude_ops import transcript
from claude_ops.hooks import commandline, flows

READ_BYTES = 8_000_000
VISUAL = (".tsx", ".jsx", ".css", ".html", ".svelte")
PICTURE = (".png", ".jpg", ".jpeg", ".gif", ".webp")
PROSE = (".md", ".txt", ".rst", ".log", ".jsonl")
SCRATCH = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/", "/dev/")
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
REQUEST_TOOL = re.compile(r"WebFetch|mcp__.*(?:browser_navigate|__navigate|web.?fetch|read_site)")
QUERY_TOOL = re.compile(r"mcp__.*(?:execute_sql|run_sql|__query)")
TAKE_TOOL = re.compile(r"mcp__.*(?:screenshot|__computer|browser_batch)")
TAKE_COMMAND = re.compile(r"screenshot|screencap")
RUNNERS = {"pytest", "py.test", "jest", "vitest", "tox", "nox", "phpunit", "rspec"}
#: programs that run another command in a container, on another machine or under a measurement
CARRIERS = {"docker", "podman", "docker-compose", "kubectl", "ssh", "coverage"}
#: a target or a script of a project that may run its tests, and not one that only prepares something for them
CHECKS = re.compile(r"(?:check|verify|ci|tests?)(?:$|:|[_-](?!(?:data|deps|env|fixtures?|image|setup|utils?)$))")
TARGETS = {"make", "just", "task"}
PACKAGERS = {"npm", "yarn", "pnpm", "bun"}
#: their options whose value is the next word
TARGET_VALUES = {"-C", "-f", "-d", "--directory", "--file", "--dir", "--prefix", "--cwd", "-w", "--workspace", "-F", "--filter"}
SCRIPT = re.compile(r"(?:^|[\w-])(?:run_tests?|_test)\.(?:sh|py)$|^test_[\w-]+\.(?:sh|py)$")
FAILED = re.compile(r"\b[1-9]\d* (?:failed|errors?)\b|^FAILED\b|^--- FAIL\b|^FAIL\b|test result: FAILED", re.M)
COUNTED = re.compile(r"\b\d+ (?:passed|passing)\b|^Ran \d+ tests?\b|^Tests:\s+\d+|^ok\s+\S+|test result: ok", re.M)
#: the closing line of a run, also when it is read later from a file
SUMMARY = re.compile(r"^(?:=+ )?\d+ (?:passed|failed|errors?)\b[^\n]*\bin [\d.]+ ?s|^Ran \d+ tests? in |^Tests:\s+\d+", re.M)
#: the words in front of a command that shape the line, and those of them that open something which is closed again
KEYWORDS = {"!", "{", "}", "if", "then", "elif", "else", "fi", "while", "until", "for", "select", "do", "done", "case",
            "esac"}
BLOCK_OPENS, BLOCK_CLOSES = {"{", "if", "for", "while", "until", "case", "select"}, {"}", "fi", "done", "esac"}
#: programs of which a line can be sure enough that they succeed. Of any other, nothing is known
SUCCEEDS = {"echo", "printf", "true", ":", "cd", "pwd", "tail", "head", "cat", "tee", "date", "sleep", "ls", "wc",
            "sort", "mkdir", "cp", "rm", "git", "set", "export", "local"}
#: a word that is one variable, and one that is the status of a command of a pipe
VARIABLE_WORD = re.compile(r"\$\{?([A-Za-z_]\w*)(?::-\d+)?\}?")
PIPE_WORD = re.compile(r"\$\{?(PIPESTATUS|pipestatus)(?:\[(\d+)\])?\}?")
#: programs that write no variable of the shell, whatever words they are given
READS = (SUCCEEDS - {"export", "local", "set"}) | {"[", "[[", "test", "exit", "return"}
NAME = re.compile(r"[A-Za-z_]\w*")
#: words with which a runner or `make` only tells of itself or of its tests, and programs that only look for a runner
NO_RUN_WORDS = {"--help", "-h", "-V", "--version", "--collect-only", "--co"}
NO_RUN_MAKE = {"-n", "--dry-run", "--just-print", "--recon", "-q", "--question"}
LOOKS = {"which", "type", "whereis", "ls", "find", "cat", "grep", "pip", "pip3", "install", "-c"}
#: a line that defines a function, whose body runs where it is called and not where it stands
DEFINES = re.compile(r"[\w-]+[ \t]*\([ \t]*\)\s*[{(]|(?:^|[;&|\n])[ \t]*function[ \t]+[\w-]+")
NOT_RUN = re.compile(r"hook error|^Blocked:|doesn't want to proceed|Permission to use")
TEST_FILE = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_[^/]+$|_test\.\w+$|\.(?:test|spec)\.\w+$")


def _targets(words: list[str]) -> list[str]:
    """The targets that a `make` builds, or the one script that an `npm run` starts."""
    args = words[1:words.index("--")] if "--" in words else words[1:]
    name = os.path.basename(words[0])
    values = TARGET_VALUES - {"-w"} if name in ("make", "pnpm") else TARGET_VALUES    # a plain switch there
    plain = [w for before, w in zip(["", *args], args) if not w.startswith("-") and before not in values]
    if name in TARGETS:
        return plain
    if name not in PACKAGERS:
        return []
    if plain[:1] == ["workspace"]:
        plain = plain[2:]
    if plain[:1] == ["exec"] or plain[:1] in (["turbo"], ["nx"]):
        return plain                          # another runner, so any of its words can be the target
    if plain[:1] in (["run"], ["run-script"]):
        return plain[1:2]
    return [w for w in plain[:1] if w != "ci" or name == "yarn"]     # `npm ci` installs the packages


def _may_test(words: list[str]) -> bool:
    """Whether a command that `_is_test` does not know can be a run of tests all the same: one in a container or on
    another machine, or a target that checks the whole project."""
    name = os.path.basename(words[0])
    if name in CARRIERS or (commandline.module_run(words) or ("",))[0] == "coverage":
        return any(os.path.basename(w) in RUNNERS | {"unittest"} or SCRIPT.search(os.path.basename(w))
                   for text in words[1:] for w in text.split())
    return any(CHECKS.match(w) for w in _targets(words))


def _is_test(words: list[str]) -> bool:
    if {"--version", "--collect-only", "--co"} & set(words):
        return False
    module = commandline.module_run(words)
    if module:
        return module[0] in ("pytest", "unittest")
    if not words:
        return False
    name = os.path.basename(words[0])
    if commandline.PYTHON.match(name):
        script = next((w for before, w in zip(words, words[1:]) if not w.startswith("-") and before not in ("-W", "-X")), "")
        return "-c" not in words and bool(SCRIPT.search(os.path.basename(script)))
    if name in ("bash", "sh", "zsh", "npx", "bunx"):
        return _is_test(words[1:])
    if name in ("uv", "poetry", "pdm") and words[1:2] == ["run"]:
        return _is_test(words[2:])
    if "--" in words and name not in ("git", "npm", "yarn", "pnpm"):
        return _is_test(commandline.unwrap(words[words.index("--") + 1:]))
    if name in ("npm", "yarn", "pnpm", "bun", "go", "cargo", "make"):
        return any(w == "test" or w.startswith("test:") for w in words[1:3])
    return name in RUNNERS or bool(SCRIPT.search(name))


def _closings(output: str) -> list[bool]:
    """For each closing line of a run in the output, whether it tells of a failure."""
    found = list(SUMMARY.finditer(output))
    failed = []
    for at, match in enumerate(found):
        text = output[match.start():found[at + 1].start() if at + 1 < len(found) else len(output)]
        # unittest gives its verdict below this line
        failed.append(bool(FAILED.search(text if text.startswith("Ran ") else text.split("\n", 1)[0])))
    return failed


def _verdict(output: str) -> tuple[bool, bool]:
    """(whether the output tells of a failure, whether it counts the tests). The closing lines of the runs, when there
    are any, are judged alone: other programs on the line write of errors too."""
    closings = _closings(output)
    if closings:
        return any(closings), True
    return bool(FAILED.search(output)), bool(COUNTED.search(output))


def _written(cmd: dict, here: str) -> list[str]:
    """The files one step of a line writes: redirections, `tee`, an edit in place and a script given with it."""
    words = cmd["words"]
    program = os.path.basename(words[0])
    targets = list(cmd["writes"])
    if program == "tee":
        targets += [w for w in words[1:] if not w.startswith("-")]
    edit = commandline.in_place(words)
    if edit is not None:
        targets += edit[1]
    targets = [commandline.expand(t, cmd.get("names")) for t in targets if t not in commandline.NOT_FILES]
    if commandline.SCRIPT_PROGRAM.match(program):
        code = [cmd["heredoc"]] if cmd.get("heredoc") else []
        code += [words[i + 1] for i, w in enumerate(words[:-1]) if w in commandline.SCRIPT_FLAGS]
        targets += [t for c in code for t in commandline.code_write_targets(program, c)]
    return [os.path.normpath(os.path.join(here, t)) for t in targets]


def _bash(command: str, cwd: str, output: str, error: bool, root: str | None = None):
    """The events of one shell call that ran, in the order of its steps. The value of a `test` is (whether it passed, or
    None when nobody can tell, its folder or None, whether it counted its tests). `root`: the repository that is asked
    about, where a failure counts in whichever of its folders it was."""
    found = []
    failed, counted = _verdict(output)
    closings = _closings(output)
    steps = [(cmd, here, [("edit", p) for p in _written(cmd, here)]) for cmd, here in commandline.steps(command, cwd)]
    runs = [at for at, (cmd, _here, _edits) in enumerate(steps) if _is_test(cmd["words"])]
    # with a count of passed tests and no failure, the error is that of another command on the line
    passed = (not failed and (not error or counted)) if error or failed or counted else None
    each = [passed] * len(runs)
    folders = {steps[at][1] for at in runs}
    if len(runs) > 1 and len(closings) == len(runs):
        each = [not c for c in closings]
    elif len(folders) > 1 and not (passed is False and root and all(_inside(f, root) for f in folders)) or runs and any(_counts(p) for s in steps[runs[0]:runs[-1]] for _, p in s[2]):
        each = [None] * len(runs)                # one answer for runs of different files or folders tells of none of them
    told = bool(runs)
    for at, (cmd, here, edits) in enumerate(steps):
        found += edits
        name = os.path.basename(cmd["words"][0])
        if at in runs:
            found.append(("test", (each[runs.index(at)], here, counted or failed)))
        elif not told and _may_test(cmd["words"]):
            found.append(("test", (False, None, True) if failed else (True if closings else None, here, bool(closings))))
            told = True
        if not error and name in ("curl", "wget", "http", "https", "xh"):
            found.append(("request", None))
        if not error and name in ("psql", "mysql", "sqlite3"):
            found.append(("query", None))
    if not told and closings:
        found.append(("test", (not failed, None, True)))
    if not error and TAKE_COMMAND.search(command):
        found.append(("take", None))
    return found


def _events(name: str, tool_input: dict, cwd: str, result: dict, root: str | None = None):
    content = result.get("content")
    blocks = content if isinstance(content, list) else []
    output = content if isinstance(content, str) else "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))
    error = bool(result.get("is_error"))
    if error and NOT_RUN.search(output[:600]):
        return []
    if name == "Bash":
        command = str(tool_input.get("command", ""))
        # after what the line did, so that a line that edits a script and runs it reads in that order
        ran = [] if error else [("ran", [cmd["words"] for cmd, _here in commandline.steps(command, cwd)])]
        return _bash(command, cwd, output, error, root) + ran
    if error:
        return []
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if name in EDIT_TOOLS:
        return [("edit", path)]
    if name == "Read":
        if path.lower().endswith(PICTURE):
            return [("open", path)]
        return [("test", (not _verdict(output)[0], None, True))] if SUMMARY.search(output) else []
    found = [("request", None)] if REQUEST_TOOL.fullmatch(name) else []
    if QUERY_TOOL.fullmatch(name):
        found.append(("query", None))
    if TAKE_TOOL.fullmatch(name):
        image = any(isinstance(b, dict) and b.get("type") == "image" for b in blocks)
        # a tool that answers with the picture has shown it to the session already
        found += [("take", None)] + ([("shown", None)] if image else [])
    return found


def _when(stamp) -> float:
    if isinstance(stamp, datetime.datetime):
        return stamp.timestamp()
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _lines(path: str, count: int | None):
    """Newest first. With `count`, the file as it was when it had that many lines."""
    if count is None:
        yield from transcript.lines_from_end(path, limit=READ_BYTES)
        return
    kept, size = [], 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for number, line in enumerate(f, 1):
            if number > count:
                break
            kept.append(line)
            size += len(line)
            while size > READ_BYTES:
                size -= len(kept.pop(0))
    yield from reversed(kept)


def history(path: str, count: int | None = None, root: str | None = None):
    """(kind, time, value, id) for what happened in a conversation, newest first. The kinds: `edit`, `test`, `request`,
    `query`, `take`, `open`, `shown`, `text` (words of the session) and `person` (the person wrote). `root` is for `_bash`."""
    results: dict[str, dict] = {}
    for line in _lines(os.path.expanduser(path), count):
        try:
            record = json.loads(line)
            content = record["message"]["content"]
            role = record["type"]
        except (ValueError, KeyError, TypeError):
            continue
        at = _when(record.get("timestamp"))
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if role == "user":
            answers = [b for b in blocks if b.get("type") == "tool_result"]
            results.update((b.get("tool_use_id"), b) for b in answers)
            said = content if isinstance(content, str) else "".join(str(b.get("text", "")) for b in blocks)
            if not answers and not record.get("isMeta") and not said.startswith("<task-notification"):
                yield "person", at, None, record.get("uuid")
            continue
        for block in reversed(blocks):
            if block.get("type") == "text":
                yield "text", at, block.get("text", ""), record.get("uuid")
            if block.get("type") != "tool_use" or block.get("id") not in results:
                continue  # a call without a result has not run yet
            found = _events(str(block.get("name")), block.get("input") or {}, str(record.get("cwd") or "/"),
                            results.pop(block["id"]), root)
            for kind, value in reversed(found):
                yield kind, at, value, block["id"]


def _counts(path: str) -> bool:
    return bool(path) and not path.startswith(SCRATCH) and not path.lower().endswith(PROSE) and "/memory/" not in path


def _root(folder: str) -> str | None:
    folder = os.path.normpath(folder)
    while folder != os.path.dirname(folder):
        if os.path.exists(os.path.join(folder, ".git")):
            return folder
        folder = os.path.dirname(folder)
    return None


def _commit_root(call: flows.Call) -> tuple[bool, str | None]:
    """(whether the line commits, the top folder it commits in when that can be told without starting git)."""
    if "commit" not in call.command:
        return False, None
    for inv in commandline.git_invocations(call.command, call.cwd):
        if commandline.commit_plan(inv) is not None:
            return True, _root(inv["dir"])
    return False, None


def _inside(path: str, root: str | None) -> bool:
    return root is None or path == root or path.startswith(root + os.sep)


def _readable(call: flows.Call) -> str | None:
    # a helper's call names the conversation of the session that started it, which does not hold the helper's work
    if call.payload.get("agent_id"):
        return None
    return call.payload.get("transcript_path") or call.payload.get("past_transcript")  # the second is a replayed call


def _last_run(call: flows.Call, path: str, root: str | None) -> bool | None:
    """Whether the last run of tests after the last edit failed. None when nobody can tell."""
    green, elsewhere = None, False               # the call whose run passed, and a red run from nobody knows where
    for kind, _at, value, ident in history(path, call.payload.get("transcript_lines"), root):
        if green is not None and ident != green:
            return False
        if kind == "edit" and _counts(value) and _inside(value, root):
            return None if elsewhere else False
        if kind != "test":
            continue
        passed, folder, _counted = value
        if folder is not None and not _inside(folder, root):
            continue
        if passed is None:
            return None
        if passed and elsewhere:
            return None
        if passed:
            green = ident                        # another run of the same call may have failed
        elif folder is None:
            elsewhere = True
        else:
            return True
    return False if green is not None else None


def tests_before_commit(call: flows.Call):
    commits, root = _commit_root(call)
    path = _readable(call)
    if not commits or not path:
        return None
    for cmd, _here in call.steps():
        if _is_test(cmd["words"]) and cmd["after"] == "&&":
            return flows.Pass()  # the line runs the tests itself and commits only when they pass
    red = _last_run(call, path, root)
    if red:
        if _gated(call):
            return flows.Pass()
        return flows.Hold("The last run of tests after the last edit failed. Repair it and run the tests again, "
                          "then commit.")
    return None if red is None else flows.Pass()


# --- tests that do not decide the commit ---------------------------------------------------------------------------

def _tokens_of(cmds: list[dict]) -> list[tuple]:
    """The commands of a line as a flat row of (kind, value): `word` a keyword or a subshell bracket, `run` a command
    with its place, `op` what follows."""
    out, open_, frames = [], [], []
    for cmd in cmds:  # the brackets of `(( ))` are no subshell
        frames.append((frames[-1] if frames else ()) if cmd.get("compared") else cmd["frames"])
    for at, cmd in enumerate(cmds):
        words, front = list(cmd["words"]), []
        while words and words[0] in KEYWORDS:
            front.append(words.pop(0))
            if front[-1] in ("for", "select", "case"):
                words = []                               # the head of the loop or the `case` runs nothing
        new = [f for f in frames[at] if f not in open_]
        inside = False                                   # whether the subshell holds the whole of what the words open
        if new and front[:1] and front[0] in BLOCK_OPENS:
            span = [w for c, f in zip(cmds[at:], frames[at:]) if new[0] in f for w in c["words"][:2]]
            inside = sum(w in BLOCK_OPENS for w in span) <= sum(w in BLOCK_CLOSES for w in span)
        keywords = [("word", w) for w in front]
        brackets = [("word", "(")] * len(new)
        out += brackets + keywords if inside else keywords + brackets
        open_ += new
        if words and commandline.SUBSTITUTED.match(words[0]) and new:
            words = words[1:]
        if words:
            out.append(("run", (at, words, bool(cmd.get("compared")))))
        following = frames[at + 1] if at + 1 < len(cmds) else ()
        while open_ and open_[-1] not in following:
            open_.pop()
            out.append(("word", ")"))
        if cmd["after"]:
            out.append(("op", cmd["after"]))
    return out


def _tree(tokens: list[tuple], at: int, ends: set) -> tuple[list, int]:
    """(the list of commands up to one of the words `ends`, the place of that word). A list is [(and-or, separator)],
    an and-or [(operator, pipeline)], a pipeline (negated, [node])."""
    found, andor, units, negated, joined = [], [], [], False, ""

    def word(i: int) -> str:
        return tokens[i][1] if i < len(tokens) and tokens[i][0] == "word" else ""

    def close_pipeline() -> None:
        nonlocal units, negated
        if units:
            andor.append((joined, (negated, units)))
        units, negated = [], False

    while at < len(tokens) and word(at) not in ends:
        kind, value = tokens[at]
        node = None
        if kind == "op":
            if value != "|":
                close_pipeline()
                if value in ("&&", "||"):
                    joined = value
                else:
                    if andor:
                        found.append((andor, value))
                    andor, joined = [], ""
        elif kind == "run":
            node = ("run", value)
        elif value == "!":
            negated = not negated
        elif value in ("(", "{"):
            body, at = _tree(tokens, at + 1, {")" if value == "(" else "}"})
            node = ("sub" if value == "(" else "group", body)
        elif value == "if":
            clauses, otherwise = [], None
            while word(at) in ("if", "elif"):
                condition, at = _tree(tokens, at + 1, {"then"})
                body, at = _tree(tokens, at + 1, {"elif", "else", "fi"})
                clauses.append((condition, body))
            if word(at) == "else":
                otherwise, at = _tree(tokens, at + 1, {"fi"})
            node = ("if", clauses, otherwise)
        elif value in ("while", "until"):
            condition, at = _tree(tokens, at + 1, {"do"})
            body, at = _tree(tokens, at + 1, {"done"})
            node = ("while", condition, body)
        elif value in ("for", "select", "case"):
            body, at = _tree(tokens, at + 1, {"esac" if value == "case" else "done"})
            node = ("maybe", body)
        if node:
            units.append(node)
        at += 1
    close_pipeline()
    if andor:
        found.append((andor, ""))
    return found, at


class _Failing:
    """A line walked as the shell walks it, with every run of tests on it failing. A status is True (success), False
    or None when nobody can tell. `reached` gets the commits that happen for certain all the same."""

    def __init__(self, runs: set, commits: set, unknown: set):
        self.runs, self.commits, self.unknown, self.reached = runs, commits, unknown, set()
        self.status, self.pipe, self.names = True, [True], {}
        self.errexit = self.pipefail = False
        self.stopped = False                             # None when the line may have ended

    def _scope(self) -> tuple:
        return dict(self.names), self.errexit, self.pipefail, self.stopped

    def child(self, run, sure: bool):
        """`run` in a shell of its own, whose `exit` and variables stay in it."""
        before = self._scope()
        status = run(sure)
        maybe = self.stopped is None and before[3] is False
        self.names, self.errexit, self.pipefail, self.stopped = before
        return None if maybe else status

    def list_(self, items: list, sure: bool):
        for andor, separator in items:
            if self.stopped is True:
                break
            if separator == "&":
                self.child(lambda s, a=andor: self.andor(a, s), sure)
                self.status = True
            else:
                self.andor(andor, sure)
        return self.status

    def andor(self, andor: list, sure: bool):
        status, last = None, False
        for n, (joined, pipeline) in enumerate(andor):
            if self.stopped is True:
                break
            need = joined == "&&"
            if joined and status is (not need):
                last = False
                continue
            certain = not joined or status is need
            got = self.pipeline(pipeline, sure and certain)
            status = got if certain or got is (not need) else None
            self.status = status
            last = n == len(andor) - 1 and not pipeline[0]
        if self.errexit and last and status is not True and self.stopped is False:
            self.stopped = True if sure and status is False else None
        return status

    def pipeline(self, pipeline: tuple, sure: bool):
        negated, units = pipeline
        if len(units) == 1:
            statuses = [self.node(units[0], sure)]
            status = statuses[0]
        else:
            statuses = [self.child(lambda s, u=u: self.node(u, s), sure) for u in units]
            status = statuses[-1]
            if self.pipefail:
                status = False if False in statuses else None if None in statuses else True
        self.pipe = statuses
        if negated and status is not None:
            status = not status
        self.status = status
        return status

    def node(self, node: tuple, sure: bool):
        sure = sure and self.stopped is False
        kind = node[0]
        if kind == "run":
            return self.command(*node[1], sure)
        if kind == "group":
            return self.list_(node[1], sure)
        if kind == "sub":
            return self.child(lambda s: self.list_(node[1], s), sure)
        if kind == "maybe":
            return self.list_(node[1], False)
        if kind == "while":
            if self.tests(node[1]):                      # it goes on only with what the tests say
                self.stopped = self.stopped or None
            self.list_(node[1], False)
            self.list_(node[2], False)
            return None
        _, clauses, otherwise = node
        unknown = False
        for condition, body in clauses:
            errexit, self.errexit = self.errexit, False
            met = self.list_(condition, sure and not unknown)
            self.errexit = errexit
            if met is True:
                status = self.list_(body, sure and not unknown)
                return None if unknown else status
            if met is None:
                self.list_(body, False)
                unknown = True
        if otherwise is not None:
            status = self.list_(otherwise, sure and not unknown)
            return None if unknown else status
        self.status = None if unknown else True
        return self.status

    def tests(self, items: list) -> bool:
        return any(unit[0] == "run" and unit[1][0] in self.runs
                   for andor, _ in items for _, (_, units) in andor for unit in units)

    def value(self, word: str):
        """Whether the status that a word stands for is success."""
        if word in ("$?", "${?}"):
            return self.status
        piped = PIPE_WORD.fullmatch(word)
        if piped:
            at = int(piped.group(2) or 0) - (piped.group(1) == "pipestatus" and piped.group(2) is not None)
            return self.pipe[at] if 0 <= at < len(self.pipe) else None
        named = VARIABLE_WORD.fullmatch(word)
        if named:
            return None if named.group(1) in self.unknown else self.names.get(named.group(1))
        return word == "0" if word.isdigit() else None

    def compare(self, words: list[str]):
        args = words[1:] if words[0] == "test" else words[1:-1]
        negated = args[:1] == ["!"]
        args = args[negated:]
        if len(args) != 3:
            return None
        left, op, right = args
        if left.isdigit() and op in ("=", "==", "!=", "-eq", "-ne"):
            left, right = right, left
        ok = self.value(left) if left.startswith("$") else None
        same = {("=", "0"), ("==", "0"), ("-eq", "0"), ("-lt", "1"), ("-le", "0")}
        other = {("!=", "0"), ("-ne", "0"), ("-gt", "0"), ("-ge", "1")}
        if ok is None or (op, right) not in same | other:
            return None
        return ok ^ ((op, right) in other) ^ negated

    def command(self, at: int, words: list[str], compared: bool, sure: bool):
        if compared:  # `(( ))`, `$(( ))` or an array
            return True if words[0].endswith("=") else None
        assigned = commandline.assignments(words, {})
        if assigned is not None:
            pairs = [w.split("=", 1) for w in words if "=" in w]
            for name, value in pairs:
                got = self.value(value)
                # a write that may not happen leaves the variable known only when both values agree
                self.names[name] = got if sure or self.names.get(name) is got else None
            return True
        if words[0] == "exec" and words[1:]:             # the shell ends with that program
            self.stopped = True if sure else None
            return None
        words = commandline.unwrap(words)
        if not words:
            return True
        name = os.path.basename(words[0])
        if at in self.runs:
            return False
        if at in self.commits:
            if sure:
                self.reached.add(at)
            return True
        if name in ("exit", "return"):
            status = self.value(words[1]) if words[1:] else self.status
            self.stopped = True if sure else None
            return status
        if name in ("source", ".") and words[-1].endswith("activate"):
            return True                                  # of a virtual environment, which leaves the line as it is
        if name in ("source", ".", "eval") or name == "trap" and {"ERR", "DEBUG"} & set(words):
            self.stopped = self.stopped or None          # what it does to the line cannot be told
            return None
        if name == "set":
            for flag, value in zip(words[1:], [*words[2:], ""]):
                if flag[:1] in ("-", "+") and flag[:2] != "--":
                    on = flag[0] == "-"
                    if "e" in flag[1:] or flag.endswith("o") and value == "errexit":
                        self.errexit = on
                    if flag.endswith("o") and value == "pipefail":
                        self.pipefail = on
            return True
        if name == "false":
            return False
        if name in ("[", "[[", "test"):
            return self.compare(words)
        if name == "git" and "--quiet" in words:
            return None
        return True if name in SUCCEEDS else None


def _commits_anyway(cmds: list[dict], runs: list[int], commits: list[int]) -> bool:
    """Whether a commit that follows a run of tests happens also when the tests fail."""
    line = _Failing(set(runs), set(commits), _written_names(cmds))
    line.list_(_tree(_tokens_of(cmds), 0, set())[0], True)
    return any(next((c for c in commits if c > at), None) in line.reached for at in runs)


#: tests that an empty value can pass. bash fills PIPESTATUS and zsh fills pipestatus, and the other name is empty
NOT_EMPTY = re.compile(r"\s-(?:eq|ne|lt|le|gt|ge)\s|!=|(?:\[|\btest)\s+!|\bexit\s+[\"']?\$")


class _Gate(_Failing):
    """The same walk for the opposite question: `came` gets every commit that may happen, so whatever can go either way
    does. Nothing is known of a program that mostly succeeds, nor inside a loop or a `case`, where a step may run never
    or twice. `set -e` ends nothing here, because the shell ignores it in places such as `{ ...; } || true`."""

    def __init__(self, runs: set, commits: set, unknown: set):
        super().__init__(runs, commits, unknown)
        self.came: set[int] = set()
        self.loops = 0
        self.ends = False                                # whether a `set -e` may end a subshell early

    def child(self, run, sure: bool):
        status = super().child(run, sure)
        self.pipe = [None]
        return None if status and self.ends else status

    def andor(self, andor: list, sure: bool):
        status = super().andor(andor, sure)
        # when the last pipe did not run, PIPESTATUS still holds the statuses of an earlier one
        if len(andor) > 1:
            alone = all(joined != "||" and len(units) == 1 and units[0][0] in ("run", "sub") and not negated
                        for joined, (negated, units) in andor[:-1])
            chain = alone and andor[-1][0] == "&&"       # there the earlier one failed
            self.pipe = [False if chain and s is False else None for s in self.pipe]
        return status

    def pipeline(self, pipeline: tuple, sure: bool):
        status = super().pipeline(pipeline, sure)
        if len(pipeline[1]) == 1 and pipeline[1][0][0] not in ("run", "sub"):
            self.pipe = [None]                           # the shell keeps what the last pipe inside gave
        return status

    def node(self, node: tuple, sure: bool):
        if node[0] not in ("maybe", "while"):
            return super().node(node, sure)
        self.loops += 1
        super().node(node, sure)
        self.loops -= 1
        return None

    def value(self, word: str):
        return None if self.loops else super().value(word)

    def command(self, at: int, words: list[str], compared: bool, sure: bool):
        if at in self.commits:
            self.came.add(at)
        plain = commandline.unwrap(words)
        name = os.path.basename(plain[0]) if plain else ""
        if name == "return" or name == "exit" and words[0] != "exit":
            self.stopped = self.stopped or None          # outside a function, or behind `timeout`, the line goes on
            return None
        before = self.pipefail
        status = super().command(at, words, compared, sure)
        if not sure:                                     # an option that is set only perhaps is not relied on
            self.pipefail = before and self.pipefail
        if self.errexit:
            self.errexit, self.ends = False, True
        if self.loops or status and name not in ("", "true", ":", "[", "[[", "test"):
            return None
        return status


def _gated(call: flows.Call) -> bool:
    """Whether each commit of the line has a run of tests in front of it in its repository, and none of them can happen
    when one such run fails."""
    if DEFINES.search(commandline.without_quoted(commandline.without_heredoc_bodies(call.command))):
        return False
    if re.search("pipestatus", call.command, re.I) and NOT_EMPTY.search(call.command):
        return False
    commits, runs = {}, {}
    for cmd, here in call.steps():
        words = cmd["words"]
        inv = commandline.parse_git(words[1:], here, cmd.get("names")) if os.path.basename(words[0]) == "git" else None
        if inv and commandline.commit_plan(inv) is not None:
            commits[cmd["at"]] = _root(inv["dir"]) or inv["dir"]
        elif _is_test(words) and _runs_tests(words):
            runs[cmd["at"]] = here
    cmds = commandline.parse(call.command)
    for at, cmd in enumerate(cmds):
        text = " ".join([*cmd["words"], cmd["heredoc"] or "", *cmd.get("inside", [])])
        if at not in commits and re.search(r"\bgit\b", text) and re.search(r"\bcommit\b", text):
            return False                                 # a commit that another program makes is not walked
        front = cmd["words"][:next((n for n, w in enumerate(cmd["words"]) if w not in KEYWORDS), None)]
        if "!" in front and set(cmd["frames"]) - set(cmds[at - 1]["frames"] if at else ()):
            return False                                 # whether the `!` stands in or before the bracket is not told
    tree, unknown = _tree(_tokens_of(cmds), 0, set())[0], _written_names(cmds)

    def came(failing: set) -> set[int]:
        line = _Gate(failing, set(commits), unknown)
        line.list_(tree, True)
        return line.came

    # a commit that the walk does not find even when nothing is known is one it cannot judge
    fronts = {c: [r for r, here in runs.items() if r < c and _inside(here, root)] for c, root in commits.items()}
    if not all(fronts.values()) or came(set()) != set(commits):
        return False
    found = {r: came({r}) for r in {r for front in fronts.values() for r in front}}
    return not any(c in found[r] for c, front in fronts.items() for r in front)


def _runs_tests(words: list[str]) -> bool:
    # a program that prints text has the names of runners in its patterns, and runs none of them
    name = os.path.basename(words[0])
    if name in commandline.PRINTS_ITS_FILES | {"echo", "printf"} or NO_RUN_WORDS & set(words):
        return False
    if name in TARGETS and NO_RUN_MAKE & set(words):
        return False
    if name in CARRIERS and LOOKS & {os.path.basename(w) for w in words[1:]}:
        return False
    return _is_test(words) or _may_test(words)


def _written_names(cmds: list[dict]) -> set[str]:
    """The variables that the line writes in a way the walk does not follow (arithmetic, `+=`, `let`, `read`, the
    output of a command). What such a variable holds is never known."""
    found: set[str] = set()
    for cmd in cmds:
        words = list(cmd["words"])
        while words and words[0] in KEYWORDS - {"for", "select"}:
            words.pop(0)
        if not words:
            continue
        output = commandline.SUBSTITUTED.match(words[0])
        if output:                                       # `name=$(...)`
            found.add(output.group(1))
        if not cmd.get("compared"):
            if commandline.assignments(words, {}) is not None:
                for name, value in (w.split("=", 1) for w in words if "=" in w):
                    if not (value.isdigit() or value in ("$?", "${?}") or PIPE_WORD.fullmatch(value)
                            or VARIABLE_WORD.fullmatch(value)):
                        found.add(name)
                continue
            plain = commandline.unwrap(words)
            if plain and os.path.basename(plain[0]) in READS and plain[:2] != ["printf", "-v"]:
                continue
        found.update(n for w in words for n in NAME.findall(w))
    return found


def ungated_tests(call: flows.Call):
    if "commit" not in call.command:
        return None
    commits, runs = [], []
    for cmd, here in call.steps():
        words = cmd["words"]
        if os.path.basename(words[0]) == "git":
            inv = commandline.parse_git(words[1:], here, cmd.get("names"))
            if inv and commandline.commit_plan(inv) is not None:
                commits.append(cmd["at"])
        elif _runs_tests(words):
            runs.append(cmd["at"])
    if not commits or not runs:
        return None
    if DEFINES.search(commandline.without_quoted(commandline.without_heredoc_bodies(call.command))):
        return flows.Pass()                          # where the tests of a function run cannot be told
    loose = _commits_anyway(commandline.parse(call.command), runs, commits)
    late = min(runs) > max(commits)
    if not (loose or late and call.settings.get("late", True)):
        return flows.Pass()
    if call.settings.get("red", True):
        path = _readable(call)
        if not path:
            return None
        root = _commit_root(call)[1]
        if root is None:
            raise OSError("the repository of the commit cannot be read")
        red = _last_run(call, path, root)
        if not red:
            return None if red is None else flows.Pass()
    if loose:
        return flows.Hold("This line commits whatever its tests say, so run the tests without the pipe and join them "
                          "to the commit with &&.", tag="front")
    return flows.Hold("This line runs its tests only after the commit, so put the tests in front of the commit and "
                      "join them with &&.", tag="behind")


#: programs that cannot change what is staged, and the subcommands of git that only read it
NO_STAGING = {"echo", "printf", "true", ":", "pwd", "ls", "grep", "cat", "head", "tail", "wc", "date", "sleep"}
GIT_LOOKS = {"status", "log", "diff", "show"}
#: the options of a `git commit` that take nothing else into it: long ones, and the letters of short ones
COMMIT_LONG = {"--message", "--file", "--all", "--include", "--only", "--quiet", "--verbose", "--signoff", "--no-verify",
               "--allow-empty", "--no-edit", "--author", "--date", "--no-gpg-sign"}
COMMIT_SHORT = set("amFioqvsn")
#: what makes a path more than the one name it spells
NOT_LITERAL = re.compile(r"[*?\[\]{}~]|^:")


def _plain_commit(args: list[str], plan: dict) -> bool:
    words = args[:args.index("--")] if "--" in args else args
    message = False                               # whether this word is the value of the option before it
    for word in words:
        if message:
            message = False
        elif word.startswith("--"):
            name, joined, _ = word.partition("=")
            if name not in COMMIT_LONG:
                return False
            message = not joined and name in ("--message", "--file", "--author", "--date")
        elif word.startswith("-"):
            for at, letter in enumerate(word[1:], 1):
                if letter not in COMMIT_SHORT:
                    return False
                if letter in "mF":
                    message = at == len(word) - 1
                    break
    return not any(NOT_LITERAL.search(p) for p in plan["paths"])


def _staging(call: flows.Call) -> list[tuple[dict, dict | None, dict | None]] | None:
    """The `add` and `commit` steps of the line up to its last commit, as (invocation, add plan, commit plan). None when
    a step there is not one whose effect on the commit is known for certain."""
    line = call.command
    if any(x in line for x in ("$", "`", "<(", ">(", "=(", "GIT_")) or DEFINES.search(commandline.without_quoted(line)):
        return None
    written = commandline.parse(line)
    found, last, known = [], 0, True
    for cmd, here in call.steps():
        words = cmd["words"]
        name = os.path.basename(words[0])
        # a wrapper such as `xargs` is not seen in the unwrapped words
        plain = written[cmd["at"]]["words"] == words and set(cmd["writes"]) <= commandline.NOT_FILES
        inv = commandline.parse_git(words[1:], here, cmd.get("names")) if name == "git" else None
        add = commit = None
        if inv and inv["sub"] == "commit":
            commit = commandline.commit_plan(inv)
            plain = plain and not inv["globals"] and (commit is None or _plain_commit(inv["args"], commit))
        elif inv and inv["sub"] == "add":
            add = commandline.add_plan(inv)
            plain = plain and not inv["globals"] and all(
                a == "--" or not (a.startswith("-") or NOT_LITERAL.search(a)) for a in inv["args"])
        elif inv:
            plain = plain and not inv["globals"] and inv["sub"] in GIT_LOOKS
        else:
            plain = plain and (name in NO_STAGING or _is_test(words))
        known = known and plain
        if add or commit:
            found.append((inv, add, commit))
        if commit:
            if not known:
                return None
            last = len(found)
    return found[:last] if last else None


def _carried(call: flows.Call) -> set[str] | None:
    """The files that the commits of the line take: what is staged already, what an `add` before them stages, and what
    `-a` or a path of the commit itself names. None when the line does not tell it for certain. git that refuses or
    gives no answer raises."""
    steps = _staging(call)
    if steps is None:
        return None
    from claude_ops.hooks.git_flows import GIT_SECONDS  # only a commit with an unseen change needs git

    staged: dict[str, set[str]] = {}          # by repository, what the line has added so far
    carried: set[str] = set()
    for inv, add, commit in steps:

        def git(*args: str) -> str:
            argv = ["git", "--no-optional-locks", *args]
            p = flows.ended(argv, cwd=inv["dir"], timeout=GIT_SECONDS)
            if p.returncode != 0:
                raise OSError(f"git ended with {p.returncode}, so what the commit carries cannot be told")
            return p.stdout.decode(errors="replace").strip()

        def named(specs: list[str], *args: str) -> set[str]:
            return {p for p in git(*args, "-z", *(["--", *specs] if specs else [])).split("\0") if p}

        top = git("rev-parse", "--show-toplevel")
        changed = ("diff", "--name-only", "--no-relative")
        cached = ("diff", "--cached", "--name-only", "--no-relative")
        new = ("ls-files", "--full-name", "--others", "--exclude-standard")
        lined = staged.setdefault(top, set())
        if add is not None:
            if add["paths"]:
                lined |= named(add["paths"], *changed) | named(add["paths"], *new)
            continue
        taken: set[str] = set()
        if commit["paths"]:
            # a new file that the line adds is not in the index yet
            taken |= named(commit["paths"], *cached) | named(commit["paths"], *changed) | named(commit["paths"], *new) & lined
        if commit["include"] or not commit["paths"]:
            taken |= named([], *cached) | lined
        if commit["all"]:
            taken |= named([], *changed)
        carried |= {os.path.realpath(os.path.join(top, p)) for p in taken}
    return carried


def _takes(carried: set[str], path: str) -> bool:
    """Whether the commit takes the file, also under another name of it (where letter case does not count)."""
    if os.path.realpath(path) in carried:
        return True
    for other in carried:
        try:
            if os.path.samefile(path, other):
                return True
        except OSError:                           # one of the two is not there, as after a deletion
            continue
    return False


def _of_tests(path: str) -> bool:
    # from the top of its repository, so that a folder above it that is called `tests` says nothing
    top = _root(os.path.dirname(path))
    return bool(TEST_FILE.search(os.path.relpath(path, top) if top else path))


def _seen(at: float, opened: list[str], taken: bool, shown: bool) -> bool:
    def younger(p: str) -> bool:
        try:
            return os.path.getmtime(p) >= at
        except OSError:
            return False

    return shown or bool(opened and (taken or any(younger(p) for p in opened)))


def picture_after_edit(call: flows.Call):
    stop = call.event == "Stop"
    commits, root = (False, None) if stop else _commit_root(call)
    path = _readable(call)
    if not path or not (stop or commits):
        return None
    endings = tuple(call.settings.get("visual", VISUAL))
    # a plain look through the text first: most conversations name no such file, and this is far cheaper than reading it
    if not any(e in line for line in _lines(path, call.payload.get("transcript_lines")) for e in endings):
        return None
    opened, taken, shown, carried, left = [], False, False, ..., False
    for kind, at, value, _id in history(path, call.payload.get("transcript_lines")):
        if kind == "open":
            opened.append(value)
        taken, shown = taken or kind == "take", shown or kind == "shown"
        if stop and kind == "person":
            return None
        if kind == "edit" and value.lower().endswith(endings) and _counts(value) and _inside(value, root) \
                and not _of_tests(value):
            if _seen(at, opened, taken, shown):
                return flows.Pass()
            if commits:
                carried = _carried(call) if carried is ... else carried
                if carried is not None and not _takes(carried, value):
                    left = True
                    continue                      # an older edit of a file that the commit does take still counts
            return flows.Hold(f"{os.path.basename(value)} changes what can be seen, and no picture was taken and opened "
                              "after that edit. Take one, open it and look at it. When no picture can be taken, say in "
                              "your answer that the change was not checked by eye.")
    return flows.Pass() if left else None


# --- done without proof -------------------------------------------------------------------------------------------

#: the kind of a changed file, the first that fits, with what proves it
KINDS = (
    ("screen", re.compile(r"\.(?:tsx|jsx|css|html|svelte|vue)$"), {"picture"}),
    ("tests", TEST_FILE, {"test"}),
    ("database", re.compile(r"\.sql$|(?:^|/)migrations?/"), {"query"}),
    ("endpoint", re.compile(r"(?:^|/)(?:api|routes|server|endpoints)/[^/]+\.\w+$|(?:^|/)(?:server|serve|app)\.(?:py|ts|js|go)$"),
     {"request"}),
    ("code", re.compile(r"\.(?:py|ts|js|go|rs|rb|java|kt|swift|sh|c|cpp)$"), {"test", "request", "query"}),
)
WANTS = {"screen": "a picture that was opened", "tests": "a test run with a count", "database": "a query",
         "endpoint": "a request", "code": "a test run with a count or a request"}
CLAIM = re.compile(r"^\W*(?:all )?(?:done|fixed|finished|shipped|deployed)\b|\b(?:is|are|now|it's|that's|i've|i|have|has)\s+"
                   r"(?:now\s+)?(?:done|fixed|finished|complete[d]?|live|deployed|working)\b|\b(?:works|work) now\b", re.I)
NO_CLAIM = re.compile(r"\b(?:not|no|nothing|none|never|yet|once|when|until|after|before|if|will|would|should|to be)\b|n't\b|\?\s*$", re.I)
#: the words that say themselves that no check was made, which is the way out
UNCHECKED = re.compile(r"\b(?:not|un)[ -]?(?:checked|verified|tested)\b|\bcould not (?:check|verify|test)\b", re.I)


#: words that say the checks have not answered yet, so the words are no claim that the work is proven
STILL = re.compile(r"\b(?:tests?|suites?|checks|ci)\b(?:\s+(?:are|is|still|now|all|again)){0,3}\s+(?:running|queued|still run)\b|"
                   r"\b(?:running|queued)\s+(?:(?:the|all|full)\s+){0,2}(?:tests|suites|checks)\b", re.I)
#: what reads what CI said, and what releases and so runs the tests on its way
CI_READS = {"gh": {("pr", "checks"), ("pr", "merge"), ("run", "view"), ("run", "watch")},
            "claude-ops": {("checks",), ("merge",)}}
RELEASE_SCRIPT = re.compile(r"(?:ship|release|deploy)[\w-]*\.sh")
SHELLS = {"bash", "sh", "zsh", "source", "."}


def _program(words: list[str]) -> tuple[str, str]:
    """The script or program that a simple command runs, as it was written, and its name. A syntax check, a module and a
    text given to `-c` run no script."""
    words = commandline.unwrap(words)
    if not words:
        return "", ""
    first = os.path.basename(words[0])
    if not (first in SHELLS or first == "node" or re.fullmatch(r"python[\d.]*", first)):
        return words[0], first
    for word in words[1:]:
        if word.startswith("--check") or word in ("-c", "-m") or first in SHELLS and re.fullmatch(r"-\w*n\w*", word):
            return "", ""
        if not word.startswith("-"):
            return word, os.path.basename(word)
    return "", ""


def _ran(commands: list[list[str]], path: str) -> bool:
    """Whether one of these commands runs the script at `path`. A command that only names it runs nothing."""
    for words in commands:
        written, name = _program(words)
        # a bare name is a program of the system, unless a shell or an interpreter was given it
        if name == os.path.basename(path) and ("/" in written or written != os.path.basename(commandline.unwrap(words)[0])):
            return True
    return False


def _released(commands: list[list[str]]) -> bool:
    for words in commands:
        rest = commandline.unwrap(words)
        if not rest:
            continue
        said = tuple(w for w in rest[1:] if not w.startswith("-"))
        if any(said[:len(read)] == read for read in CI_READS.get(os.path.basename(rest[0]), ())):
            return True
        if RELEASE_SCRIPT.fullmatch(_program(words)[1]):
            return True
    return False


def _outside(path: str) -> bool:
    """A file that is in no repository. A folder that is not there says nothing, so it does not count as outside."""
    folder = os.path.dirname(path)
    return os.path.isdir(folder) and _root(folder) is None


def claims_done(text: str) -> bool:
    text = re.sub(r"```.*?```|`[^`\n]*`|^>.*$", " ", text, flags=re.S | re.M)
    if UNCHECKED.search(text) or STILL.search(text):
        return False
    return any(CLAIM.search(s) and not NO_CLAIM.search(s) for s in re.split(r"(?<=[.!?])\s+|\n+", text))


def moments(conn, session, since, transcript) -> list[dict]:
    """The F3 moments of a conversation at or after `since` (a time, or None for the turn that just ended). `conn` and
    `session` are the caller's and are not read. `transcript` is the path of the conversation file."""
    start = None if since is None else _when(since)
    events = []
    for event in history(transcript):
        if (event[0] == "person" and start is None) or (start is not None and event[1] < start):
            break
        events.append(event)
    events.reverse()
    changed: dict[str, str] = {}  # kind -> the file of the last edit that has no proof yet
    opened, taken, last = [], {}, None
    for kind, at, value, ident in events:
        if kind == "edit" and _counts(value) and not _outside(value):
            name = next((n for n, rx, _p in KINDS if rx.search(value)), None)
            if name:
                changed[name] = value
                if name == "screen":
                    opened, taken = [], {"at": at}
            continue
        if kind == "take":
            taken["taken"] = True
        if kind == "open":
            opened.append(value)
        if "screen" in changed and (kind == "shown" or kind == "open" and _seen(taken.get("at", at), opened,
                                                                              taken.get("taken", False), False)):
            del changed["screen"]
        # a test run counts only when it says how many tests it ran
        if kind in ("request", "query") or (kind == "test" and value[2]):
            for name, _rx, proofs in KINDS:
                if kind in proofs:
                    changed.pop(name, None)
        if kind == "ran":
            released = _released(value)
            for name in [n for n, path in changed.items() if _ran(value, path) or (released and n != "screen")]:
                del changed[name]
        if kind == "text":
            last = (value, ident) if claims_done(value) else None
    if not (last and changed):
        return []
    return [{"flow": "F3", "key": str(last[1]), "count": True,
             "text": "It says done, and this proof is missing after the last edit: "
                     + ", ".join(f"{WANTS[n]} for {os.path.basename(p)}" for n, p in sorted(changed.items())) + "."}]
