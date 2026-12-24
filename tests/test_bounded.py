"""Tests for claude_ops.bounded.

The first group uses a stand-in connection that records every statement, so it needs no database. The
second group runs against a real Postgres when CLAUDE_OPS_TEST_PG names a throwaway database (a
connection string), and is skipped otherwise.
"""
import os
import time

import pytest

from claude_ops.bounded import bounded, limit_ms


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.log.append(("sql", sql, params))

    def fetchone(self):
        return (self.conn.held,)


class FakeTransaction:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.log.append(("begin",))
        return self

    def __exit__(self, kind, value, tb):
        self.conn.log.append(("rollback",) if kind else ("release",))
        return False


class FakeConn:
    """Answers the limit read with `held` (milliseconds) and notes everything it is asked."""

    def __init__(self, held=0):
        self.held = held
        self.log = []

    def transaction(self):
        return FakeTransaction(self)

    def cursor(self):
        return FakeCursor(self)

    def sets(self):
        return [p[0] for kind, sql, p in (e for e in self.log if e[0] == "sql") if p]


def test_the_statements_come_in_the_order_that_keeps_the_old_limit_safe():
    conn = FakeConn(held=1234)
    with bounded(conn, 40):
        conn.log.append(("body",))
    kinds = [e[0] if e[0] != "sql" else ("read" if "pg_settings" in e[1] else "set") for e in conn.log]
    assert kinds == ["begin", "read", "set", "body", "set", "release"]


@pytest.mark.parametrize("held, seconds, applied", [
    (0, 40, "40000ms"),         # nothing held: the block's limit applies
    (20000, 40, "20000ms"),     # a smaller limit is held: it stays, the block never loosens it
    (100000, 40, "40000ms"),    # a larger one is held: the block tightens it
    (40000, 40, "40000ms"),     # an equal one
])
def test_the_smaller_of_the_two_limits_applies(held, seconds, applied):
    conn = FakeConn(held=held)
    with bounded(conn, seconds):
        pass
    assert conn.sets()[0] == applied


@pytest.mark.parametrize("held", [0, 1234, 72000, 3600000])
def test_what_the_connection_held_is_written_back_before_the_block_ends(held):
    conn = FakeConn(held=held)
    with bounded(conn, 40):
        pass
    assert conn.sets()[-1] == f"{held}ms"
    assert conn.log[-1] == ("release",)          # and it was the last thing before the savepoint went


def test_an_error_leaves_the_block_unchanged_and_rolls_the_savepoint_back():
    conn = FakeConn(held=1234)
    with pytest.raises(KeyError):
        with bounded(conn, 40):
            raise KeyError("from the body")
    assert conn.log[-1] == ("rollback",)
    assert len(conn.sets()) == 1                 # no write-back statement: the rollback puts it back


def test_only_statement_timeout_is_touched():
    conn = FakeConn(held=5000)
    with bounded(conn, 1):
        pass
    statements = [e[1] for e in conn.log if e[0] == "sql"]
    assert len(statements) == 3
    assert all("statement_timeout" in s for s in statements)
    assert not any(word in s for s in statements for word in ("lock_timeout", "idle_in_transaction"))


def test_a_connection_with_no_transaction_method_is_refused_by_name():
    class Bare:
        pass
    with pytest.raises(TypeError, match=r"transaction\(\).*Bare"):
        with bounded(Bare(), 5):
            pass


@pytest.mark.parametrize("seconds", [0, -1, 0.0004, float("nan"), float("inf"), 2147484, "5", None, True])
def test_a_limit_that_is_not_a_positive_number_postgres_accepts_is_refused(seconds):
    with pytest.raises(ValueError, match="seconds"):
        limit_ms(seconds)
    with pytest.raises(ValueError):
        with bounded(FakeConn(), seconds):
            pass


@pytest.mark.parametrize("seconds, ms", [(0.001, 1), (0.0006, 1), (1, 1000), (1.5, 1500), (2147483.647, 2147483647)])
def test_the_edges_that_are_accepted(seconds, ms):
    assert limit_ms(seconds) == ms


# ---- against a real Postgres -------------------------------------------------------------------

DSN = os.environ.get("CLAUDE_OPS_TEST_PG")
needs_pg = pytest.mark.skipif(not DSN, reason="set CLAUDE_OPS_TEST_PG to a throwaway database to run these")


@pytest.fixture
def pg():
    psycopg = pytest.importorskip("psycopg")
    conn = psycopg.connect(DSN, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


def held_ms(conn):
    return conn.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout'").fetchone()[0]


@needs_pg
def test_a_slow_read_is_ended_on_an_autocommit_connection_and_the_limit_comes_back(pg):
    import psycopg
    with pytest.raises(psycopg.errors.QueryCanceled):
        with bounded(pg, 0.3):
            pg.execute("SELECT pg_sleep(2)")
    assert held_ms(pg) == 0
    assert pg.execute("SELECT 1").fetchone() == (1,)


@needs_pg
def test_a_later_statement_is_not_held_to_the_blocks_limit(pg):
    with bounded(pg, 0.2):
        pass
    pg.execute("SELECT pg_sleep(0.6)")           # longer than the block's limit, and it finishes


@needs_pg
@pytest.mark.parametrize("held, block, inside", [(1234, 40, 1234), (72000, 40, 40000), (72000, 100, 72000), (0, 40, 40000)])
def test_the_limit_inside_is_the_smaller_and_the_one_held_is_back_after(pg, held, block, inside):
    pg.execute(f"SET statement_timeout = {held}")
    with bounded(pg, block):
        assert held_ms(pg) == inside
    assert held_ms(pg) == held


@needs_pg
def test_blocks_nest_and_each_end_restores_what_it_found(pg):
    seen = []
    with bounded(pg, 40):
        seen.append(held_ms(pg))
        with bounded(pg, 10):
            seen.append(held_ms(pg))
        seen.append(held_ms(pg))
        with bounded(pg, 100):                   # an inner block never loosens the outer one
            seen.append(held_ms(pg))
    seen.append(held_ms(pg))
    assert seen == [40000, 10000, 40000, 40000, 0]


@needs_pg
def test_a_cancelled_read_leaves_the_callers_transaction_usable(pg):
    import psycopg
    pg.execute("CREATE TEMP TABLE kept (n int)")
    with pg.transaction():
        pg.execute("INSERT INTO kept VALUES (1)")
        with pytest.raises(psycopg.errors.QueryCanceled):
            with bounded(pg, 0.2):
                pg.execute("SELECT pg_sleep(2)")
        pg.execute("INSERT INTO kept VALUES (2)")      # the transaction went on
    assert pg.execute("SELECT count(*) FROM kept").fetchone() == (2,)
    assert held_ms(pg) == 0


@needs_pg
def test_an_error_from_the_body_puts_the_limit_back(pg):
    pg.execute("SET statement_timeout = 1234")
    with pytest.raises(ZeroDivisionError):
        with bounded(pg, 40):
            1 / 0
    assert held_ms(pg) == 1234


@needs_pg
def test_the_idle_limit_is_not_touched(pg):
    pg.execute("SET idle_in_transaction_session_timeout = 120000")
    with bounded(pg, 5):
        inside = pg.execute("SELECT setting::bigint FROM pg_settings "
                            "WHERE name = 'idle_in_transaction_session_timeout'").fetchone()[0]
    assert inside == 120000


@needs_pg
def test_an_error_caught_inside_the_block_is_reported_when_the_block_ends(pg):
    """The case the docstring names: catching the cancelled read inside leaves the savepoint failed."""
    import psycopg
    with pytest.raises(psycopg.errors.InFailedSqlTransaction):
        with bounded(pg, 0.2):
            try:
                pg.execute("SELECT pg_sleep(2)")
            except psycopg.errors.QueryCanceled:
                pass
    assert held_ms(pg) == 0


def test_a_whole_block_needs_a_cursor_class_and_says_so():
    with pytest.raises(TypeError, match="cursor_factory"):
        with bounded(FakeConn(), 4, whole=True):
            pass


LIMIT = "SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout'"


def copied(c):
    with c.copy(f"COPY ({LIMIT}) TO STDOUT") as rows:
        return int(b"".join(bytes(r) for r in rows))


def asked(pg):
    """The statements a connection sends from now on, by a cursor class that notes them."""
    seen, plain = [], pg.cursor_factory

    class Noted(plain):
        def execute(self, query, *args, **kwargs):
            seen.append(str(query))
            return super().execute(query, *args, **kwargs)
    pg.cursor_factory = Noted
    return seen


@needs_pg
@pytest.mark.parametrize("whole, reads", [(False, 6), (True, 3)])
def test_a_whole_block_ends_after_its_seconds_where_a_plain_one_goes_on(pg, whole, reads):
    """Six reads of 0.3 seconds under 0.75 seconds: each alone is inside the limit, all of them are not."""
    import psycopg
    done, started = 0, time.monotonic()
    try:
        with bounded(pg, 0.75, whole=whole):
            for _ in range(6):
                pg.execute("SELECT pg_sleep(0.3)")
                done += 1
        ended = False
    except psycopg.errors.QueryCanceled:
        ended = True
    took = time.monotonic() - started
    assert ended is whole and done < reads if whole else done == reads, (done, took)
    assert not whole or took < 1.5
    assert held_ms(pg) == 0 and pg.execute("SELECT 1").fetchone() == (1,)


@needs_pg
def test_a_whole_block_with_nothing_left_ends_at_its_next_statement(pg):
    """A clock of the test's own, so the time passes in Python alone and no statement is slow."""
    import psycopg
    now = [100.0]
    with pytest.raises(psycopg.errors.QueryCanceled):
        with bounded(pg, 4, whole=True, clock=lambda: now[0]):
            assert pg.execute("SELECT 1").fetchone() == (1,)
            now[0] += 4.1
            pg.execute("SELECT 2")
    assert held_ms(pg) == 0


@needs_pg
def test_a_quick_whole_block_sends_no_statement_more_and_a_slow_one_writes_what_is_left(pg):
    now = [100.0]
    plain_factory = pg.cursor_factory
    seen = asked(pg)
    noted = pg.cursor_factory
    with bounded(pg, 4, whole=True, clock=lambda: now[0]):
        for _ in range(5):
            pg.execute("SELECT 1")
        assert len(seen) == 2 + 5                # the read and the write of the limit, and the five
        now[0] += 1.5
        assert held_ms(pg) == 2500               # what is left of the four seconds
    assert pg.cursor_factory is noted and held_ms(pg) == 0
    pg.cursor_factory = plain_factory


@needs_pg
@pytest.mark.parametrize("send", [
    lambda c: c.execute(LIMIT).fetchone()[0],
    lambda c: c.executemany(LIMIT + " AND %s", [(True,)], returning=True) or c.fetchone()[0],
    lambda c: list(c.stream(LIMIT))[0][0],
    copied,
], ids=["execute", "executemany", "stream", "copy"])
def test_each_way_to_send_a_statement_runs_under_what_is_left(pg, send):
    now = [100.0]
    with bounded(pg, 4, whole=True, clock=lambda: now[0]):
        now[0] += 1.5
        with pg.cursor() as c:
            assert send(c) == 2500


@needs_pg
def test_a_whole_block_never_loosens_a_limit_held_before_or_set_inside(pg):
    now = [100.0]
    pg.execute("SET statement_timeout = 1000")
    with bounded(pg, 4, whole=True, clock=lambda: now[0]):
        now[0] += 1
        assert held_ms(pg) == 1000               # three seconds are left, and one statement still has one
        with bounded(pg, 0.5):
            now[0] += 1
            assert held_ms(pg) == 500            # the inner block's own limit
        now[0] += 1.5
        assert held_ms(pg) == 500                # what is left of the four seconds
    assert held_ms(pg) == 1000


@needs_pg
def test_after_an_inner_block_the_whole_block_writes_what_is_left_again(pg):
    """The inner block writes back the limit it found, which can be older than what is left by then."""
    now = [100.0]
    with bounded(pg, 4, whole=True, clock=lambda: now[0]):
        with bounded(pg, 40):
            now[0] += 3
            assert held_ms(pg) == 1000
        assert held_ms(pg) == 1000


@needs_pg
@pytest.mark.parametrize("in_a_transaction", [True, False], ids=["an open transaction", "autocommit"])
def test_a_cursor_kept_after_a_whole_block_is_a_plain_one(pg, in_a_transaction):
    """Nothing is left of the block's seconds by then, and the caller's next statements are not its own."""
    now = [100.0]
    if in_a_transaction:
        pg.execute("BEGIN")
    with bounded(pg, 0.5, whole=True, clock=lambda: now[0]):
        kept = pg.cursor()
        kept.execute("SELECT 1")
    now[0] += 0.7
    started = time.monotonic()
    assert kept.execute("SELECT 7").fetchone() == (7,)
    assert time.monotonic() - started < 0.9      # it did not wait for a statement that only waits
    assert held_ms(pg) == 0
    if in_a_transaction:
        pg.execute("COMMIT")
