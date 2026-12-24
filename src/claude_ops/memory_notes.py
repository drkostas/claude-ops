"""Memory notes that have grown large and are still being written.

Claude Code keeps a project's memory as markdown files in `~/.claude/projects/<folder>/memory/`.
A note that a session appends to all day grows without limit, and anything that republishes or
syncs the whole file on each write pays for its size every time. These functions find such notes
from their size and modification time alone. The notes themselves are never opened.

A folder may keep an index note whose lines link each session's current note, for example
`- [build state, 15 Nov](build-state-2026-11-15.md)`. When `index_name` is given, a large note is
returned with the link text of the line that links it, so a caller can tell whose it is.
`index_name` may be one name or several. Each folder's index is the first of them that the folder
holds, so folders that keep their index under different names are read in one pass.

A note the index does not link but still names was rolled away: its history was kept and a new note
took its place (the note linked on the line that names it). So was a note the index links only after
another link on the same line: a line's first link is the current note, and later links on it point
at its history. So was an unlinked note whose name
without its date (`build-state` for `build-state-2026-11-01.md`) is a linked note's. A rolled note is
left out while it has not been written since its successor was created, or was last written within
ROLL_GRACE_S of that, which is the closing line a roll adds to the old note to point at the new one.
One written later than that is a session still appending to its old note, and it is returned with its
successor's label. Where the file system gives no creation time (Linux), a rolled note is always left
out.
"""
from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

PROJECTS = Path.home() / ".claude/projects"
#: a note above this many bytes counts as large
MIN_BYTES = 60_000
#: a note written within this many seconds is still being written
WITHIN_S = 86_400
#: a rolled note written this soon after its successor was created is still rolled. A roll makes the new
#: note and then adds a line to the old one that points at it, seconds later. A session that goes on
#: appending to the old note writes it hours later
ROLL_GRACE_S = 600

#: Claude Code loads only the first INDEX_MAX_LINES lines or INDEX_MAX_BYTES bytes of a memory folder's
#: MEMORY.md at the start of a session, whichever comes first, and drops the rest without a word. It
#: reminds a session to shorten the index once either reaches INDEX_NEAR of its cap (Claude Code 2.1.337,
#: and https://code.claude.com/docs/en/memory). Those reminders follow Claude Code's own writes only, so an
#: index changed any other way grows past its cap unseen.
INDEX_NAME = "MEMORY.md"
INDEX_MAX_BYTES = 25_000
INDEX_MAX_LINES = 200
INDEX_NEAR = 0.8

LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+\.md)\)")
DATED = re.compile(r"-\d{4}-\d{2}-\d{2}.*$")


@dataclass(frozen=True)
class LargeNote:
    folder: Path          # the memory folder
    path: Path
    size: int             # bytes
    written_at: float     # modification time, seconds since the epoch
    label: str | None     # the link text of the index line that links it, None when none does


def stem(name: str) -> str:
    """A note's name without `.md` and without a date suffix: `build-state-2026-11-01-night.md`
    gives `build-state`."""
    base = name[:-3] if name.endswith(".md") else name
    return DATED.sub("", base)


@dataclass(frozen=True)
class Index:
    links: dict[str, str]                       # linked file name to its link text
    lines: list[tuple[str, list[str]]]          # each line, and the file names it links


def read_index(path: Path) -> Index:
    """The index's links and lines. A missing or unreadable index gives neither."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return Index({}, [])
    links: dict[str, str] = {}
    lines: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        found = LINK.findall(line)
        for label, target in found:
            links.setdefault(os.path.basename(target), label.strip())
        lines.append((line, [os.path.basename(t) for _l, t in found]))
    return Index(links, lines)


def index_names(index_name: str | Sequence[str] | None) -> tuple[str, ...]:
    """The index names asked for, in order: one name, several, or none. Empty names are dropped."""
    if index_name is None:
        return ()
    found = (index_name,) if isinstance(index_name, str) else tuple(index_name)
    return tuple(n for n in found if n)


def folder_index(folder: Path, wanted: Sequence[str]) -> Index:
    """The index of `folder`: the first of `wanted` that is a file there, read. None of them gives an
    empty index."""
    for name in wanted:
        if (folder / name).is_file():
            return read_index(folder / name)
    return Index({}, [])


def names(text: str, name: str) -> bool:
    """True when `text` names the file `name` as a whole name, so `a.md` is not found in `data.md`."""
    return re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(name) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])", text) is not None


def successor(name: str, index: Index) -> str | None:
    """The note that replaced `name`: the first link of a line that links it later on the line
    (`- [build state](build-state-2026-11-16.md), older history in [part c](build-state-2026-11-15.md)`),
    else the first link of a line that names it, else a line's first link with the same name without its
    date. A line's first link is the current note and later links on it are its history. None for a
    note that is the first link of a line, and for one never replaced."""
    current = [linked[0] for _line, linked in index.lines if linked]
    if name in current:
        return None
    for line, linked in index.lines:
        if name in linked[1:] or (linked and names(line, name)):
            return linked[0]
    own = stem(name)
    return next((n for n in current if stem(n) == own), None)


def birth_time(path: Path) -> float | None:
    """When the file was created, where the file system keeps it (macOS, BSD), else None."""
    try:
        return getattr(os.stat(path), "st_birthtime", None)
    except OSError:
        return None


@dataclass(frozen=True)
class FullIndex:
    folder: Path          # the memory folder
    path: Path            # its index
    size: int             # bytes
    lines: int
    dimension: str        # "bytes" or "lines", whichever is nearer its cap
    fraction: float       # that dimension's share of its cap
    over: bool            # past either cap, so its end is not loaded


def memory_folders(projects: Path = PROJECTS) -> list[Path]:
    """Each project's memory folder once by its real path, sorted. Several project folders can link to
    one shared memory folder, and without this every note in it would count once per link. Of the
    folders that reach one real folder, the one that is not reached through a link is kept, else the
    first by name. Raises OSError when `projects` cannot be listed."""
    kept: dict[str, Path] = {}
    for p in sorted(Path(projects).iterdir()):
        folder = p / "memory"
        if not folder.is_dir():
            continue
        real = os.path.realpath(folder)
        if real not in kept or (_through_link(kept[real]) and not _through_link(folder)):
            kept[real] = folder
    return sorted(kept.values())


def _through_link(folder: Path) -> bool:
    """Whether a memory folder, or the project folder holding it, is a symbolic link."""
    return folder.is_symlink() or folder.parent.is_symlink()


def large_notes(projects: Path = PROJECTS, *, min_bytes: int = MIN_BYTES, within_s: float = WITHIN_S,
                index_name: str | Sequence[str] | None = None, now: float | None = None,
                birth: Callable[[Path], float | None] = birth_time,
                roll_grace_s: float = ROLL_GRACE_S) -> list[LargeNote]:
    """Every memory note over `min_bytes` written within `within_s` seconds, largest first.

    Only sizes and modification times are read, the creation time of a rolled note's successor, and
    the index note when `index_name` names one. `index_name` is a name or a sequence of names, and each
    folder reads the first of them it holds. A note with one of those names is an index and is never
    taken for a rolled note. A folder that cannot be listed is skipped, and a note that disappears
    while it is read too. `birth` gives a file's creation time (None when unknown). A rolled note last
    written no later than `roll_grace_s` after its successor was created is still left out."""
    now = time.time() if now is None else now
    wanted = index_names(index_name)
    found: list[LargeNote] = []
    try:
        folders = memory_folders(projects)
    except OSError:
        return []
    for folder in folders:
        index = folder_index(folder, wanted)
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".md") or not entry.is_file(follow_symlinks=False):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size <= min_bytes or now - st.st_mtime > within_s:
                continue
            label = index.links.get(entry.name)
            nxt = successor(entry.name, index) if wanted and entry.name not in wanted else None
            if nxt is not None:
                born = birth(folder / nxt)
                if born is None or st.st_mtime <= born + roll_grace_s:
                    continue                    # rolled, and not written since but for the roll's own line
                label = index.links.get(nxt)    # still written after the roll: its successor's
            found.append(LargeNote(folder, Path(entry.path), st.st_size, st.st_mtime, label))
    return sorted(found, key=lambda n: -n.size)


def full_indexes(projects: Path = PROJECTS, *, index_name: str = INDEX_NAME,
                 max_bytes: int = INDEX_MAX_BYTES, max_lines: int = INDEX_MAX_LINES,
                 near: float = INDEX_NEAR) -> list[FullIndex]:
    """Every memory folder's index (`index_name`) at `near` or more of `max_bytes` or `max_lines`,
    fullest first. `over` is true past either cap, where the loader already drops its end. Each real
    folder is read once (memory_folders). A folder whose index is missing or cannot be read is skipped,
    and no projects folder answers []."""
    try:
        folders = memory_folders(projects)
    except OSError:
        return []
    found: list[FullIndex] = []
    for folder in folders:
        path = folder / index_name
        try:
            data = path.read_bytes()
        except OSError:
            continue
        size = len(data)
        lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        by_bytes, by_lines = size / max_bytes, lines / max_lines
        dimension, fraction = ("bytes", by_bytes) if by_bytes >= by_lines else ("lines", by_lines)
        if fraction < near:
            continue
        found.append(FullIndex(folder, path, size, lines, dimension, fraction,
                               size > max_bytes or lines > max_lines))
    return sorted(found, key=lambda i: -i.fraction)


#: what a split leaves in the note, and the most one part file holds. A file above about 25,000 tokens is not
#: read in one go by Claude Code, and 40 KB of English is about 10,000 tokens
KEEP_BYTES = 20_000
PART_BYTES = 40_000
BLOCK = re.compile(r"(?m)^(?=## )")
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
SPOKEN_DATE = re.compile(r"\b(\d{1,2}) (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.I)
ISO_DATE = re.compile(r"\b\d{4}-(\d{2})-(\d{2})\b")
CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\b")


@dataclass(frozen=True)
class Split:
    path: Path               # the note, now short
    parts: list[Path]        # the new files that hold the moved blocks, oldest first
    before: int              # the note's bytes before
    after: int               # and after
    moved: list[str]         # the headings of the moved blocks, in the note's order


def heading_time(block: str) -> tuple[int, int, int, int] | None:
    """(month, day, hour, minute) from a block's heading line, None when it names no day. A heading without a
    clock counts as the start of its day."""
    line = block.split("\n", 1)[0]
    if iso := ISO_DATE.search(line):
        month, day = int(iso.group(1)), int(iso.group(2))
    elif spoken := SPOKEN_DATE.search(line):
        month, day = MONTHS[spoken.group(2).lower()], int(spoken.group(1))
    else:
        return None
    clock = CLOCK.search(line)
    return (month, day, int(clock.group(1)), int(clock.group(2))) if clock else (month, day, 0, 0)


def newest_first(blocks: Sequence[str]) -> bool:
    """Whether a note puts its newest block at the top. The headings' own dates decide, step by step, and a note
    whose headings carry no dates is taken as one that is added to at its end."""
    times = [t for t in map(heading_time, blocks) if t is not None]
    # a step of more than half a year is a new year, not a step back
    steps = [(b > a) != (abs(b[0] - a[0]) > 6) for a, b in zip(times, times[1:]) if a != b]
    return steps.count(False) > steps.count(True)


def split_note(path: Path, *, keep_bytes: int = KEEP_BYTES, part_bytes: int = PART_BYTES) -> Split | None:
    """Move the older `## ` blocks of a note into new files beside it, and link them from the note.

    The text before the first block stays, and so do the newest blocks up to `keep_bytes`, always at least one.
    Every moved byte is in a part file, written and read back before the note itself is replaced, and the note is
    replaced in one step. Parts are new files each time (`<note>-part-1.md`, `-part-2.md`, ...), so an old part is
    never written again. None when nothing can be moved: a note without blocks, one with a single block, or one
    that is short already. Raises OSError when a file cannot be written, and RuntimeError when the note changed
    while it was read. Either leaves the note as it was."""
    path = Path(path)
    stamp = path.stat().st_mtime_ns
    raw = path.read_bytes()
    head, *blocks = BLOCK.split(raw.decode("utf-8", "surrogateescape"))
    size = lambda s: len(s.encode("utf-8", "surrogateescape"))   # noqa: E731
    top = newest_first(blocks)
    order = blocks if top else blocks[::-1]                       # newest first
    kept, room = 0, keep_bytes
    for block in order:
        if kept and size(block) > room:
            break
        kept, room = kept + 1, room - size(block)
    old = order[kept:][::-1]                                      # oldest first
    if not old:
        return None
    groups: list[list[str]] = [[]]
    for block in old:
        if groups[-1] and sum(map(size, groups[-1])) + size(block) > part_bytes:
            groups.append([])
        groups[-1].append(block)
    parts: list[Path] = []
    number = 1
    for group in groups:
        while (part := path.with_name(f"{path.stem}-part-{number}.md")).exists():
            number += 1
        title = f"---\nname: {part.stem}\ndescription: \"older blocks of {path.stem}, opened only to look something up\"\n---\n\n"
        data = (title + "".join(b if b.endswith("\n") else b + "\n" for b in group)).encode("utf-8", "surrogateescape")
        with open(part, "xb") as fh:                              # never over a file that is there
            fh.write(data)
        parts.append(part)
        if part.read_bytes() != data:
            raise OSError(f"{part} does not hold what was written to it")
    links = ", ".join(f"[{p.stem}]({p.name})" for p in parts)
    line = f"Older blocks of this note are in {links}. Open them only to look something up.\n\n"
    if not head.endswith("\n\n"):
        head = head.rstrip("\n") + "\n\n" if head.strip() else ""
    stay = blocks[:kept] if top else blocks[-kept:]
    new = (head + line + "".join(stay)).encode("utf-8", "surrogateescape")
    fresh = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fresh.write_bytes(new)
        os.chmod(fresh, path.stat().st_mode & 0o777)
        if path.stat().st_mtime_ns != stamp:
            raise RuntimeError(f"{path} changed while it was split, so it was left as it is")
        os.replace(fresh, path)
    except BaseException:
        fresh.unlink(missing_ok=True)
        for part in parts:
            part.unlink(missing_ok=True)                          # the note still holds everything
        raise
    return Split(path, parts, len(raw), len(new), [b.split("\n", 1)[0].lstrip("# ").strip() for b in blocks if b in old])
