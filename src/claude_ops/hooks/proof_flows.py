"""Flows that ask for a proof which is younger than the change (see `claude_ops.hooks.flows`).

    {"flows": {
      "failed-tests": {"function": "claude_ops.hooks.proof_flows:tests_before_commit", "tools": "Bash", "seconds": 1},
      "ungated-tests": {"function": "claude_ops.hooks.proof_flows:ungated_tests", "tools": "Bash", "seconds": 1,
                        "once": 10, "settings": {"red": true}},
      "seen-change": {"function": "claude_ops.hooks.proof_flows:picture_after_edit", "tools": "Bash|",
                      "events": ["PreToolUse", "Stop"], "seconds": 2}}}

- `tests_before_commit`: at a `git commit`, the last run of tests after the last edit in that repository failed.
- `ungated_tests`: the last run of tests failed in that same sense, and the line of the `git commit` runs tests whose
  result does not decide the commit (a pipe, `;`, `||`, `&`), or runs them only after it. A line with no run of tests
  passes. Setting `red`: false judges the form alone, whatever the last run was, to count how often it occurs.
- `picture_after_edit`: a file that changes what can be seen was edited, and no picture was taken and opened after
  that. At a `git commit`, and at the end of a turn for the edits of that turn. Setting `visual`: the file endings.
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
#: what reads the exit status of a command, and of one command of a pipe
STATUS = re.compile(r"\$\?")
PIPE_STATUS = re.compile(r"\$\{?(?:PIPESTATUS|pipestatus)\b")
#: what can stop a line on a status that was kept
GATES = {"[", "[[", "test", "exit", "return"}
BLOCK_OPENS, BLOCK_CLOSES = {"{", "if", "for", "while", "until", "case", "select"}, {"}", "fi", "done", "esac"}
NOT_RUN = re.compile(r"hook error|^Blocked:|doesn't want to proceed|Permission to use")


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
        return _bash(str(tool_input.get("command", "")), cwd, output, error, root)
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
        return flows.Hold("The last run of tests after the last edit failed. Repair it and run the tests again, "
                          "then commit.")
    return None if red is None else flows.Pass()


# --- tests that do not decide the commit ---------------------------------------------------------------------------

def _front(cmd: dict) -> list[str]:
    """The words in front of the program of a command (`if`, `!`, `{`), with the program or the closing word."""
    words = cmd["words"]
    return words[:len(words) - len(commandline.unwrap(words)) + 1]


def _program(cmd: dict) -> str:
    return (commandline.unwrap(cmd["words"]) or [""])[0]


class _Line:
    """The commands of a line, for the question whether one of them decides that the commit at `commit` happens."""

    def __init__(self, cmds: list[dict], commit: int):
        self.cmds, self.commit = cmds, commit

    def option(self, at: int, short: str, long: str) -> bool:
        """Whether a `set` before command `at`, in its shell or one around it, has switched the option on."""
        on = False
        for cmd in self.cmds[:at]:
            words = commandline.unwrap(cmd["words"])
            if words[:1] != ["set"] or self.cmds[at]["frames"][:len(cmd["frames"])] != cmd["frames"]:
                continue
            for flag, value in zip(words[1:], [*words[2:], ""]):
                if flag[:1] in ("-", "+") and (short and short in flag[1:] or flag.endswith("o") and value == long):
                    on = flag[0] == "-"
        return on

    def block(self, at: int, before: int) -> int | None:
        """The last command of the group or subshell that begins at `at`, None when none begins there."""
        depth = len(self.cmds[before]["frames"])
        frames = self.cmds[at]["frames"]
        if len(frames) > depth:
            end = at
            while end + 1 < len(self.cmds) and self.cmds[end + 1]["frames"][:depth + 1] == frames[:depth + 1]:
                end += 1
            return end
        if not BLOCK_OPENS & set(_front(self.cmds[at])):
            return None
        open_ = 0
        for end in range(at, len(self.cmds)):
            front = _front(self.cmds[end])
            open_ += sum(w in BLOCK_OPENS for w in front) - sum(w in BLOCK_CLOSES for w in front)
            if open_ <= 0:
                return end
        return len(self.cmds) - 1

    def exits(self, first: int, last: int) -> bool:
        return any(_program(c) in ("exit", "return") for c in self.cmds[first:last + 1])

    def branch(self, at: int) -> bool:
        """The same for a command that is the condition of an `if`."""
        negated = _front(self.cmds[at]).count("!") % 2 == 1
        k = at
        while self.cmds[k]["after"] == "&&" or self.cmds[k]["after"] == "|" and self.option(at, "", "pipefail"):
            k += 1
        then = k + 1
        if then >= len(self.cmds) or "then" not in _front(self.cmds[then]):
            return False
        open_, other, fi = 0, None, len(self.cmds)
        for n in range(then, len(self.cmds)):
            front = _front(self.cmds[n])
            if open_ == 0 and other is None and {"else", "elif"} & set(front):
                other = n
            if open_ == 0 and "fi" in front:
                fi = n
                break
            open_ += sum(w in BLOCK_OPENS for w in front) - sum(w in BLOCK_CLOSES for w in front)
        yes, no = (then, (fi if other is None else other) - 1), None if other is None else (other, fi - 1)
        passes, fails = (no, yes) if negated else (yes, no)
        if passes and passes[0] <= self.commit <= passes[1]:
            return True
        return self.commit > fi and fails is not None and self.exits(*fails)

    def chain(self, at: int, gate: bool) -> bool:
        """Whether a failure of command `at` keeps the commit from happening, by what joins the commands after it.
        `gate`: the command compares a status that was kept, so `&& exit` stops the line on it as well."""
        k, alone = at, True                          # alone: nothing is joined behind its pipe with && yet
        while True:
            while self.cmds[k]["after"] == "|":
                if k + 1 >= self.commit or not (gate or self.option(at, "", "pipefail")):
                    return False
                k += 1
            op, n = self.cmds[k]["after"], k + 1
            if n >= len(self.cmds):
                return False
            if op == "&&":
                if n == self.commit:
                    return True
                alone = False
                end = self.block(n, k)
                if gate and self.exits(n, n if end is None else end):
                    return True
                if end is not None and n <= self.commit <= end:
                    return True
                k = n if end is None else end
            elif op == "||":
                end = self.block(n, k)
                last = n if end is None else end
                if not self.exits(n, last):
                    return False
                if not self.cmds[n]["frames"]:
                    return True
                k, alone = last, False               # it leaves the subshell only, which then has failed
            elif op in (";", "\n") and self.cmds[n]["words"][0] == "}":
                k = n
            else:
                return op in (";", "\n") and alone and self.option(at, "e", "errexit")

    def kept(self, at: int) -> bool:
        """Whether the line reads the status of command `at` afterwards and stops before the commit on it."""
        k = at
        while self.cmds[k]["after"] == "|":
            k += 1
        n = k + 1
        if self.cmds[k]["after"] not in (";", "\n", "||") or n >= self.commit:
            return False
        readers = [PIPE_STATUS] if k > at else [STATUS]
        if k > at and self.option(at, "", "pipefail"):
            readers.append(STATUS)
        words = self.cmds[n]["words"]
        if not any(r.search(w) for r in readers for w in words):
            return False
        names = commandline.assignments(words, {})
        if names is None:
            gates = [n]
        else:
            reads = re.compile(r"\$\{?(?:%s)\b" % "|".join(map(re.escape, names)))
            gates = [g for g in range(n + 1, self.commit) if any(reads.search(w) for w in self.cmds[g]["words"])]
        for g in gates:
            if _program(self.cmds[g]) not in GATES:
                continue
            if _program(self.cmds[g]) in ("exit", "return"):
                return True
            if self.branch(g) if "if" in _front(self.cmds[g]) else self.chain(g, True):
                return True
        return False

    def decides(self, at: int) -> bool:
        front = _front(self.cmds[at])
        if {"if", "elif"} & set(front):
            return self.branch(at)
        return "!" not in front and self.chain(at, False) or self.kept(at)


def _runs_tests(words: list[str]) -> bool:
    # a program that prints text has the names of runners in its patterns, and runs none of them
    name = os.path.basename(words[0])
    return name not in commandline.PRINTS_ITS_FILES | {"echo", "printf"} and (_is_test(words) or _may_test(words))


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
    cmds = commandline.parse(call.command)
    gated, loose, late = set(), False, False
    for at in runs:
        commit = next((c for c in commits if c > at), None)
        if commit is None:
            late = True
        elif _Line(cmds, commit).decides(at):
            gated.add(commit)
        else:
            loose = True
    late = late and commits[0] not in gated          # a second run behind a gated commit holds nothing back
    if not (loose or late):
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
                          "to the commit with &&.")
    return flows.Hold("This line runs its tests only after the commit, so put the tests in front of the commit and "
                      "join them with &&.")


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
    opened, taken, shown = [], False, False
    for kind, at, value, _id in history(path, call.payload.get("transcript_lines")):
        if kind == "open":
            opened.append(value)
        taken, shown = taken or kind == "take", shown or kind == "shown"
        if stop and kind == "person":
            return None
        if kind == "edit" and value.lower().endswith(endings) and _counts(value) and _inside(value, root):
            if _seen(at, opened, taken, shown):
                return flows.Pass()
            return flows.Hold(f"{os.path.basename(value)} changes what can be seen, and no picture was taken and opened "
                              "after that edit. Take one, open it and look at it. When no picture can be taken, say in "
                              "your answer that the change was not checked by eye.")
    return None


# --- done without proof -------------------------------------------------------------------------------------------

#: the kind of a changed file, the first that fits, with what proves it
KINDS = (
    ("screen", re.compile(r"\.(?:tsx|jsx|css|html|svelte|vue)$"), {"picture"}),
    ("tests", re.compile(r"(?:^|/)tests?/|(?:^|/)test_[^/]+$|_test\.\w+$|\.(?:test|spec)\.\w+$"), {"test"}),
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


def claims_done(text: str) -> bool:
    text = re.sub(r"```.*?```|`[^`\n]*`|^>.*$", " ", text, flags=re.S | re.M)
    if UNCHECKED.search(text):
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
        if kind == "edit" and _counts(value):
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
        if kind == "text":
            last = (value, ident) if claims_done(value) else None
    if not (last and changed):
        return []
    return [{"flow": "F3", "key": str(last[1]), "count": True,
             "text": "It says done, and this proof is missing after the last edit: "
                     + ", ".join(f"{WANTS[n]} for {os.path.basename(p)}" for n, p in sorted(changed.items())) + "."}]
