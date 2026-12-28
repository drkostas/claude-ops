"""Did every sentence survive when a long text was split into several files?

An instruction file grows until it costs too much to read, so somebody writes a short front page and
moves the rest into files beside it. The diff of that is thousands of moved lines, and one dropped
rule in it is invisible. This reads the old text and all the new ones and names each sentence that
stands in none of them, with the line it had.

    claude-ops moved-text main:docs/GUIDE.md docs/GUIDE.md docs/guide/
    claude-ops moved-text old.md front.md rest/ --index front.md --added

The old text comes first, then every new file or folder (a folder stands for the .md files in it).
Each may be a path or `<revision>:<path>` of the git repository of the current folder.

- A sentence is kept when the same words stand as a sentence in a new file. Line breaks, the marks
  of a list, a quote and a heading do not count. Any other change does, one word or one mark too.
- It is counted, so a sentence that stood twice and stands once is named.
- A line of a code block, a row of a table and a heading each count as one sentence.
- Two sentences that followed each other in one paragraph and do so no longer are named as parted,
  because an exception that is moved away from its rule reads as a rule of its own.
- A list, a table or a code block that no longer follows its sentence with the colon is named as
  parted too, and so is a point that left such a list or changed its place in it.
- `--index FILE` names each new file that FILE does not mention, which nobody would find.
- `--added` prints the sentences that are new, which is all that is left to read by eye.

It cannot tell whether a sentence means the same under another heading, or what "above" points at.
It also does not say that the points of a list without such a sentence stand in another order, or that
a rule stands only inside a code block now, where it reads as an example.
Exit 0 when nothing is missing and every file is in the index, 1 when something is, 2 when a text
could not be read.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple, Optional

_HEADING = re.compile(r"\s*#{1,6}\s")
_FENCE = re.compile(r"\s*(?:```|~~~)")
_MARK = re.compile(r"\s*(?:#{1,6}\s+|>\s?|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)")
_POINT = re.compile(r"\s*(?:[-*+]|\d+[.)])\s")
_COLON = re.compile(r":[\"'*_`)\]”’]*$")
_END = re.compile(r"[.!?][\"'*_`)\]”’]*(?=\s)")


class Sentence(NamedTuple):
    file: str
    line: int
    text: str
    #: how far the point of a list is indented, and for a line of a table or of code deeper than any
    point: Optional[int] = None


def paragraphs(text: str, file: str = "") -> list[list[Sentence]]:
    """The sentences of a markdown text, one list for each paragraph, point of a list, heading, line
    of code or row of a table."""
    out: list[list[Sentence]] = []
    words: list[tuple[int, str]] = []
    point: Optional[int] = None

    def close() -> None:
        if words:
            joined, starts = "", []
            for line, part in words:
                starts.append((len(joined), line))
                joined += part + " "
            found, at = [], 0
            for end in [m.end() for m in _END.finditer(joined)] + [len(joined)]:
                said = joined[at:end].strip()
                if said:
                    begins = at + len(joined[at:end]) - len(joined[at:end].lstrip())
                    found.append(Sentence(file, max(ln for pos, ln in starts if pos <= begins), said, point))
                at = end
            out.append(found)
            words.clear()

    code = front = False
    for n, raw in enumerate(text.splitlines(), 1):
        line = " ".join(raw.split())
        if raw.strip() == "---" and (n == 1 or front):   # the header of the file, a line for each field
            close()
            front = not front
            continue
        if _FENCE.match(raw):
            close()
            code = not code
            continue
        if code or front or line.startswith("|"):
            close()
            if line:
                out.append([Sentence(file, n, line, sys.maxsize)])
            continue
        mark = _MARK.match(raw)
        if mark or not line:
            close()
            point = len(raw) - len(raw.lstrip()) if _POINT.match(raw) else None
        said = raw
        while mark:                                      # a quoted point of a list has two marks
            said = said[mark.end():]
            mark = _MARK.match(said)
        said = " ".join(said.split())
        if said:
            words.append((n, said))
        if _HEADING.match(raw):
            close()
    close()
    return out


@dataclass
class Result:
    old: int = 0
    missing: list[Sentence] = field(default_factory=list)
    parted: list[tuple[Sentence, Sentence]] = field(default_factory=list)
    added: list[Sentence] = field(default_factory=list)
    unnamed: list[str] = field(default_factory=list)


def _without(some: list[list[Sentence]], others: list[list[Sentence]]) -> list[Sentence]:
    """The sentences of `some` that `others` does not hold as often. Whole paragraphs are matched
    first, so of a sentence that stands twice the one in the paragraph that changed is named."""
    left = Counter(s.text for p in others for s in p)
    whole = Counter(tuple(s.text for s in p) for p in others)
    rest = []
    for p in some:
        key = tuple(s.text for s in p)
        if whole[key]:
            whole[key] -= 1
            left.subtract(key)
        else:
            rest += p
    out = []
    for s in rest:
        if left[s.text]:
            left[s.text] -= 1
        else:
            out.append(s)
    return out


def _under_a_colon(some: list[list[Sentence]]) -> list[tuple[Sentence, Sentence]]:
    """A sentence with a colon and the list, table or code under it, and the points of that, each with
    the sentence before it."""
    linked = {}
    for i, p in enumerate(some):
        if not _COLON.search(p[-1].text):
            continue
        above = -1 if p[-1].point is None else p[-1].point
        for j in range(i + 1, len(some)):
            here = some[j][0]
            if here.file != p[0].file or here.point is None or here.point <= above:
                break
            linked[j] = (some[j - 1][-1], here)
    return [linked[j] for j in sorted(linked)]


def compare(old: dict[str, str], new: dict[str, str], index: Optional[str] = None) -> Result:
    """What became of the sentences of `old` ({file: text}) in `new`. `index` is the text that has to
    name every other file of `new`."""
    was = [p for name, text in old.items() for p in paragraphs(text, name)]
    now = [p for name, text in new.items() for p in paragraphs(text, name)]
    out = Result(sum(map(len, was)), _without(was, now), [], _without(now, was))
    gone = set(out.missing)

    def inside(some: list[list[Sentence]]) -> list[tuple[Sentence, Sentence]]:
        return [(a, b) for p in some for a, b in zip(p, p[1:])]

    follow = [(p[-1], q[0]) for p, q in zip(now, now[1:]) if p[0].file == q[0].file]
    for pairs, still in ((inside(was), inside(now)), (_under_a_colon(was), follow)):
        beside = Counter((a.text, b.text) for a, b in still)
        for a, b in pairs:
            if beside[a.text, b.text]:
                beside[a.text, b.text] -= 1
            elif a not in gone and b not in gone:
                out.parted.append((a, b))
    out.parted.sort(key=lambda pair: (pair[0].file, pair[0].line))
    if index is not None:
        out.unnamed = [name for name, text in new.items()
                       if text != index and not re.search(rf"(?<![\w-]){re.escape(Path(name).name)}(?!\w)", index)]
    return out


def read(spec: str) -> dict[str, str]:
    """{file: text} of a path or of `<revision>:<path>`, every .md file in it when it is a folder."""
    path = Path(spec)
    if path.is_dir():
        return {str(f): f.read_text(encoding="utf-8") for f in sorted(path.rglob("*.md"))}
    if path.exists() or ":" not in spec:
        return {spec: path.read_text(encoding="utf-8")}
    revision, _, name = spec.partition(":")

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, check=True, timeout=60).stdout.decode("utf-8")

    names = [n for n in git("ls-tree", "-r", "-z", "--name-only", revision, "--", name).split("\0") if n]
    if names != [name.rstrip("/")]:
        names = [n for n in names if n.endswith(".md")]
    return {f"{revision}:{n}": git("show", f"{revision}:./{n}") for n in names}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-ops moved-text", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("old", help="the text before, a path or <revision>:<path>")
    ap.add_argument("new", nargs="+", help="every file and folder that holds it now")
    ap.add_argument("--index", metavar="FILE", help="a new file that has to name all the others")
    ap.add_argument("--added", action="store_true", help="print the sentences that are new, too")
    a = ap.parse_args(argv)
    try:
        old = read(a.old)
        new: dict[str, str] = {}
        seen = set()                     # a file that is named in two ways would hide a lost sentence
        for spec in a.new:
            here = read(spec)
            if not here:
                raise ValueError(f"{spec} holds no .md file")
            for name, text in here.items():
                real = Path(name).resolve()
                if real not in seen:
                    seen.add(real)
                    new[name] = text
        if not any(map(str.strip, old.values())):
            raise ValueError(f"{a.old} holds no text")
        index = None if a.index is None else "\n".join(read(a.index).values())
    except subprocess.CalledProcessError as e:
        print(f"moved-text: git could not read it: {e.stderr.decode('utf-8', 'replace').strip()}", file=sys.stderr)
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"moved-text: {e}", file=sys.stderr)
        return 2
    r = compare(old, new, index)
    for s in r.missing:
        print(f"missing  {s.file}:{s.line}  {s.text}")
    for name in r.unnamed:
        print(f"unnamed  {name} is not named in {a.index}")
    for x, y in r.parted:
        print(f"parted   {x.file}:{x.line}  {x.text} | {y.text}")
    if a.added:
        for s in r.added:
            print(f"added    {s.file}:{s.line}  {s.text}")
    print(f"{r.old} sentences before, {len(r.missing)} missing, {len(r.parted)} parted from the next one, "
          f"{len(r.added)} added, {len(r.unnamed)} files not named, read in {len(new)} new files")
    return 1 if r.missing or r.unnamed else 0


if __name__ == "__main__":
    sys.exit(main())
