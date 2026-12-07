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

Only `statement_timeout` is read and written. `lock_timeout`, `idle_in_transaction_session_timeout`
and every other setting are left alone. Blocks can be nested: the inner block runs at the smaller of
its own limit and the one it finds, and the outer limit is back when it ends.

It needs a connection with a `transaction()` method that opens a transaction or a savepoint, as
psycopg 3 has. Nothing is imported, so claude-ops stays without dependencies.

A driver refuses to commit inside a block. A function that ends a read-only transaction before slow
work outside the database has to run outside the block.
"""
from __future__ import annotations

from contextlib import contextmanager

# Postgres refuses a statement_timeout above this many milliseconds.
MAX_MS = 2147483647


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


@contextmanager
def bounded(conn, seconds):
    """Run the block under a statement time limit of `seconds`, or under the limit the connection
    already holds when that is smaller. The limit held before is written back before the block ends,
    on every way out of it but an error, where the rolled-back savepoint puts it back itself."""
    if not callable(getattr(conn, "transaction", None)):
        raise TypeError(
            "bounded needs a connection with a transaction() method that opens a transaction or a "
            f"savepoint, as psycopg 3 has; got {type(conn).__name__}")
    ms = limit_ms(seconds)
    with conn.transaction():
        with conn.cursor() as c:
            c.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout'")
            held = c.fetchone()[0]      # in milliseconds, and 0 when the connection holds no limit
            c.execute("SELECT set_config('statement_timeout', %s, true)",
                      (f"{held if held and held < ms else ms}ms",))
        yield
        with conn.cursor() as c:        # before the savepoint is released, which keeps a local setting
            c.execute("SELECT set_config('statement_timeout', %s, true)", (f"{held}ms",))
