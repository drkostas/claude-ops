"""vec_fill — how much of a sqlite-vec table is empty blocks.

A `vec0` table (sqlite-vec) keeps its vectors in blocks of a fixed number of slots, 1024 unless the
table says otherwise. A deleted row leaves its slot empty. On the version this was measured on
(0.1.7-alpha.2) an insert took a free slot only in the newest block, so a slot freed in an older
block was never used again. A program that replaces vectors often (delete, then insert) therefore
leaves a growing tail of blocks that hold few rows or none, and a nearest-neighbour search still
reads every one of them. An index that had replaced each of its vectors many times held about
eighteen times the blocks its rows needed, and one search over it took minutes where the same
search over a rebuilt table took under two seconds.

`fill(path, table)` reads how many blocks the table holds and how many its live rows need. It
reads the table's own shadow tables, read-only, with the standard library alone (the extension is
not loaded).

    Fill(held=1903, needed=108, live=109711, block=1024)     # ratio 17.6

A ratio near 1 is a packed table. `None` means the file or the table could not be read, which is
no observation and never a pass. `tables(path)` lists the database's vec0 tables.

Rebuilding the table from its live rows packs it. Read the rows out, drop the table, create it
again with the same definition and insert them back, all in one transaction. `VACUUM` afterwards
returns the freed pages to the disk.

    claude-ops vec-fill <database>                  # every vec0 table: blocks held, needed, ratio
    claude-ops vec-fill <database> --table items    # one table
    claude-ops vec-fill <database> --max-ratio 2    # exit 1 when a table holds more than twice its need
    claude-ops vec-fill <database> --json

Exit 0 when every table is within the ratio, 1 when one is over it, 2 when the file or one of its
tables could not be read. Every table that could be read is still printed.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote

#: how long to wait for a database another program is writing, in seconds
TIMEOUT_S = 2.0
#: a table that holds more than this many times the blocks it needs is worth rebuilding
MAX_RATIO = 2.0


@dataclass(frozen=True)
class Fill:
    """What a vec0 table holds: `held` blocks for `live` rows that need `needed` blocks of `block` slots."""
    held: int
    needed: int
    live: int
    block: int

    @property
    def ratio(self) -> float:
        """Blocks held for each block needed. An empty table that still holds blocks counts its need as one."""
        return self.held / max(self.needed, 1)


def _quoted(name: str) -> str:
    """`name` as a name in a statement. SQLite reads any text between double quotes as a name, with each double
    quote inside it written twice, so a table called `my-items` is read as well as one called `items`."""
    return '"' + name.replace('"', '""') + '"'


def _open(path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=TIMEOUT_S)


def tables(path: str | Path) -> list[str] | None:
    """The names of the database's vec0 tables, or None when the file could not be read."""
    try:
        con = _open(path)
        try:
            rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return [name for name, sql in rows if sql and re.search(r"\bUSING\s+vec0\b", sql, re.IGNORECASE)]


def fill(path: str | Path, table: str) -> Fill | None:
    """Blocks held and blocks needed for the vec0 table `table` in the database at `path`, read-only.
    None when the file or the table's shadow tables could not be read. Any name SQLite can give a table is
    taken, and a name it cannot give one is a table that is not there."""
    try:
        con = _open(path)
        try:
            held, block = con.execute(f"SELECT count(*), max(size) FROM {_quoted(table + '_chunks')}").fetchone()
            live = con.execute(f"SELECT count(*) FROM {_quoted(table + '_rowids')}").fetchone()[0]
        finally:
            con.close()
    except (sqlite3.Error, ValueError):  # ValueError: a name with a NUL in it, on the Pythons that say it that way
        return None
    block = int(block or 0)
    needed = -(-int(live) // block) if block else 0
    return Fill(held=int(held), needed=needed, live=int(live), block=block)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops vec-fill",
                                description="how much of a sqlite-vec table is empty blocks")
    p.add_argument("database")
    p.add_argument("--table", action="append", help="a vec0 table (default: every vec0 table in the database)")
    p.add_argument("--max-ratio", type=float, default=MAX_RATIO,
                   help="exit 1 when a table holds more than this many times the blocks it needs (default 2)")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    names = a.table or tables(a.database)
    if not names:
        print(f"{a.database}: " + ("could not be read" if names is None else "holds no vec0 table"))
        return 2
    got = {name: fill(a.database, name) for name in names}
    if a.json:
        print(json.dumps({n: (None if f is None else {**asdict(f), "ratio": round(f.ratio, 2)}) for n, f in got.items()}))
    else:
        for name, f in got.items():
            print(f"{name}: could not be read" if f is None else
                  f"{name}: {f.held} blocks held, {f.needed} needed for {f.live} rows ({f.ratio:.1f} times)")
    if any(f is None for f in got.values()):
        return 2
    return 1 if any(f.ratio > a.max_ratio for f in got.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
