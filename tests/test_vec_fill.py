"""vec_fill: a sqlite-vec table's blocks held against the blocks its live rows need."""
from __future__ import annotations

import json
import os
import sqlite3

import pytest

from claude_ops import vec_fill


def shadow(path, table="items", blocks=3, live=40, block=1024):
    """The two shadow tables the reading uses, built by hand as sqlite-vec lays them out."""
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE {table}_chunks (chunk_id INTEGER PRIMARY KEY, size INTEGER, validity BLOB, rowids BLOB)")
    con.execute(f"CREATE TABLE {table}_rowids (rowid INTEGER PRIMARY KEY, id TEXT, chunk_id INTEGER, chunk_offset INTEGER)")
    con.executemany(f"INSERT INTO {table}_chunks (size) VALUES (?)", [(block,)] * blocks)
    con.executemany(f"INSERT INTO {table}_rowids (id) VALUES (?)", [(f"r{i}",) for i in range(live)])
    con.commit()
    con.close()
    return path


def test_it_counts_blocks_held_and_blocks_needed(tmp_path):
    db = shadow(tmp_path / "a.db", blocks=1903, live=109711)
    got = vec_fill.fill(db, "items")
    assert got == vec_fill.Fill(held=1903, needed=108, live=109711, block=1024)
    assert round(got.ratio, 1) == 17.6


@pytest.mark.parametrize(("live", "needed"), [(0, 0), (1, 1), (8, 1), (9, 2), (16, 2), (17, 3)])
def test_the_need_rounds_up_to_whole_blocks(tmp_path, live, needed):
    db = shadow(tmp_path / "a.db", blocks=4, live=live, block=8)
    assert vec_fill.fill(db, "items").needed == needed


def test_an_empty_table_that_still_holds_blocks_counts_its_need_as_one(tmp_path):
    db = shadow(tmp_path / "a.db", blocks=5, live=0)
    assert vec_fill.fill(db, "items").ratio == 5


def test_what_cannot_be_read_is_none_and_never_a_packed_table(tmp_path):
    assert vec_fill.fill(tmp_path / "absent.db", "items") is None
    assert not (tmp_path / "absent.db").exists()  # a reading never makes the file it was asked about
    (tmp_path / "text.db").write_text("this is not a database, and it is long enough to be read as a header\n" * 4)
    assert vec_fill.fill(tmp_path / "text.db", "items") is None
    db = shadow(tmp_path / "a.db")
    assert vec_fill.fill(db, "other") is None
    assert vec_fill.fill(db, "items") is not None  # the same call reads the table that is there


def test_a_reading_leaves_the_database_unchanged(tmp_path):
    db = shadow(tmp_path / "a.db")
    before = db.read_bytes()
    vec_fill.fill(db, "items")
    vec_fill.tables(db)
    assert db.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.db"]


def test_a_name_that_is_not_a_table_name_is_refused(tmp_path):
    db = shadow(tmp_path / "a.db")
    with pytest.raises(ValueError):
        vec_fill.fill(db, "items; DROP TABLE items_rowids")
    assert vec_fill.fill(db, "items").live == 40


def test_the_command_exits_by_the_ratio(tmp_path, capsys):
    packed = shadow(tmp_path / "packed.db", blocks=1, live=40)
    grown = shadow(tmp_path / "grown.db", blocks=9, live=40)
    assert vec_fill.main([str(packed), "--table", "items"]) == 0
    assert vec_fill.main([str(grown), "--table", "items"]) == 1
    assert "9 blocks held, 1 needed for 40 rows (9.0 times)" in capsys.readouterr().out
    assert vec_fill.main([str(grown), "--table", "items", "--max-ratio", "10"]) == 0
    assert vec_fill.main([str(tmp_path / "absent.db"), "--table", "items"]) == 2
    capsys.readouterr()
    assert vec_fill.main([str(grown), "--table", "items", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"items": {"held": 9, "needed": 1, "live": 40, "block": 1024, "ratio": 9.0}}


def test_a_database_without_a_vec0_table_is_not_a_pass(tmp_path, capsys):
    con = sqlite3.connect(tmp_path / "plain.db")
    con.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    con.commit()
    con.close()
    assert vec_fill.tables(tmp_path / "plain.db") == []
    assert vec_fill.main([str(tmp_path / "plain.db")]) == 2
    assert "holds no vec0 table" in capsys.readouterr().out


def _with_the_extension(path):
    """A connection with sqlite-vec loaded, from the `sqlite-vec` package or from the library file that
    SQLITE_VEC_LIB names. The test is skipped where neither is there or this Python cannot load one."""
    con = sqlite3.connect(path)
    if not hasattr(con, "enable_load_extension"):
        pytest.skip("this Python's sqlite3 cannot load an extension")
    con.enable_load_extension(True)
    lib = os.environ.get("SQLITE_VEC_LIB")
    try:
        if lib:
            con.load_extension(lib.removesuffix(".dylib").removesuffix(".so"))
        else:
            sqlite_vec = pytest.importorskip("sqlite_vec")
            sqlite_vec.load(con)
    except sqlite3.Error as e:
        pytest.skip(f"sqlite-vec could not be loaded: {e}")
    return con


def test_it_reads_a_table_that_sqlite_vec_itself_made(tmp_path):
    """The names and columns the reading relies on are the extension's own, and a rebuilt table is packed."""
    db = tmp_path / "real.db"
    con = _with_the_extension(db)
    make = "CREATE VIRTUAL TABLE items USING vec0(id TEXT PRIMARY KEY, embedding FLOAT[4], chunk_size=8)"
    con.execute(make)

    def vec(i):
        return sqlite3.Binary(bytes([i % 251, 0, 0, 0] * 4))

    for i in range(40):
        con.execute("INSERT INTO items (id, embedding) VALUES (?, ?)", (f"r{i}", vec(i)))
    for _ in range(3):  # replace the 32 oldest rows three times, as a program that writes each vector again does
        for i in range(32):
            con.execute("DELETE FROM items WHERE id = ?", (f"r{i}",))
            con.execute("INSERT INTO items (id, embedding) VALUES (?, ?)", (f"r{i}", vec(i)))
    con.commit()
    got = vec_fill.fill(db, "items")
    assert (got.live, got.block, got.needed) == (40, 8, 5)
    assert got.held == con.execute("SELECT count(*) FROM items_vector_chunks00").fetchone()[0] >= got.needed
    assert vec_fill.tables(db) == ["items"]
    con.execute("CREATE TABLE keep AS SELECT id, embedding FROM items")
    con.execute("DROP TABLE items")
    con.execute(make)
    con.execute("INSERT INTO items (id, embedding) SELECT id, embedding FROM keep")
    con.execute("DROP TABLE keep")
    con.commit()
    con.close()
    assert vec_fill.fill(db, "items") == vec_fill.Fill(held=5, needed=5, live=40, block=8)
