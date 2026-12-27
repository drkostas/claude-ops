"""Run one function in a process of its own and give back its answer.

Python runs one thread at a time. So a server that reads gigabytes in one of its threads slows every
other thread, also the ones that only wait for a database: each time one of them wants to go on, it
waits for the reader to let go. The same read in another process costs those threads nothing.

`call` starts a Python that imports the function, runs it once and ends. The arguments and the answer
travel as JSON, so both must be plain data (text, numbers, lists, dicts), and a tuple comes back as a
list. The child finds the same modules as the caller, since it gets the caller's `sys.path`, and it
reads no PYTHON* variable and no file from the current folder.

    rows = apart.call("claude_ops.messages:search", {"transcripts": paths, "grep": "backup"}, limit_s=60)

A child that takes longer than `limit_s` is ended and `TimedOut` is raised. A function that raises, a
child that dies and an answer that is not JSON raise `Failed`, with the reason. So an answer is always
the function's own, and never an empty one standing in for a read that failed. A child whose caller has
died ends within a few seconds.

Starting a Python costs about 0.08 seconds of processor time, and on a very busy machine it can wait two
seconds for its turn, so this is for work that takes longer than that. How many run at once is the caller's to limit, with a
`threading.BoundedSemaphore` for example.
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Mapping

#: seconds between two looks of a child at whether its caller is still there
ORPHAN_CHECK_S = 2.0
_BOOT = ("import json, sys; sys.path[:] = json.loads(sys.argv[1]); "
         "from claude_ops import apart; apart._child(sys.argv[2], int(sys.argv[3]))")


class Failed(RuntimeError):
    """The function gave no answer: it raised, its process died, or its answer was not JSON."""


class TimedOut(Failed, TimeoutError):
    """The process was still running at its limit and was ended."""


def _argv(target: str) -> list[str]:
    # -I: no PYTHON* variable and no current folder decides what is imported. The caller's own list does
    paths = [os.path.abspath(p) if p else os.getcwd() for p in sys.path]
    utf8 = ["-X", "utf8"] if sys.flags.utf8_mode else []
    return [sys.executable, "-I", *utf8, "-c", _BOOT, json.dumps(paths), target, str(os.getpid())]


def call(target: str, args: Mapping, *, limit_s: float | None = None, env: Mapping[str, str] | None = None):
    """The answer of the function `target` ("package.module:function") called with the keyword arguments
    `args`, run in a process of its own. `env` is the whole environment of that process (None: this one's).
    With `limit_s`, a process still running after that many seconds is ended and TimedOut is raised."""
    if ":" not in target:
        raise ValueError(f"{target!r} is not \"package.module:function\"")
    given = json.dumps(dict(args)).encode()
    try:
        done = subprocess.run(_argv(target), input=given, capture_output=True, timeout=limit_s,
                              check=False, env=None if env is None else dict(env))
    except subprocess.TimeoutExpired:
        raise TimedOut(f"{target} was still running after {limit_s:g} s and was ended") from None
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        last = (done.stderr.decode("utf-8", errors="replace").strip().splitlines() or ["it said nothing"])[-1]
        raise Failed(f"{target} gave no answer (exit {done.returncode}): {last[:300]}") from None
    if "failed" in answer:
        raise Failed(f"{target} failed: {answer['failed']}")
    return answer["answer"]


def _end_with(parent: int, every_s: float = ORPHAN_CHECK_S) -> None:
    """End this process once `parent` is no longer its parent, so a caller that died leaves no reader."""
    while os.getppid() == parent:
        time.sleep(every_s)
    os._exit(1)


def _child(target: str, parent: int) -> None:
    """The other side of `call`: read the arguments, run the function, write its answer."""
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)           # what the function prints must not land in the middle of the answer
    threading.Thread(target=_end_with, args=(parent,), daemon=True).start()
    given = json.loads(sys.stdin.buffer.read())
    try:
        module, _, name = target.partition(":")
        answer = {"answer": getattr(importlib.import_module(module), name)(**given)}
        said = json.dumps(answer)
    except Exception as e:  # noqa: BLE001 - the caller gets the reason, whatever it is
        said = json.dumps({"failed": f"{type(e).__name__}: {e}"})
    with out:
        out.write(said.encode())
