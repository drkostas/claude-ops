"""spotlight — how many files the Mac's own search (Spotlight) knows in a folder.

Spotlight can stop working without a word. Its server hangs or its index is lost, the settings still say "Indexing
enabled", and every search then answers with no error and nothing found. `known()` counts what it would find, so a
watcher can compare a folder that is never empty with what the search says about it.

    from claude_ops import spotlight
    spotlight.known(["/System/Applications", "~/Documents"])      # {"/System/Applications": 53, "~/Documents": 0}

A count of 0 means that the search answered and knows no file there. None means that it did not answer. macOS only.

It can also keep every old file and learn of no new one, which no count shows. `behind_hours(folder)`, called once an hour,
leaves a small file in `folder` each time and says how many hours of those files the search does not know. ⚠️ A count over
a whole home folder can take minutes on a busy Mac. This asks about one small folder.

    spotlight.behind_hours("~/Library/Application Support/me/search-proof")     # 0.0, or 31.2 when it stands still
"""
from __future__ import annotations

import datetime as dt
import os
import pathlib
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Mapping, Sequence

#: every file that has a type, which is every file Spotlight indexes. ⚠️ `kMDItemFSName == "*"` answers 0 even where
#: the index is whole, so a count with it proves nothing.
ANY_FILE = 'kMDItemContentTypeTree == "public.item"'
MDFIND = "/usr/bin/mdfind"
#: the names of the files `behind_hours` leaves, which carry the time they were written at
PROOF = re.compile(r"^search-proof-(\d{8}T\d{6})Z\.txt$")
#: they are removed by the first call after this many hours, so an answer of `behind_hours` is hardly ever higher
KEEP_HOURS = 72


def count(folder: str, *, query: str = ANY_FILE, timeout: float = 30, env: Mapping[str, str] | None = None,
          program: str = MDFIND) -> int | None:
    """How many files under `folder` the search knows, or None when it cannot run, fails or does not answer in
    `timeout` seconds."""
    try:
        r = subprocess.run([program, "-count", "-onlyin", os.path.expanduser(folder), query], capture_output=True,
                           text=True, timeout=timeout, env=dict(env) if env is not None else None)
    except (OSError, subprocess.SubprocessError):
        return None
    said = re.search(r"^(\d+)\s*$", r.stdout, re.M)
    return int(said.group(1)) if r.returncode == 0 and said else None


def known(folders: Sequence[str], **how) -> dict[str, int | None]:
    """{folder: `count(folder)`} for each of `folders`, asked at the same time."""
    if not folders:
        return {}
    with ThreadPoolExecutor(min(8, len(folders))) as pool:
        return dict(zip(folders, pool.map(lambda f: count(f, **how), folders)))


def behind_hours(folder: str, *, now: dt.datetime | None = None, timeout: float = 30,
                 env: Mapping[str, str] | None = None, program: str = MDFIND) -> float | None:
    """How many hours of new files the search does not know. Each call asks for the files that earlier calls left in
    `folder`, then leaves one more and removes those of more than KEEP_HOURS ago. The answer is the age of the oldest one
    the search does not know, 0.0 when it knows them all. None on the first call, when the search does not answer in
    `timeout` seconds, and when `folder` cannot be written. The search learns of files in the order they were made, so the
    files it knows are taken to be the oldest. `folder` holds nothing else, and has to be one the search reads: a folder
    left out in its settings, and one whose name begins with a dot, always read as behind."""
    at = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    here = pathlib.Path(folder).expanduser()
    try:
        here.mkdir(parents=True, exist_ok=True)
        left = sorted(p.name for p in here.iterdir() if PROOF.match(p.name))
    except OSError:
        return None

    def hours(name: str) -> float:
        made = dt.datetime.strptime(PROOF.match(name).group(1), "%Y%m%dT%H%M%S").replace(tzinfo=dt.timezone.utc)
        return (at - made).total_seconds() / 3600

    # each name is asked for, so a removed file that the search still remembers is not counted
    query = " || ".join(f'kMDItemFSName == "{name}"' for name in left)
    knows = count(str(here), query=query, timeout=timeout, env=env, program=program) if left else None
    try:
        (here / f"search-proof-{at:%Y%m%dT%H%M%S}Z.txt").write_text("This file shows whether the Mac's search learns of new files.\n")
        for name in left:
            if hours(name) > KEEP_HOURS:
                (here / name).unlink(missing_ok=True)
    except OSError:
        return None
    if knows is None:
        return None
    return round(max(0.0, hours(left[knows])), 1) if knows < len(left) else 0.0
