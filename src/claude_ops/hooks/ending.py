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
judges the call with all it has. When that refuses nothing, the call counts as not judged."""
from __future__ import annotations

import functools
import os
from collections.abc import Callable

_fault: str | None = None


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


def unread(error: Exception, path: str, default: str | None = None) -> None:
    """The settings file at `path` could not be read. No file at the place a hook looks by itself (`default`) only
    means that nobody wrote one, and every other failure is a `fault`."""
    absent = isinstance(error, FileNotFoundError) and default and os.path.expanduser(path) == os.path.expanduser(default)
    if not absent:
        fault(f"its settings cannot be read - {type(error).__name__}")


def ends(main: Callable[..., int]) -> Callable[..., int]:
    """The end of a judging hook: its exit code, or an `Unjudged` when it broke or missed something of its own and
    refused nothing."""
    @functools.wraps(main)
    def ended(*args, **kwargs) -> int:
        global _fault
        _fault = None
        try:
            rc = main(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - the one place where a judging hook catches what it did not expect
            return Unjudged(type(e).__name__)
        return Unjudged(_fault) if _fault and not rc else rc
    return ended
