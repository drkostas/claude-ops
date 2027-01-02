"""Flows that ask for a proof which is younger than the change (see `claude_ops.hooks.flows`).

    {"flows": {
      "failed-tests": {"function": "claude_ops.hooks.proof_flows:tests_before_commit", "tools": "Bash", "seconds": 1},
      "seen-change": {"function": "claude_ops.hooks.proof_flows:picture_after_edit", "tools": "Bash|",
                      "events": ["PreToolUse", "Stop"], "seconds": 2}}}

- `tests_before_commit`: at a `git commit`, the last run of tests after the last edit in that repository failed.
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
#: a line that marks one check as passed, so the words of failure in it are the name of that check. A line with a tally
#: behind the mark (`PASS 10, 2 failed`) is a count of the run and stays
PASSED_LINE = re.compile(r"^[ \t]*(?:(?:ok|PASS(?:ED)?)\b|[✓✔])(?![ \t:=]*\d+(?:[ \t]*(?:[,;/|]|pass|tests?\b|$)))"
                         r"(?![^\n]*\b\d+ pass(?:ed|ing)\b)[^\n]*$|^[^\n]*(?: \.\.\. ok| PASSED(?: +\[ *\d+%\])?)$", re.M)
#: programs that never run what follows their `--`, which is the name of a file to them
NOT_CARRIERS = commandline.READERS | {"less", "rm", "cp", "mv", "chmod", "touch"}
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
    if "--" in words and name not in NOT_CARRIERS | {"git", "npm", "yarn", "pnpm"}:
        return _is_test(commandline.unwrap(words[words.index("--") + 1:]))
    if name in ("npm", "yarn", "pnpm", "bun", "go", "cargo", "make"):
        return any(w == "test" or w.startswith("test:") for w in words[1:3])
    return name in RUNNERS or bool(SCRIPT.search(name))


def _tells_failure(text: str) -> bool:
    return bool(FAILED.search(PASSED_LINE.sub("", text)))


def _closings(output: str) -> list[bool]:
    """For each closing line of a run in the output, whether it tells of a failure."""
    found = list(SUMMARY.finditer(output))
    failed = []
    for at, match in enumerate(found):
        text = output[match.start():found[at + 1].start() if at + 1 < len(found) else len(output)]
        # unittest gives its verdict below this line
        failed.append(_tells_failure(text if text.startswith("Ran ") else text.split("\n", 1)[0]))
    return failed


def _verdict(output: str) -> tuple[bool, bool]:
    """(whether the output tells of a failure, whether it counts the tests). The closing lines of the runs, when there
    are any, are judged alone: other programs on the line write of errors too."""
    closings = _closings(output)
    if closings:
        return any(closings), True
    return _tells_failure(output), bool(COUNTED.search(output))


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


def _moved(cmd: dict, here: str) -> tuple[str, list[str]]:
    """What one step does to whole files: `copy` or `move` with [source, target], `back` with the files git puts back
    as they were, `other` with the files git takes from another commit, `stash`, `unstash`, or nothing."""
    words = cmd["words"]
    program = os.path.basename(words[0])

    def full(folder: str, names: list[str]) -> list[str]:
        return [os.path.normpath(os.path.join(folder, commandline.expand(n, cmd.get("names")))) for n in names]

    if program in ("cp", "mv"):
        plain = [w for w in words[1:] if not w.startswith("-")]
        return ("copy" if program == "cp" else "move", full(here, plain)) if len(plain) == 2 else ("", [])
    git = commandline.parse_git(words[1:], here, cmd.get("names")) if program == "git" else None
    if not git:
        return "", []
    sub, args = git["sub"], git["args"]
    plain = [a for a in args if not a.startswith("-")]
    if sub == "stash":
        if args[:1] in (["pop"], ["apply"]):
            return "unstash", []
        # what is kept in the index or not named stays in the folder, and the run is then of what will be committed
        whole = all(a in ("push", "save", "-u", "--include-untracked", "-q", "--quiet") for a in args)
        return ("stash", []) if whole else ("", [])
    if sub == "checkout":
        if "--" in args:
            cut = args.index("--")
            source, files = [a for a in args[:cut] if not a.startswith("-")], args[cut + 1:]
        else:
            source, files = (plain[:1], plain[1:]) if len(plain) > 1 else ([], plain)
        return ("back" if source in ([], ["HEAD"]) else "other"), full(git["dir"], files)
    if sub == "restore":
        if {"--staged", "-S"} & set(args) and not {"--worktree", "-W"} & set(args):
            return "", []
        source, files, rest = "HEAD", [], iter(args)
        for a in rest:
            if a in ("-s", "--source"):
                source = next(rest, "")
            elif a.startswith("--source="):
                source = a.split("=", 1)[1]
            elif not a.startswith("-"):
                files.append(a)
        return ("back" if source == "HEAD" else "other"), full(git["dir"], files)
    return "", []


def _taken_back(command: str, steps: list) -> tuple[set[int], set[str]]:
    """(the steps that run on a change which a later step of the same line takes back, the files of those changes).
    Such a run is made to prove a test and tells nothing of the code that stays. Every file the line changed before the
    run has to be taken back, by a step that is reached when the run fails too."""
    if re.search(r"(?:^|[;&|\n]\s*)set -\w*e", command):
        return set(), set()                   # a red run ends the line there, and the change stays
    moved = [_moved(cmd, here) for cmd, here, _edits in steps]
    reached = [at == 0 or steps[at - 1][0]["after"] != "&&" for at in range(len(steps))]
    probes, files = set(), set()
    for run, (cmd, _here, _edits) in enumerate(steps):
        if not _is_test(cmd["words"]):
            continue
        changed, copies, stashed = set(), {}, 0        # copies: a saved copy -> (the file it holds, the step)
        for at, ((kind, paths), (_cmd, _where, edits)) in enumerate(zip(moved[:run], steps[:run])):
            written = {p for _, p in edits}
            if kind in ("copy", "move"):
                source, target = paths
                if target in copies and copies[target][0] == source:
                    changed.discard(source)            # put back before the run
                    continue
                if copies.get(source, ("",))[0] == target:
                    changed.discard(target)
                    continue
                copies[target] = (source, at)
                written |= {target} | ({source} if kind == "move" else set())
            elif kind == "back":
                changed -= set(paths)
            elif kind == "other":
                written |= set(paths)
            elif kind in ("stash", "unstash"):
                stashed += 1 if kind == "stash" else -1
            for p in written:
                if p in copies and kind not in ("copy", "move"):
                    del copies[p]                      # written again, so it is no saved copy any more
            changed |= written
        saved = {source for copy, (source, at) in copies.items() if run - at > 1}
        restored = set()
        for at in range(run + 1, len(steps)):
            kind, paths = moved[at]
            if not reached[at]:
                continue
            if kind == "back":
                restored |= set(paths) & changed
            elif kind in ("copy", "move") and copies.get(paths[0], ("",))[0] == paths[1] and paths[1] in changed | saved:
                restored.add(paths[1])
        left = {p for p in changed - restored - set(copies) if _counts(p)}
        unstashed = stashed > 0 and any(kind == "unstash" and reached[at]
                                        for at, (kind, _paths) in enumerate(moved) if at > run)
        if unstashed or restored and not left:
            probes.add(run)
            files |= restored
    return probes, files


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
    probes, undone = _taken_back(command, steps) if runs else (set(), set())
    if probes and len(closings) != len(runs):
        each = [None] * len(runs)                # the one answer holds that of the probe too
    for at, (cmd, here, edits) in enumerate(steps):
        found += [e for e in edits if e[1] not in undone]
        name = os.path.basename(cmd["words"][0])
        if at in probes:
            continue
        elif at in runs:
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


def tests_before_commit(call: flows.Call):
    commits, root = _commit_root(call)
    path = _readable(call)
    if not commits or not path:
        return None
    for cmd, _here in call.steps():
        if _is_test(cmd["words"]) and cmd["after"] == "&&":
            return flows.Pass()  # the line runs the tests itself and commits only when they pass
    green, elsewhere = None, False               # the call whose run passed, and a red run from nobody knows where
    for kind, _at, value, ident in history(path, call.payload.get("transcript_lines"), root):
        if green is not None and ident != green:
            return flows.Pass()
        if kind == "edit" and _counts(value) and _inside(value, root):
            return None if elsewhere else flows.Pass()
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
            return flows.Hold("The last run of tests after the last edit failed. Repair it and run the tests again, "
                              "then commit.")
    return flows.Pass() if green is not None else None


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
