"""spotlight — how many files the Mac's own search (Spotlight) knows in a folder.

Spotlight can stop working without a word. Its server hangs or its index is lost, the settings still say "Indexing
enabled", and every search then answers with no error and nothing found. `known()` counts what it would find, so a
watcher can compare a folder that is never empty with what the search says about it.

    from claude_ops import spotlight
    spotlight.known(["/System/Applications", "~/Documents"])      # {"/System/Applications": 53, "~/Documents": 0}

A count of 0 means that the search answered and knows no file there. None means that it did not answer. macOS only.
"""
from __future__ import annotations

import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Mapping, Sequence

#: every file that has a type, which is every file Spotlight indexes. ⚠️ `kMDItemFSName == "*"` answers 0 even where
#: the index is whole, so a count with it proves nothing.
ANY_FILE = 'kMDItemContentTypeTree == "public.item"'
MDFIND = "/usr/bin/mdfind"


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
