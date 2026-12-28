"""log_end: how a command ended, read from its log and short enough to put into a message.

A long command writes thousands of lines, and whoever waited for it wants to know one thing first: did it work, and if
not, what went wrong. `read` answers with at most 30 lines. They are the last lines of the run, and before them the
first lines in which it reported a failure, because a test run says its failures early and its summary last.

    from claude_ops import log_end
    end = log_end.read("/path/to/run.log")
    end.how            # "exit 1", as `claude-ops detach` writes it at the end, or None when the log holds no such line
    end.lines          # the chosen lines, each with a "[212 lines]" where some are left out
    end.hidden         # how many of them showed a password or a key and are replaced by a word that says so

    claude-ops log-end FILE        # the same on the command line

- A log that several runs append to holds more than one end. Give `start` (the file's size before the run) and `inode`
  (its number then), and only this run is read. A file replaced or emptied since then is read from its beginning.
- A line that shows a password or a key (claude_ops.secret_lines) is never returned, and neither are the lines of a
  private key. As that module says, nothing found is no proof that nothing is there.
- Progress lines in a row that differ in their numbers ("12:49 waiting, place 3 of 9") become one with their count. Colours and
  overwritten progress lines are taken out.
- Only the last READ_BYTES of a file are read, so a log of any size costs the same.
"""
from __future__ import annotations

import argparse
import itertools
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from claude_ops.detach import END
from claude_ops.secret_lines import kind_of

#: how much of the file's end is read
READ_BYTES = 4 << 20
#: the most lines in an answer, the marks for left out lines included
MOST_LINES = 30
#: of them, the most that come from before the last lines because they report a failure
MOST_FAILURES = 6
#: the most characters of one line, and of all of them
WIDTH = 240
MOST_CHARS = 4000
#: how much of a progress line says of which kind it is
OPENING = 20

HIDDEN = "[a line that shows a password or a key is left out here]"
HOW = re.compile(re.escape(END) + r" (exit -?\d+|signal [A-Z0-9]+ \(\d+\))")
#: a line in which a program says that something failed. "0 FAIL" says the opposite, and so does a test's own "ok" line,
#: which may quote any word
FAILED = re.compile(r"(?<!\b0 )\b(?:FAIL|FAILED|FAILURE|REFUSED|ERROR|FATAL|RED)\b(?!\S*=0)|\b\w*(?:Error|Exception)\b(?=:|$)|^\s*(?:error|fatal|panic)\b"
                    r"|\bTraceback\b|^\s*not ok\b|\bexit(?:ed)?(?: code| status)?[ :=]+[1-9]")
PASSED = re.compile(r"^\s*(?:ok|PASS|PASSED|✓)\b")
ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
KEY_BEGINS = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
KEY_ENDS = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
#: a line that ends in key text, whatever a logger wrote before it. The first line of a key is long and mixes small and
#: big letters, which a path or a commit does not, and with digits too it is key text wherever it stands
_AFTER = r"""(?:\\n)?["'`,+;)]*\s*$"""
KEY_FIRST = re.compile(r"(?:^|[\s\"'`|>])(?=[a-z0-9+/=]*[A-Z])(?=[A-Z0-9+/=]*[a-z])[A-Za-z0-9+/=]{40,}" + _AFTER)
KEY_ALONE = re.compile(r"(?:^|[\s\"'`|>])(?=[a-z0-9+/=]*[A-Z])(?=[A-Z0-9+/=]*[a-z])(?=[A-Za-z+/=]*\d)[A-Za-z0-9+/=]{60,}" + _AFTER)
KEY_BODY = re.compile(r"(?:^|[\s\"'`|>])[A-Za-z0-9+/=]{20,}" + _AFTER)
KEY_LAST = re.compile(r"(?:^|[\s\"'`|>])[A-Za-z0-9+/=]+" + _AFTER)
#: how many lines may stand between a key's heading and its text, and between its text and its end
KEY_GAP = 4


@dataclass(frozen=True)
class LogEnd:
    """What `read` found. `total` counts the run's lines in the part that was read, `hidden` the lines that `lines` leaves
    out for a secret, and `written_at` is when the file was last written, in seconds since 1970."""
    lines: list[str]
    how: str | None
    total: int
    hidden: int
    written_at: float


def _clean(line: str) -> str:
    """Pure. A line as a terminal would show it at the end, with no colours."""
    return CONTROL.sub("", ESCAPES.sub("", line.rstrip("\r").rsplit("\r", 1)[-1])).rstrip()


def _key_lines(lines: list[str]) -> set[int]:
    """Pure. The lines of private keys. A key is a heading with key text behind it, so a heading that a sentence quotes
    hides nothing, and a key ends where its text ends, so one with no end line hides nothing that comes after it."""
    found: set[int] = set()
    i = 0
    while i < len(lines):
        first = None
        if "PRIVATE KEY-----" in lines[i] and KEY_BEGINS.search(lines[i]):
            first = next((j for j in range(i + 1, min(i + 1 + KEY_GAP, len(lines))) if KEY_FIRST.search(lines[j])), None)
        elif len(lines[i]) >= 60 and KEY_ALONE.search(lines[i]):          # its heading stands before the part that was read
            first = i
        if first is None:
            i += 1
            continue
        stop = first
        while stop < len(lines) and KEY_BODY.search(lines[stop]):
            stop += 1
        end = next((j for j in range(stop, min(stop + KEY_GAP, len(lines))) if KEY_ENDS.search(lines[j])), None)
        if end is not None:
            stop = end + 1
        elif stop < len(lines) and KEY_LAST.search(lines[stop]) and len(lines[stop].split()) == len(lines[stop - 1].split()):
            stop += 1                                                     # the last line of a key is often short
        found.update(range(i, stop))
        i = stop
    return found


def _shape(line: str) -> str:
    """Pure. What two lines of one kind have in common: the line without its numbers. A line that begins with two numbers
    or more is a progress line ("12:49 waiting, place 6 of 15, held by ..."), so its beginning is enough, unless it
    reports a failure."""
    shape = re.sub(r"\d+", "0", line)
    opening = shape[:OPENING]
    return opening if opening.count("0") >= 2 and not FAILED.search(line) else shape


def _folded(lines: list[str]) -> list[tuple[str, int]]:
    """Pure. (line, how many it stands for): lines of one kind in a row are one, the last."""
    out: list[tuple[str, int]] = []
    before = None
    for line in lines:
        shape = _shape(line)
        if shape == before:
            out[-1] = (line, out[-1][1] + 1)
        else:
            out.append((line, 1))
        before = shape
    return out


def choose(lines: list[str], *, most_lines: int = MOST_LINES, width: int = WIDTH, most_chars: int = MOST_CHARS) -> tuple[list[str], int]:
    """Pure. (the lines of a run that say how it ended, how many lines they leave out for a secret). They are its last line,
    the first ones that report a failure, and as many of the last ones as there is room for after that."""
    keys = _key_lines(lines)
    folded = _folded([HIDDEN if i in keys else line for i, line in enumerate(lines)])
    seen: dict[int, tuple[str, int]] = {}

    def shown(i: int) -> tuple[str, int]:
        if i not in seen:                    # the search for a secret costs the most, so only what is shown is searched
            line, n = folded[i]
            secret = line == HIDDEN or bool(kind_of(line))
            text = HIDDEN if secret else line if len(line) <= width else line[:width] + "..."
            seen[i] = (text + (f" ({n} lines like this)" if n > 1 else ""), n if secret else 0)
        return seen[i]

    def written(kept: set[int]) -> list[str]:
        out, before = [], -1
        for i in sorted(kept):
            gap = sum(n for _line, n in folded[before + 1:i]) if i - before > 1 else 0
            out += ([f"[{gap} line{'s' if gap != 1 else ''}]"] if gap else []) + [shown(i)[0]]
            before = i
        return out

    def fits(kept: set[int]) -> bool:
        out = written(kept)
        return len(out) <= most_lines and sum(len(line) + 1 for line in out) <= most_chars
    if not folded:
        return [], 0
    last = len(folded) - 1
    kept = {last}
    failed = (i for i, (line, _n) in enumerate(folded) if FAILED.search(line) and not PASSED.match(line))
    for i in itertools.islice(failed, max(1, min(MOST_FAILURES, most_lines // 4))):
        if fits(kept | {i}):
            kept.add(i)
    for i in range(last - 1, -1, -1):
        if i not in kept:
            if not fits(kept | {i}):
                break
            kept.add(i)
    return written(kept), sum(shown(i)[1] for i in kept)


def read(path: Path | str, *, start: int = 0, inode: int | None = None, most_lines: int = MOST_LINES,
         width: int = WIDTH, most_chars: int = MOST_CHARS) -> LogEnd:
    """The end of the run that began at `start` in the log at `path`. An OSError when the file cannot be read."""
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        begin = start if start <= st.st_size and inode in (None, st.st_ino) else 0
        f.seek(max(begin, st.st_size - READ_BYTES))
        data = f.read(READ_BYTES)
    if st.st_size - begin > READ_BYTES:
        data = data.partition(b"\n")[2]              # the first line is half a line
    lines, how = [], None
    for raw in data.decode("utf-8", errors="replace").split("\n"):
        line = _clean(raw)
        if line:
            lines.append(line)
        if line.startswith(END):                     # what follows belongs to a later run
            m = HOW.match(line)
            how = m.group(1) if m else None
            break
    chosen, hidden = choose(lines, most_lines=most_lines, width=width, most_chars=most_chars)
    return LogEnd(lines=chosen, how=how, total=len(lines), hidden=hidden,
                  written_at=st.st_mtime)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops log-end", description=__doc__.split("\n")[0])
    ap.add_argument("file", help="the log to read")
    ap.add_argument("--start", type=int, default=0, help="the file's size before the run, for a log that several runs append to")
    ap.add_argument("--lines", type=int, default=MOST_LINES, help=f"the most lines to print (default {MOST_LINES})")
    a = ap.parse_args(argv)
    try:
        end = read(a.file, start=a.start, most_lines=max(4, a.lines))
    except OSError as e:
        print(f"cannot read it: {e}", file=sys.stderr)
        return 2
    print("\n".join(end.lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
