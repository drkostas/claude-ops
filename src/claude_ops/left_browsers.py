"""Test browsers that go on running after the program that started them has ended.

A test, a page audit or a screenshot tool starts a browser with no window. When that tool is ended before it closes its
browser, the browser goes on, launchd becomes its parent, and no window shows it. Each one holds some memory, and they add up:
nine that a page audit left behind were 64 processes and 0.8 GB, and they still ran days later.

`left()` finds them and ends nothing. A browser counts when all of this holds:

- its parent is launchd, so nothing that started it is there any more,
- it was started for a program and not for a person: it has no window (`--headless`), or its profile is in a temporary folder,
- it runs for `older_than_s`, three hours when nothing else is said, because a tool may start its browser apart on purpose.

A person's own browser has a parent of launchd too, but it has a window and a profile that stays, so it never counts. One that
launchd itself keeps running for a service does count, and the caller has to know its own services.
"""
from __future__ import annotations

import re
import sys
import time
from typing import NamedTuple

from claude_ops import footprint, proclist

#: how long one may run without the program that started it before it counts as left behind
OLDER_THAN_S = 3 * 3600
_BROWSER = re.compile(r"chrom|msedge|microsoft edge|brave|firefox", re.IGNORECASE)
_PROFILE = re.compile(r"^--?(?:user-data-dir|profile)=(.+)$")
_TEMPORARY = re.compile(r"^(?:/private)?/(?:tmp|var/tmp|var/folders)/")


class Left(NamedTuple):
    pids: tuple[int, ...]   # its processes that run, the ones launchd adopted first
    started: float          # when the oldest of them started, in seconds since the epoch
    profile: str | None     # the folder of its profile, which often names the tool, or None when it was given none
    gb: float               # the memory they hold


def profile_of(words: list[str]) -> str | None:
    """The profile folder that a browser was started with, or None when its words name none."""
    for i, word in enumerate(words):
        if found := _PROFILE.match(word):
            return found.group(1)
        if word in ("-profile", "--profile", "--user-data-dir") and i + 1 < len(words):
            return words[i + 1]
    return None


def for_a_program(words: list[str] | None) -> bool:
    """Whether these are the words of a browser that a program started for itself."""
    if not words or not _BROWSER.search(words[0].rsplit("/", 1)[-1]):
        return False
    if any(w in ("-headless", "--headless") or w.startswith("--headless=") for w in words[1:]):
        return True
    return bool(_TEMPORARY.match(profile_of(words) or ""))


def left(older_than_s: float = OLDER_THAN_S, *, rows=None, now: float | None = None,
         size=footprint.footprint_gb) -> list[Left] | None:
    """The browsers left behind, the one with the most memory first, or None when the processes could not be read.

    Processes that share a profile are one browser, also when its main process has ended and only its helpers go on. `rows` is
    `proclist.snapshot()`'s answer, for a caller that has it already."""
    rows = proclist.snapshot() if rows is None else rows
    if rows is None:
        return None
    now = time.time() if now is None else now
    children: dict[int, list[int]] = {}
    for pid, (row, _) in rows.items():
        children.setdefault(row.ppid, []).append(pid)
    found: dict[object, list[int]] = {}
    for pid, (row, words) in sorted(rows.items(), key=lambda item: item[1][0].started):
        if row.ppid == 1 and not row.ended and for_a_program(words):
            found.setdefault(profile_of(words) or pid, []).append(pid)
    out = []
    for key, adopted in found.items():
        pids = list(adopted)
        for pid in pids:            # it grows while it is read, so the children of children are in it
            pids += [c for c in children.get(pid, []) if c not in pids and not rows[c][0].ended]
        started = min(rows[pid][0].started for pid in adopted)
        # a tool that uses one profile again and again is not left behind while a new browser of it has just started
        if now - max(rows[pid][0].started for pid in adopted) >= older_than_s:
            out.append(Left(tuple(pids), started, key if isinstance(key, str) else None,
                            sum(gb for pid in pids if (gb := size(pid)) is not None)))
    return sorted(out, key=lambda one: -one.gb)


def main(argv: list[str] | None = None) -> int:
    import argparse   # noqa: PLC0415
    ap = argparse.ArgumentParser(prog="claude-ops left-browsers", description="List browsers that a test or a tool left "
                                 "running: launchd is their parent, and they have no window or a temporary profile. Ends nothing.")
    ap.add_argument("--hours", type=float, default=OLDER_THAN_S / 3600, help="how long one has to run to count (default 3)")
    found = left(ap.parse_args(argv).hours * 3600)
    if found is None:
        print("left-browsers: the processes could not be read", file=sys.stderr)
        return 2
    for one in found:
        print(f"{one.gb:.2f} GB in {len(one.pids)} process(es) since {time.strftime('%Y-%m-%d %H:%M', time.localtime(one.started))}, "
              f"first pid {one.pids[0]}, {one.profile or 'no profile folder named'}")
    print(f"{len(found)} browser(s) left behind, {sum(one.gb for one in found):.2f} GB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
