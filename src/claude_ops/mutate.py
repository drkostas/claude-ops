"""mutate — prove a test can fail: change the code on purpose and check that the tests catch it.

    claude-ops mutate <worktree> --run "pytest -q {copy}/tests" \\
        --function src/pkg/vault.py:add_secret [--function ...] [--mutations list.json] \\
        [--caught 1] [--failed REGEX] [--env NAME=VALUE] [--only id ...] [--list] [--out results.jsonl]

A test that passes whatever the code does proves nothing. This writes each mutation into a COPY of
the worktree, runs the command there, and expects it to fail.

THE MUTATIONS. `--function <file>:<name>` makes them from the function's syntax: every `if`,
`while` and conditional expression's test negated, every comparison's operator reversed and its
boundary moved by one (`>=` to `>`, which a test that never tries the edge lets through), `and` and
`or` swapped, `True` and `False` flipped, every `raise` and every call made as a statement replaced
by `pass`, and every returned value replaced by None. Each one replaces the exact span of source it
names, so the rest of the file keeps its comments and layout. `--mutations <file.json>` adds
hand-written ones, either a list of {"id", "file", "old", "new"} or an object that maps each id to
{"file", "old", "new"}, with an optional "label". `old` must appear exactly once in `file`, and
`file` must be inside the worktree. A mutation that breaks one of those rules is refused by name and
the others still run. `--list` prints them without running anything.

ITS OWN TESTS. A hand-written mutation may name the tests that should catch it, as "tests" (or
"suites"), a list. They go where the command says {tests}, one word for each, so
`--run "pytest -q {copy}/{tests}"` runs only those files of the copy. (Inside a quoted script such as
`bash -c '...'`, {tests} becomes the names with spaces between them.) A mutation may also carry its
whole command as "run", under the same rules as --run.

THE RUN. The worktree is copied (no .git, node_modules or caches) to a scratch folder and only the
copy is changed. First each different command runs on the unchanged copy: if one does not pass,
everything stops, since a failure that was already there would read as a mutation caught. Then each
mutation is written into the copy, its command runs (`{copy}` in it is the copy's path), and the file
is put back. 0 is a mutation that stayed green, an exit code listed in `--caught` (default 1) is a
failed test, and any other code is a problem with the run itself and stops it. The copy is compared
with the worktree at the end, and removed however the run ends, TERM, INT and HUP included.

A CRASH IS NOT A CATCH. A mutation that stops the tests from starting ends them with the same exit
code as a failed check. With `--failed REGEX`, the pattern of a failed check's line, a run that
printed no such line crashed. Without it, a run crashed when it printed no line with FAIL in it and
ended in a Python error other than AssertionError.

It prints one line for each mutation, RED, STAYED GREEN, CRASHED or REFUSED, and writes one JSON line
for each to --out. Exit 0 when every mutation was caught, 1 when any stayed green or crashed, 2 when
it could not run or, with nothing worse, a mutation was refused.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

FLIP_OP = {ast.Eq: "!=", ast.NotEq: "==", ast.Lt: ">=", ast.LtE: ">", ast.Gt: "<=", ast.GtE: "<",
           ast.In: "not in", ast.NotIn: "in", ast.Is: "is not", ast.IsNot: "is"}
#: the boundary moved by one: a test that never tries the edge itself lets these through
EDGE_OP = {ast.Lt: "<=", ast.LtE: "<", ast.Gt: ">=", ast.GtE: ">"}
EXCLUDE = (".git", "node_modules", "__pycache__", ".pytest_cache", ".venv")
#: rsync and diff need nothing from the caller's environment
TOOLS_ENV = {"PATH": "/usr/bin:/bin"}
#: the line a test prints for a failed check, when the caller gives no pattern of its own
FAILED_LINE = re.compile(r"\bFAIL")


def _offsets(src: bytes) -> list[int]:
    """The byte offset where each line starts (ast columns are byte offsets into a line)."""
    starts, pos = [], 0
    for line in src.splitlines(keepends=True):
        starts.append(pos)
        pos += len(line)
    starts.append(pos)
    return starts


def _span(starts: list[int], node: ast.AST) -> tuple[int, int]:
    return (starts[node.lineno - 1] + node.col_offset,
            starts[node.end_lineno - 1] + node.end_col_offset)


def function_mutations(root: Path, rel: str, name: str) -> list[dict]:
    """The mutations of one function, each a {"id", "file", "start", "end", "new", "label"} that
    replaces the bytes start..end of the file with `new`."""
    src = (root / rel).read_bytes()
    tree = ast.parse(src)
    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
    if len(funcs) != 1:
        raise ValueError(f"{rel} defines {name} {len(funcs)} times, not once")
    starts = _offsets(src)
    out: list[dict] = []

    def add(kind: str, node: ast.AST, new: str, label: str) -> None:
        a, b = _span(starts, node)
        out.append({"id": f"{name}:{node.lineno}:{kind}:{len(out)}", "file": rel, "start": a, "end": b,
                    "new": new, "label": f"{name} line {node.lineno}: {label}"})

    def seg(node: ast.AST) -> str:
        a, b = _span(starts, node)
        return src[a:b].decode("utf-8")

    for node in ast.walk(funcs[0]):
        if isinstance(node, (ast.If, ast.While, ast.IfExp)):
            add("not", node.test, f"not ({seg(node.test)})", f"the test `{seg(node.test)[:60]}` negated")
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in FLIP_OP:
            op = FLIP_OP[type(node.ops[0])]
            add("op", node, f"{seg(node.left)} {op} {seg(node.comparators[0])}",
                f"`{seg(node)[:60]}` with {op}")
            if type(node.ops[0]) in EDGE_OP:
                edge = EDGE_OP[type(node.ops[0])]
                add("edge", node, f"{seg(node.left)} {edge} {seg(node.comparators[0])}",
                    f"`{seg(node)[:60]}` with {edge} (the boundary)")
        if isinstance(node, ast.BoolOp):
            other = " or " if isinstance(node.op, ast.And) else " and "
            add("boolop", node, other.join(f"({seg(v)})" for v in node.values),
                f"`{seg(node)[:60]}` with{other.strip()}")
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            add("bool", node, str(not node.value), f"{node.value} flipped")
        if isinstance(node, ast.Raise):
            add("noraise", node, "pass", f"`{seg(node)[:60]}` removed")
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            add("nocall", node, "pass", f"the call `{seg(node)[:60]}` removed")
        if isinstance(node, ast.Return) and node.value is not None:
            add("none", node.value, "None", f"`return {seg(node.value)[:50]}` returns None")
    return out


def explicit_mutations(root: Path, path: Path) -> list[dict]:
    """Hand-written mutations from a JSON list, or from an object that maps each id to one. One that
    cannot be applied exactly (its `old` is not in its file exactly once, a key is missing) comes back
    with `refused`, the reason, and no span, so that one bad entry does not hide the others."""
    data = json.loads(path.read_text())
    if isinstance(data, dict):
        entries = [{**v, "id": k} if isinstance(v, dict) else {"id": k} for k, v in data.items()]
    elif isinstance(data, list):
        entries = [m if isinstance(m, dict) else {} for m in data]
    else:
        raise ValueError(f"{path.name} holds neither a list of mutations nor an object of them by id")
    out = []
    for n, m in enumerate(entries, 1):
        name = str(m.get("id") or f"mutation {n}")
        entry = {"id": name, "file": m.get("file"), "label": m.get("label", name)}
        tests = m.get("tests", m.get("suites"))
        if tests is not None:
            entry["tests"] = tests
        if "run" in m:
            entry["run"] = m["run"]
        try:
            entry["start"], entry["end"] = _span_of(root, m)
            entry["new"] = m["new"]
        except (ValueError, OSError) as e:
            entry["refused"] = str(e)
        out.append(entry)
    return out


def _span_of(root: Path, m: dict) -> tuple[int, int]:
    """Where the mutation's old text is in its file, or ValueError with why it cannot be applied."""
    for key in ("id", "file", "old", "new"):
        if not isinstance(m.get(key), str):
            raise ValueError(f"it has no {key!r} that is text")
    tests = m.get("tests", m.get("suites"))
    if tests is not None and not (isinstance(tests, list) and tests
                                  and all(isinstance(t, str) for t in tests)):
        raise ValueError("its tests must be a list of names")
    target = (root / m["file"]).resolve()
    if Path(m["file"]).is_absolute() or not target.is_relative_to(root.resolve()):
        raise ValueError(f"{m['file']} is not a file inside the worktree")
    if not target.is_file():
        raise ValueError(f"there is no file {m['file']}")
    src = target.read_bytes()
    old = m["old"].encode("utf-8")
    if src.count(old) != 1:
        raise ValueError(f"{m['file']} has its old text {src.count(old)} times, not once")
    return src.index(old), src.index(old) + len(old)


def copy_tree(root: Path, into: Path) -> None:
    subprocess.run(["rsync", "-a", "--delete", *[f"--exclude={x}" for x in EXCLUDE],
                    f"{root}/", f"{into}/"], check=True, env=TOOLS_ENV)


def drop_bytecode(target: Path) -> None:
    """Remove the file's cached bytecode in the copy. Python trusts a .pyc whose source has the same
    mtime (to the second) and the same size, so a mutation written in the same second as the last
    one, and the same size as it (`>=` to `>` after `>=` to `<`), would run the previous version's
    bytecode: a result that belonged to another mutation."""
    for pyc in (target.parent / "__pycache__").glob(f"{target.stem}.*.pyc"):
        pyc.unlink(missing_ok=True)


def run_command(run: list[str], copy: Path, env: dict | None) -> tuple[int, str]:
    """Run the command with {copy} replaced by the copy's path. No bytecode is written during a
    run, so nothing stale is left for the next one. The command gets a process group of its own, so
    that a stopped or timed-out run ends everything it started and not only the first program."""
    args = [a.replace("{copy}", str(copy)) for a in run]
    child = dict(os.environ if env is None else env, PYTHONDONTWRITEBYTECODE="1")
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                errors="replace", env=child, start_new_session=True)
    except OSError as e:
        return -1, f"could not start {args[0]}: {e}"
    try:
        out, err = proc.communicate(timeout=3600)
        return proc.returncode, out + err
    except subprocess.TimeoutExpired:
        _end(proc)
        return -1, "timed out after an hour"
    except BaseException:
        _end(proc)
        raise


def _end(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    for stream in (proc.stdout, proc.stderr):
        stream.close()
    proc.wait()


class Stopped(BaseException):
    """A signal asked the run to stop. Not an Exception, so nothing on the way up swallows it."""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


@contextlib.contextmanager
def _stop_signals():
    """INT, TERM and HUP raise Stopped, so that the copy is removed on the way out. Yields a function
    that ignores them from then on, for the removal itself. A signal the caller already ignores (a
    run under nohup) stays ignored."""
    if threading.current_thread() is not threading.main_thread():
        yield lambda: None
        return
    wanted = [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]
    mine = [s for s in wanted if signal.getsignal(s) != signal.SIG_IGN]
    before = {s: signal.getsignal(s) for s in mine}

    def ignore():
        for s in mine:
            signal.signal(s, signal.SIG_IGN)

    def stop(signum, _frame):
        ignore()
        raise Stopped(signum)

    for s in mine:
        signal.signal(s, stop)
    try:
        yield ignore
    finally:
        for s in mine:
            signal.signal(s, before[s] if before[s] is not None else signal.SIG_DFL)


def command_for(mutation: dict, run: list[str] | None) -> list[str]:
    """Pure. The words that try one mutation: its own `run` or the shared one, with its tests where
    {tests} stands. ValueError says why it cannot be tried."""
    if "run" in mutation:
        text = mutation["run"]
        if not isinstance(text, str) or "{copy}" not in text:
            raise ValueError("its own 'run' must be a command with {copy} in it")
        words = shlex.split(text)
        why = needs_shell(words)
        if why:
            raise ValueError(f"its own 'run' is run with no shell, and {why}")
    elif run:
        words = run
    else:
        raise ValueError("it has no command: name one with --run, or give it its own 'run'")
    tests = mutation.get("tests")
    takes = any("{tests}" in w for w in words)
    if tests and not takes:
        raise ValueError("it names tests and the command has no {tests} to put them in")
    if takes and not tests:
        raise ValueError("the command has {tests} and it names none")
    out: list[str] = []
    for word in words:
        if "{tests}" not in word:
            out.append(word)
        elif any(c.isspace() for c in word):
            out.append(word.replace("{tests}", shlex.join(tests)))
        else:
            out.extend(word.replace("{tests}", t) for t in tests)
    return out


def _error_line(lines: list[str]) -> str | None:
    """The line that names the Python error a run ended in, or None."""
    headers = [i for i, ln in enumerate(lines) if ln.startswith("Traceback (most recent call last):")]
    if headers:
        rest = lines[headers[-1] + 1:]
        return next((ln for ln in rest if ln and not ln[0].isspace()), lines[headers[-1]])
    return next((ln for ln in lines if re.match(r"(SyntaxError|IndentationError|TabError): ", ln)), None)


def crash_reason(said: str, failed: re.Pattern | None = None) -> str | None:
    """Pure. For a run that ended with a caught exit code: why no check failed in it, or None when one
    did. With `failed` (the pattern of a failed check's line) only such a line counts. Without it a
    run crashed when it has no line with FAIL and ended in a Python error that is not an assertion."""
    lines = said.splitlines()
    if any((failed or FAILED_LINE).search(ln) for ln in lines):
        return None
    error = _error_line(lines)
    if failed is not None:
        return error or "no line shows a failed check"
    if error is None or error.startswith("AssertionError"):
        return None
    return error


def _record(out: Path, mutation: dict, verdict: str, **more) -> None:
    rec = {**{k: mutation.get(k) for k in ("id", "file", "label")}, "verdict": verdict,
           "caught": verdict == "red", **more}
    with out.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def run_mutations(root: Path, muts: list[dict], run: list[str] | None = None, *, caught: tuple = (1,),
                  env: dict | None = None, out: Path | None = None,
                  failed: re.Pattern | None = None) -> int:
    """Copy `root`, check each command passes on the unchanged copy, then write each mutation into the
    copy, run its command, and put the file back. Exit 0 when every mutation was caught, 1 when any
    stayed green or crashed, 2 when it could not run or one was refused. `env` is the commands'
    environment (default: this process's). The copy is removed however this ends."""
    ready, refused = [], []
    for m in muts:
        why = m.get("refused")
        if why is None:
            try:
                ready.append((m, command_for(m, run)))
            except ValueError as e:
                why = str(e)
        if why is not None:
            refused.append((m, why))
    scratch = Path(tempfile.mkdtemp(prefix="mutate-"))
    copy = scratch / "wt"
    out = out or scratch / "results.jsonl"
    with _stop_signals() as ignore_stops:
        try:
            for m, why in refused:
                _record(out, m, "refused", why=why)
                print(f"REFUSED {m['id']}: {why}", flush=True)
            if not ready:
                print("REFUSED: not one mutation can be tried", file=sys.stderr)
                return 2
            return _try(root, copy, ready, refused, caught=caught, env=env, out=out, failed=failed)
        except Stopped as e:
            print(f"STOPPED by signal {e.signum}", file=sys.stderr)
            return 128 + e.signum
        finally:
            ignore_stops()
            shutil.rmtree(copy, ignore_errors=True)
            with contextlib.suppress(OSError):
                scratch.rmdir()  # only when nothing, such as the results, was written there


def _try(root: Path, copy: Path, ready: list, refused: list, *, caught: tuple, env: dict | None,
         out: Path, failed: re.Pattern | None) -> int:
    copy_tree(root, copy)
    for words in dict.fromkeys(tuple(w) for _, w in ready):
        code, said = run_command(list(words), copy, env)
        if code != 0:
            print(f"REFUSED: the unchanged copy does not pass `{shlex.join(words)}` (exit {code}), so "
                  f"a failure would prove nothing:\n{said[-1500:]}", file=sys.stderr)
            return 2
    print(f"baseline passes; {len(ready)} mutation(s), results in {out}")
    green, crashed = [], []
    for m, words in ready:
        target = copy / m["file"]
        pristine = target.read_bytes()
        target.write_bytes(pristine[:m["start"]] + m["new"].encode("utf-8") + pristine[m["end"]:])
        drop_bytecode(target)
        t0 = time.time()
        try:
            code, said = run_command(words, copy, env)
        finally:
            target.write_bytes(pristine)
            drop_bytecode(target)
        if code != 0 and code not in caught:
            print(f"STOPPED at {m['id']}: the run itself failed (exit {code}):\n{said[-800:]}",
                  file=sys.stderr)
            return 2
        secs = round(time.time() - t0)
        crash = crash_reason(said, failed) if code in caught else None
        verdict = "stayed green" if code == 0 else "crashed" if crash else "red"
        lines = [ln.strip() for ln in said.splitlines()
                 if (failed or FAILED_LINE).search(ln) or "exit " in ln][:6]
        _record(out, m, verdict, exit=code, secs=secs, lines=lines)
        line = f"{verdict.upper()} {m['id']}  {m['label']}  ({secs}s)"
        if verdict == "crashed":
            line += f": {crash[:200]} (the run failed and no check did, so this proves nothing)"
            crashed.append(m)
        elif verdict == "red":
            check = next((ln for ln in lines if (failed or FAILED_LINE).search(ln)), "")
            # a test runner names files by their path into the copy, which says nothing to a reader
            check = re.sub(rf"\S*{re.escape(copy.parent.name)}/wt/", "", check)
            line += f": {check[:200]}" if check else ""
        elif verdict == "stayed green":
            green.append(m)
        print(line, flush=True)
    diff = subprocess.run(["diff", "-rq", *[f"-x{x}" for x in EXCLUDE], str(root), str(copy)],
                          capture_output=True, text=True, env=TOOLS_ENV)
    print("the copy matches the worktree again" if not diff.stdout.strip()
          else f"THE COPY DIFFERS from the worktree:\n{diff.stdout[:500]}")
    total = len(ready) + len(refused)
    print(f"\n{len(ready) - len(green) - len(crashed)} of {total} mutation(s) were caught, "
          f"{len(green)} stayed green, {len(crashed)} crashed, {len(refused)} refused")
    for word, group in (("stayed green", green), ("crashed", crashed)):
        for m in group:
            print(f"  {word}: {m['id']}  {m['label']}")
    for m, why in refused:
        print(f"  refused: {m['id']}  {why}")
    return 1 if green or crashed else 2 if refused else 0


#: words that mean something only to a shell: the command runs with no shell, so each reaches the program as a word
SHELL_OPERATORS = {"&&", "||", ";", "|", "&"}
#: commands a shell runs itself: run as a program, each does nothing and exits 0 (macOS has /usr/bin/cd)
SHELL_BUILTINS = {"cd", "export", "source", ".", "set", "unset", "pushd", "popd"}
REDIRECT = re.compile(r"^\d*(>>?|<)(&\d+)?$")


def needs_shell(words: list[str]) -> str | None:
    """Pure. Why `words` (the --run text, split as the command will be run) needs a shell, or None.
    `cd {copy} && pytest` would run /usr/bin/cd with the rest as its words: it does nothing and exits 0,
    so the baseline passes and every mutation passes too, without one test having run."""
    if not words:
        return None
    if words[0] in SHELL_BUILTINS:
        return f"it starts with {words[0]!r}, which only a shell runs"
    for w in words:
        if w in SHELL_OPERATORS or w.endswith(";") or REDIRECT.match(w):
            return f"it holds {w!r}, which only a shell reads"
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops mutate", description=__doc__.split("\n")[0])
    ap.add_argument("worktree", type=Path)
    ap.add_argument("--run", help="the command that runs the tests, {copy} for the copy's path and "
                                  "{tests} for a mutation's own tests")
    ap.add_argument("--caught", default="1", help="exit codes that mean a test failed (default 1)")
    ap.add_argument("--failed", metavar="REGEX",
                    help="the line a failed check prints; a failed run without one crashed")
    ap.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                    help="a variable added to the command's environment (repeatable)")
    ap.add_argument("--function", action="append", default=[], metavar="FILE:NAME")
    ap.add_argument("--mutations", type=Path)
    ap.add_argument("--only", nargs="+", default=[])
    ap.add_argument("--list", action="store_true", help="print the mutations and run nothing")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    root = a.worktree.resolve()
    try:
        muts: list[dict] = []
        for spec in a.function:
            rel, _, name = spec.rpartition(":")
            muts += function_mutations(root, rel, name)
        if a.mutations:
            muts += explicit_mutations(root, a.mutations)
        caught = tuple(int(c) for c in a.caught.split(",") if c.strip())
        extra = dict(e.split("=", 1) for e in a.env)
        failed = re.compile(a.failed) if a.failed else None
    except (ValueError, OSError, SyntaxError, re.error) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    if a.only:
        muts = [m for m in muts if m["id"] in a.only]
    if not muts:
        print("REFUSED: no mutations (name a --function or a --mutations file)", file=sys.stderr)
        return 2
    if a.list:
        for m in muts:
            print(f"{m['id']}\t{m['label']}" + (f"\tREFUSED: {m['refused']}" if "refused" in m else ""))
        return 0
    own = all("run" in m or "refused" in m for m in muts)
    if (not a.run and not own) or (a.run and "{copy}" not in a.run):
        print("REFUSED: name the command that runs the tests with --run, with {copy} in it",
              file=sys.stderr)
        return 2
    if 0 in caught:
        print("REFUSED: exit 0 is a pass, never a caught mutation", file=sys.stderr)
        return 2
    run = shlex.split(a.run) if a.run else None
    why = needs_shell(run or [])
    if why:
        print(f"REFUSED: --run is run with no shell, and {why}. Wrap it: --run 'bash -c \"...\"'",
              file=sys.stderr)
        return 2
    return run_mutations(root, muts, run, caught=caught, env=dict(os.environ, **extra), out=a.out,
                         failed=failed)


if __name__ == "__main__":
    raise SystemExit(main())
