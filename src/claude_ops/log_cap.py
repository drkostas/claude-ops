"""Keep a log under a size while the program that writes it runs.

Many programs open their log for appending once and never cut or rotate it, so the log only grows. Because
such a program opens the file with O_APPEND, each of its writes goes to the file's end, whatever the end is at
that moment. So the file can be emptied while the program runs, and its next lines start again at the top.
`cap` keeps the log's last part in `<log>.1` first, with the log's own permissions, then empties the log. Nothing is
stopped or restarted.

A program that writes at its own offset instead (a file opened without O_APPEND) would leave a hole of zero
bytes at the top after the cut, so cap only logs that are opened for appending.

    r = cap("/path/to/app.log", max_bytes=100 * 2**20, keep_bytes=5 * 2**20)
    if r.cut:
        print(f"{r.path}: {r.bytes} bytes, the last {r.kept_bytes} kept in {r.kept}")

    claude-ops log-cap FILE... [--max MB] [--keep MB] [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
from pathlib import Path
from typing import NamedTuple

#: a log over this many bytes is cut
MAX_BYTES = 100 * 2**20
#: how much of the log's end a cut keeps, in <log>.1
KEEP_BYTES = 5 * 2**20


class Capped(NamedTuple):
    path: str
    bytes: int              # the log's size when it was read, 0 when there is none
    cut: bool
    kept: str | None = None
    kept_bytes: int = 0


def tail(path: Path | str | int, keep_bytes: int) -> bytes:
    """The last `keep_bytes` of a file, from the start of a line: a first line cut in the middle is left out.
    `path` can also be the descriptor of an open file, which stays open."""
    with open(path, "rb", closefd=not isinstance(path, int)) as f:
        size = f.seek(0, os.SEEK_END)
        if size <= keep_bytes:
            f.seek(0)
            return f.read()
        f.seek(size - keep_bytes)
        data = f.read()
    nl = data.find(b"\n")
    return data[nl + 1:] if nl >= 0 else b""


def _write_as(path: Path, data: bytes, like: os.stat_result) -> None:
    """Write a new file that no more people can read than the file `like` describes, not even while it is written."""
    # an older file keeps its rights when it is written again, and whoever has it open would read the new text
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    mode = like.st_mode & 0o777
    # the umask can only take rights away here, and the others are added once the file has the right group
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode & 0o600)
    with open(fd, "wb") as f:
        if os.fstat(fd).st_gid != like.st_gid:
            try:
                os.chown(fd, -1, like.st_gid)
            except OSError:
                # the rights of the log's group are not for another group, and its members are now among the others,
                # who get no more than it had
                mode = mode & 0o700 | mode & mode >> 3 & 0o007
        # a file system can refuse this, and the file then stays with the rights of its owner
        with contextlib.suppress(OSError):
            os.chmod(fd, mode)
        f.write(data)


def cap(path: Path | str, *, max_bytes: int = MAX_BYTES, keep_bytes: int = KEEP_BYTES) -> Capped:
    """Cut the log at `path` when it is over `max_bytes`. Its last `keep_bytes`, from a line start, are written
    to `<log>.1`, with the log's permissions and in place of an older one. Then the log is emptied in place, so a
    program holding it open for appending goes on writing to it. A line written between those two steps is lost.
    A log at or under `max_bytes`, or no log at all, is left as it is. The cut holds an exclusive `flock` on the log,
    and when somebody else holds one, the log is left as it is too, without waiting."""
    log = Path(path)
    try:
        about = log.stat()
    except FileNotFoundError:
        return Capped(str(log), 0, False)
    if about.st_size <= max_bytes:
        return Capped(str(log), about.st_size, False)
    try:
        # without waiting, in case something that is no plain file took the log's place
        fd = os.open(log, os.O_RDWR | os.O_NONBLOCK)
    except FileNotFoundError:
        return Capped(str(log), 0, False)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Capped(str(log), about.st_size, False)
        except OSError:
            pass                    # a file system without locks, where a log must not grow for ever either
        # another cut may have ended since the first look, and its kept part must not be replaced by the empty log
        about = os.fstat(fd)
        size = about.st_size
        if size <= max_bytes:
            return Capped(str(log), size, False)
        kept = log.with_name(log.name + ".1")
        # from here on by the descriptor, because another file can take the log's name at any time
        data = tail(fd, keep_bytes)
        tmp = kept.with_name(kept.name + ".tmp")
        _write_as(tmp, data, about)
        os.replace(tmp, kept)
        os.ftruncate(fd, 0)
        return Capped(str(log), size, True, str(kept), len(data))
    finally:
        os.close(fd)


def say(r: Capped, max_bytes: int) -> str:
    if r.cut:
        return f"{r.path}: {r.bytes} bytes, cut, the last {r.kept_bytes} kept in {r.kept}"
    if r.bytes > max_bytes:
        return f"{r.path}: {r.bytes} bytes, locked by another program, left as it is"
    return f"{r.path}: {r.bytes} bytes, at most {max_bytes}, left as it is"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="claude-ops log-cap",
                                description="cut each log that is over a size, keeping its end in <log>.1, while "
                                            "the program that appends to it runs (exit 0)")
    p.add_argument("paths", nargs="+", metavar="FILE", help="a log opened for appending by the program that writes it")
    p.add_argument("--max", dest="max_mb", type=float, default=MAX_BYTES / 2**20,
                   help=f"cut a log over this many MB ({MAX_BYTES // 2**20})")
    p.add_argument("--keep", dest="keep_mb", type=float, default=KEEP_BYTES / 2**20,
                   help=f"MB of the log's end to keep in <log>.1 ({KEEP_BYTES // 2**20})")
    p.add_argument("--json", action="store_true", help="print one JSON list, an object for each file")
    a = p.parse_args(argv)
    max_bytes, keep_bytes = int(a.max_mb * 2**20), int(a.keep_mb * 2**20)
    got = [cap(f, max_bytes=max_bytes, keep_bytes=keep_bytes) for f in a.paths]
    if a.json:
        print(json.dumps([r._asdict() for r in got]))
    else:
        for r in got:
            print(say(r, max_bytes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
