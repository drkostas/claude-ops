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
#: a whole line of key text, for a private key whose first line stands before the part that was read
KEY_TEXT = re.compile(r"^\s*(?=\S*\d)(?=\S*[A-Za-z])[A-Za-z0-9+/=]{60,}\s*$")


@dataclass(frozen=True)
class LogEnd:
    """What `read` found. `total` counts the run's lines in the part that was read, and `written_at` is when the file was
    last written, in seconds since 1970."""
    lines: list[str]
    how: str | None
    total: int
    hidden: int
    written_at: float


def _clean(line: str) -> str:
    """Pure. A line as a terminal would show it at the end, with no colours."""
    return CONTROL.sub("", ESCAPES.sub("", line.rstrip("\r").rsplit("\r", 1)[-1])).rstrip()


def _hide(lines: list[str]) -> list[str]:
    """Pure. The lines with each one that shows a secret replaced."""
    out, in_key = [], False
    for line in lines:
        if KEY_BEGINS.search(line):
            in_key = True
        secret = in_key or bool(KEY_TEXT.match(line)) or bool(kind_of(line))
        if KEY_ENDS.search(line):
            secret, in_key = True, False
        out.append(HIDDEN if secret else line)
    return out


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


def choose(lines: list[str], *, most_lines: int = MOST_LINES, width: int = WIDTH, most_chars: int = MOST_CHARS) -> list[str]:
    """Pure. The lines of a run that say how it ended: its last ones, and before them the first that report a failure."""
    folded = _folded(lines)

    def shown(i: int) -> str:
        line, n = folded[i]
        cut = line if len(line) <= width else line[:width] + "..."
        return cut + (f" ({n} lines like this)" if n > 1 else "")
    last = len(folded)
    if last > most_lines:
        failures = min(MOST_FAILURES, most_lines // 4)
        tail = last - (most_lines - 2 * failures - 1)      # each line from before may need a mark for the gap behind it
        keep = [i for i in range(tail) if FAILED.search(folded[i][0]) and not PASSED.match(folded[i][0])][:failures]
        # what the failures did not use goes to the last lines
        tail -= 2 * (failures - len(keep))
        keep = [i for i in keep if i < tail] + list(range(tail, last))
    else:
        keep = list(range(last))
    # the last lines count most, so a text that is too long loses lines from its beginning
    room, kept = most_chars, []
    for i in reversed(keep):
        room -= len(shown(i)) + 1
        if room < 0 and kept:
            break
        kept.append(i)
    out, before = [], -1
    for i in reversed(kept):
        gap = sum(n for _line, n in folded[before + 1:i])
        out += ([f"[{gap} line{'s' if gap != 1 else ''}]"] if gap else []) + [shown(i)]
        before = i
    return out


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
    chosen = choose(_hide(lines), most_lines=most_lines, width=width, most_chars=most_chars)
    return LogEnd(lines=chosen, how=how, total=len(lines), hidden=sum(line.startswith(HIDDEN) for line in chosen),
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
