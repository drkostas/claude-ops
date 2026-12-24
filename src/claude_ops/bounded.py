"""bounded: end a block of database reads after a time, and give the connection back exactly as it was.

A program that reads from a database it shares with other work often wants one group of reads to end
after a few seconds, so a slow read cannot hold the whole request. The usual way is to set
`statement_timeout` for the group and set it back afterwards. Three things go wrong with that, and
this module is the one place that handles them.

1. A limit the connection already holds can be loosened. A connection opened with a 20 second limit
   that enters a block of 40 seconds would run its reads at 40. Here the smaller of the two applies.
2. The old value is easy to lose. A block that sets the limit for the rest of the transaction, and
   does not return it before the transaction ends, leaves every later statement under the block's
   limit. Here the value held before is read first and written back before the block ends.
3. A cancelled read breaks the caller's transaction. In Postgres a statement that fails inside a
   transaction fails every statement after it. Here the block runs inside a savepoint (or a
   transaction of its own, on a connection in autocommit mode), so a cancelled read ends the block and
   leaves the caller's transaction usable.

    from claude_ops.bounded import bounded
    import psycopg

    try:
        with bounded(conn, 40):
            rows = conn.execute("SELECT ... FROM a_slow_view").fetchall()
    except psycopg.errors.QueryCanceled:
        rows = None        # the block ended the read; the connection and its transaction go on

Let the error leave the block. An error caught inside it leaves the savepoint failed, and the block
then raises `InFailedSqlTransaction` on its way out.

THE LIMIT IS EACH STATEMENT'S, UNLESS THE BLOCK SAYS `whole=True`. A block of twenty reads under a limit
of 4 seconds can take 80, because Postgres counts each statement alone. A page that has to answer in time
means the block:

    with bounded(conn, 4, whole=True):
        rows = [conn.execute(q).fetchall() for q in many]

Every statement of such a block runs under what is left of its seconds, also a statement of a function the
block calls with the same connection. The limit is written again only once a tenth of the seconds has
passed since it was last written, so a quick block sends no statement more than a plain one, and a slow one
ends at most a tenth late. When nothing is left, the next statement is ended by Postgres with the same
error as any other cancelled read. Only statements are counted. Work in Python between two of them is seen
when the next one starts. A cursor made before the block keeps the limit of a plain block, each statement
alone, so make the cursors of a whole block inside it. A cursor with a name (`conn.cursor("x")`) comes from
psycopg's own class for those and does not ask what is left, so it runs under the limit written last.

Only `statement_timeout` is read and written. `lock_timeout`, `idle_in_transaction_session_timeout`
and every other setting are left alone. Blocks can be nested: the inner block runs at the smaller of
its own limit and the one it finds, and the outer limit is back when it ends.

It needs a connection with a `transaction()` method that opens a transaction or a savepoint, as
psycopg 3 has. Nothing is imported, so claude-ops stays without dependencies.

A driver refuses to commit inside a block. A function that ends a read-only transaction before slow
work outside the database has to run outside the block.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

# Postgres refuses a statement_timeout above this many milliseconds.
MAX_MS = 2147483647
# The part of a whole block's seconds that may pass before its limit is written again.
SLACK = 0.1
# Every way a cursor of psycopg 3 sends a statement.
SENDS = ("execute", "executemany", "stream", "copy")


def limit_ms(seconds):
    """The block's limit in whole milliseconds, at least 1. Refuses what is not a positive finite number
    of seconds that Postgres accepts, because a limit of 0 would mean no limit at all."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValueError(f"bounded wants a number of seconds, got {seconds!r}")
    try:
        ms = int(round(seconds * 1000))
    except (ValueError, OverflowError):      # not a number (nan) or too large to count (inf)
        raise ValueError(f"bounded wants a finite number of seconds, got {seconds!r}") from None
    if ms < 1 or ms > MAX_MS:
        raise ValueError(
            f"bounded wants a number of seconds from 0.001 to {MAX_MS / 1000:.0f}, got {seconds!r} "
            f"(a limit of 0 means no limit in Postgres, so it is refused)")
    return ms


class _Left:
    """What is left of a whole block's seconds, written as the statement limit before a statement that
    would otherwise run past them."""

    def __init__(self, conn, plain, ms, clock):
        self.conn, self.plain, self.ms, self.clock = conn, plain, ms, clock
        self.start = self.written = clock()
        self.over = False       # the block has ended, and a cursor kept from it is a plain one from then on

    def again(self):
        """The limit on the connection is no longer the one written here: write it before the next statement."""
        self.written = None

    def tighten(self):
        if self.over:
            return
        now = self.clock()
        if self.written is not None and (now - self.written) * 1000 < self.ms * SLACK:
            return
        left = int(self.ms - (now - self.start) * 1000)
        with self.plain(self.conn) as c:
            # never looser than what is there, which can be the limit of a block inside this one
            c.execute("SELECT set_config('statement_timeout', least(nullif(setting::bigint, 0), %s)::text || 'ms', true) "
                      "FROM pg_settings WHERE name = 'statement_timeout'", (max(left, 1),))
            self.written = now
            if left < 1:
                c.execute("SELECT pg_sleep(1)")     # nothing is left: Postgres ends this one, with its own error

    def cursors(self):
        """The connection's cursor class, with each way to send a statement asking what is left first."""
        left, plain = self, self.plain

        def asking(name):
            def send(cursor, *args, **kwargs):
                left.tighten()
                return getattr(plain, name)(cursor, *args, **kwargs)
            return send
        return type(plain.__name__, (plain,), {"_left": left, **{n: asking(n) for n in SENDS if hasattr(plain, n)}})


@contextmanager
def bounded(conn, seconds, *, whole=False, clock=time.monotonic):
    """Run the block under a statement time limit of `seconds`, or under the limit the connection
    already holds when that is smaller. With `whole`, all statements of the block together have those
    seconds. The limit held before is written back before the block ends, on every way out of it but
    an error, where the rolled-back savepoint puts it back itself."""
    if not callable(getattr(conn, "transaction", None)):
        raise TypeError(
            "bounded needs a connection with a transaction() method that opens a transaction or a "
            f"savepoint, as psycopg 3 has; got {type(conn).__name__}")
    ms = limit_ms(seconds)
    if whole and not isinstance(getattr(conn, "cursor_factory", None), type):
        raise TypeError("a whole block needs a connection whose cursor_factory is a class, as psycopg 3 has; "
                        f"got {type(conn).__name__}")
    plain = getattr(conn, "cursor_factory", None)
    try:
        with conn.transaction():
            with conn.cursor() as c:
                c.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout'")
                held = c.fetchone()[0]      # in milliseconds, and 0 when the connection holds no limit
                c.execute("SELECT set_config('statement_timeout', %s, true)",
                          (f"{held if held and held < ms else ms}ms",))
            if whole:
                left = _Left(conn, plain, ms, clock)
                conn.cursor_factory = left.cursors()
            try:
                yield
            finally:
                if whole:
                    conn.cursor_factory, left.over = plain, True
            with conn.cursor() as c:        # before the savepoint is released, which keeps a local setting
                c.execute("SELECT set_config('statement_timeout', %s, true)", (f"{held}ms",))
    finally:
        # the limit is again the one from before this block, which a whole block around it wrote earlier
        around = getattr(plain, "_left", None)
        if around is not None:
            around.again()
