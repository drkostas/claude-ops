"""same_ask — a request sent again is the same request, not a second one.

A caller that gets no answer in time does not know whether its request was carried out. Sent again, it
may be done twice. Given up, it may never be done. The usual cure is a key: the caller makes one for each
request, sends the same key when it asks again, and the server answers a key it has seen with the answer
of the first. The key travels in the `Idempotency-Key` header (`HEADER`), the name of the IETF draft.

The caller's half asks once more by itself, and only when the first answer never came:

    key = same_ask.new_key()
    got = same_ask.once_more(lambda: post("/orders", order, headers={same_ask.HEADER: key}), timed_out)

The server's half is one `Asks` for the whole process:

    ask = ASKS.begin(key, about=("/orders", digest(body)))
    if not ask.first:
        return ask.wait(60)             # the first one's answer, also when it is still being worked out
    with ask:                           # however this ends, those who wait are let go
        answer = place(order)
        ask.answer(answer)

A key that comes back with another `about` is a caller's mistake and raises `OtherAsk`. `ask.wait` raises
`StillRunning` when the first one takes longer than that, and `NoAnswer` when it ended without one, such as
by an error. Answers are kept in memory for `keep_s` seconds after their request ended, and at most `most`
of them, so a server that was restarted knows no key from before. Work that must hold across a restart
needs the key where the work itself is recorded, such as a unique column.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, TypeVar

HEADER = "Idempotency-Key"
#: a longer key is not one, and is refused rather than kept
KEY_MAX = 200

T = TypeVar("T")


class OtherAsk(ValueError):
    """This key was used for another request."""


class StillRunning(TimeoutError):
    """The first request with this key has not ended yet."""


class NoAnswer(RuntimeError):
    """The first request with this key ended without an answer."""


def new_key() -> str:
    return str(uuid.uuid4())


def once_more(send: Callable[[], T], unanswered: Callable[[T], bool]) -> T:
    """What `send()` answers, asked a second time when `unanswered` says that the first got none. Both calls must
    carry the same key, so `send` is made with it. An answer of any other kind, a refusal too, is not asked again."""
    got = send()
    return send() if unanswered(got) else got


class Ask:
    """One request, as its first caller (`first`) or as one that came again with its key."""

    def __init__(self, first: bool, shared: dict[str, Any], clock: Callable[[], float]):
        self.first, self._shared, self._clock = first, shared, clock

    def answer(self, value: Any) -> None:
        """What was answered. The first one stands, so a handler that answers and then fails keeps its answer."""
        if self.first and "value" not in self._shared:
            self._shared["value"] = value

    def end(self) -> None:
        """The request is over, with or without an answer."""
        if self.first and not self._shared["over"].is_set():
            self._shared["ended"] = self._clock()
            self._shared["over"].set()

    def wait(self, timeout: float | None = None) -> Any:
        if not self._shared["over"].wait(timeout):
            raise StillRunning("the first request with this key still runs")
        if "value" not in self._shared:
            raise NoAnswer("the first request with this key ended without an answer")
        return self._shared["value"]

    def __enter__(self) -> "Ask":
        return self

    def __exit__(self, *exc: object) -> None:
        self.end()


class Asks:
    """The requests a server has in hand and those that ended a short time ago, by their keys."""

    def __init__(self, *, keep_s: float = 600.0, most: int = 500, clock: Callable[[], float] = time.monotonic):
        self._keep_s, self._most, self._clock = keep_s, most, clock
        self._lock, self._held = threading.Lock(), {}      # type: ignore[var-annotated]

    def begin(self, key: str, about: Any = None) -> Ask:
        """The request with this key. `about` is what it asks for, anything that can be compared."""
        if not key or len(key) > KEY_MAX:
            raise ValueError(f"a key is 1 to {KEY_MAX} characters")
        with self._lock:
            self._forget()
            held = self._held.get(key)
            if held is not None:
                if held["about"] != about:
                    raise OtherAsk("this key was used for another request")
                return Ask(False, held, self._clock)
            held = self._held[key] = {"about": about, "over": threading.Event(), "ended": None}
            return Ask(True, held, self._clock)

    def state(self, key: str) -> str | None:
        """"running", "ended", or None for a key this process does not know."""
        with self._lock:
            held = self._held.get(key)
        return None if held is None else "ended" if held["over"].is_set() else "running"

    def _forget(self) -> None:
        # one that still runs is never forgotten, or the request sent again would be carried out beside it
        ended = sorted((h["ended"], k) for k, h in self._held.items() if h["ended"] is not None)
        old = self._clock() - self._keep_s
        extra = len(ended) - self._most
        for n, (at, k) in enumerate(ended):
            if at <= old or n < extra:
                del self._held[k]
