"""How a hook that judges a call says that it could not (`ends`, for its `main`).

A hook that breaks must never stop all work, so on its own it lets the call go on. When it says nothing about it,
that looks exactly like a call it judged and found nothing in. So every judging hook ends the same way:

    @ending.ends
    def main(argv=None) -> int:
        payload = json.load(sys.stdin)          # no try around it
        ...

An error nobody expected gives an `Unjudged`, which is the exit code 0 for a hook that runs alone. The hook chain
(`claude_ops.hooks.chain`) knows it, leaves a note, and refuses the calls the hook's `when_broken` names. `kind` names
such an error by its type, with the file and the line where it was raised for the note.

`fault` is for something the hook can go on without, a rule whose pattern does not compile for example. The hook
judges the call with all it has. When that refuses nothing, the call counts as not judged.

Some of these programs also answer a person or a script (`plain_voice --file`, `public_voice --terms`). There
nobody reads a note, and 0 would mean "checked" or "this is the whole list". `ends(by_hand=...)` names the words
that ask for such an answer. An error then leaves the program as it is, and a `fault` is printed and exits 1."""
from __future__ import annotations

import contextlib
import functools
import os
import re
import sys
from collections.abc import Callable
from importlib.machinery import ModuleSpec
from types import FrameType

_fault: str | None = None


class Kind(str):
    """The name of an error's type, and `where` it was raised, as "file.py:12" or "" when that is not known. It compares
    and prints as the bare name, and only the note of the hook chain adds the place."""
    where: str = ""


def kind(error: BaseException, below: int = 0) -> Kind:
    """The kind of `error`. The place is the deepest line inside this package, else the deepest line of all, because a
    line of the standard library says little about the input that broke it. Only code loaded from a file counts.
    `below` leaves out that many of the outermost lines, for a caller that only runs somebody else's code. Nothing else
    of the error is read, because its message and the values around it can hold the call. Never raises."""
    said = Kind(type(error).__name__)
    with contextlib.suppress(Exception):
        tb, place = error.__traceback__, None
        for _ in range(below):
            tb = tb.tb_next or tb if tb else None
        inside = False
        while tb is not None:
            file, module = tb.tb_frame.f_code.co_filename, _module_of(tb.tb_frame)
            ours = module is not None and module.partition(".")[0] == __name__.partition(".")[0]
            if ours or (module and not inside):
                place, inside = (file, tb.tb_lineno), ours
            tb = tb.tb_next
        if place and isinstance(place[1], int):
            said.where = f"{re.sub(r'[^A-Za-z0-9_.-]', '_', os.path.basename(place[0]))[:60]}:{place[1]}"
    return said


def _module_of(frame: FrameType) -> str | None:
    """The name of the module this frame's code belongs to, or None when the import system did not load that code from
    the file it names. Code made by `compile` can carry any words as its file name, also words of the call. The name is
    the spec's, because a module run with `-m` is called __main__."""
    spec = frame.f_globals.get("__spec__")
    known = isinstance(spec, ModuleSpec) and spec.has_location and spec.origin == frame.f_code.co_filename
    return spec.name if known else None


class Unjudged(int):
    """The exit code 0 of a hook that could not judge the call, and the kind of error (`why`), never the call's text."""
    why: str

    def __new__(cls, why: str) -> Unjudged:
        self = super().__new__(cls, 0)
        self.why = why
        return self


def fault(why: str) -> None:
    """Something of the hook's own is missing for this call. Only the first is kept. `why` must hold no text of the call."""
    global _fault
    _fault = _fault or why


def faulted() -> bool:
    """Whether something of the hook's own is missing for this call, so that an answer of it would count as not judged."""
    return _fault is not None


def unread(error: Exception, path: str, default: str | None = None) -> None:
    """The settings file at `path` could not be read. No file at the place a hook looks by itself (`default`) only
    means that nobody wrote one, and every other failure is a `fault`."""
    absent = isinstance(error, FileNotFoundError) and default and os.path.expanduser(path) == os.path.expanduser(default)
    if not absent:
        fault(f"its settings cannot be read - {type(error).__name__}")


def mapping(data: object) -> dict:
    """`data`, the content of a settings file, which has to be an object. A ValueError when it is anything else, as
    for a file that is no JSON, since a list in its place reads as settings without a single rule."""
    if not isinstance(data, dict):
        raise ValueError("no object")
    return data


def ends(main: Callable[..., int] | None = None, *, by_hand: tuple[str, ...] = ()) -> Callable[..., int]:
    """The end of a judging hook: its exit code, or an `Unjudged` when it broke or missed something of its own and
    refused nothing. With one of the words `by_hand` among its arguments nobody asks about a call."""
    if main is None:
        return functools.partial(ends, by_hand=by_hand)

    @functools.wraps(main)
    def ended(*args, **kwargs) -> int:
        global _fault
        _fault = None
        words = args[0] if args and args[0] is not None else sys.argv[1:]
        if by_hand and any(w in by_hand for w in words):
            rc = main(*args, **kwargs)
            if _fault and not rc:
                print(f"Not complete: {_fault}.", file=sys.stderr)
                return 1
            return rc
        try:
            rc = main(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - the one place where a judging hook catches what it did not expect
            return Unjudged(kind(e, below=1))
        return Unjudged(_fault) if _fault and not rc else rc
    return ended
