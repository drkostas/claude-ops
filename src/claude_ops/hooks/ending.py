"""How a hook that judges a call says that it could not (`ends`, for its `main`).

A hook that breaks must never stop all work, so on its own it lets the call go on. When it says nothing about it,
that looks exactly like a call it judged and found nothing in. So every judging hook ends the same way:

    @ending.ends
    def main(argv=None) -> int:
        payload = json.load(sys.stdin)          # no try around it
        ...

An error nobody expected gives an `Unjudged`, which is the exit code 0 for a hook that runs alone. The hook chain
(`claude_ops.hooks.chain`) knows it, leaves a note, and refuses the calls the hook's `when_broken` names.

`fault` is for something the hook can go on without, a rule whose pattern does not compile for example. The hook
judges the call with all it has. When that refuses nothing, the call counts as not judged.

`aside` is for a second, closer reading that failed after the first one had found a reason to refuse. The refusal
stands, and the exit code is a `Refused` that carries what failed, so the chain can leave a note about it.

Some of these programs also answer a person or a script (`plain_voice --file`, `public_voice --terms`). There
nobody reads a note, and 0 would mean "checked" or "this is the whole list". `ends(by_hand=...)` names the words
that ask for such an answer. An error then leaves the program as it is, and a `fault` is printed and exits 1."""
from __future__ import annotations

import functools
import os
import sys
from collections.abc import Callable

_fault: str | None = None
_aside: str | None = None


class Refused(int):
    """The exit code of a hook that refused the call by its first reading, since the closer one failed (`aside`)."""
    aside: str

    def __new__(cls, rc: int, aside: str) -> Refused:
        self = super().__new__(cls, rc)
        self.aside = aside
        return self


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


def aside(why: str) -> None:
    """The closer reading of a call that is about to be refused failed. `why` must hold no text of the call."""
    global _aside
    _aside = _aside or why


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
        global _fault, _aside
        _fault = _aside = None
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
            return Unjudged(type(e).__name__)
        if rc and _aside:
            return Refused(rc, _aside)
        return Unjudged(_fault) if _fault and not rc else rc
    return ended
