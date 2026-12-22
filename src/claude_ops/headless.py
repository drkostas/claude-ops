"""A headless Chromium that is over when you say so.

`browser.close()` asks Chromium to quit and waits up to 30 seconds for it before Playwright ends it by force. On a
busy Mac the browser can miss that request: its main thread sleeps on and the whole 30 seconds pass, whatever the
page did. In 24 closes at a load average of 270 to 430, 20 took the full 30 seconds, on Chromium 145, 147 and 151 and
with `--disable-gpu` or `--no-zygote` alike. SIGTERM is missed the same way.

A browser made by `launch()` has a temporary profile, so nothing in it is worth a tidy end. `chromium` opens one, and at
the end of the block ends it by its own process id, which takes about a hundredth of a second and leaves no process and
no profile folder behind:

    with sync_playwright() as p, headless.chromium(p) as browser:
        page = browser.new_page()

What a context writes when it closes, such as a video, needs `context.close()` before the block ends.

A browser is ended by force only when it is a descendant of this process, so one that was connected to
(`connect_over_cdp`), which may be the browser somebody is using, is only let go of.
"""
from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


def process_id(browser: Any) -> int | None:
    """The process id of a Chromium, as the browser itself gives it, or None when it does not say."""
    try:
        session = browser.new_browser_cdp_session()
        try:
            processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        finally:
            session.detach()
        return next((int(p["id"]) for p in processes if p["type"] == "browser"), None)
    except Exception:   # noqa: BLE001 another browser, or one that is gone, has no such answer
        return None


def _parents() -> dict[int, int]:
    """Every process's parent."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return {int(a): int(b) for a, b in (line.split() for line in out.splitlines() if line.strip())}


def started_here(pid: int, parents: dict[int, int] | None = None) -> bool:
    """Whether this process started `pid`, itself or through a process it started, such as Playwright's driver."""
    above = _parents() if parents is None else parents
    seen: set[int] = set()
    while pid in above and pid not in seen:
        seen.add(pid)
        pid = above[pid]
        if pid == os.getpid():
            return True
    return False


def close(browser: Any, pid: int | None = None, *, kill: Callable[[int, int], None] = os.kill) -> bool:
    """Close a browser made by `launch()` without waiting for it to agree. Whether it was ended by force: a browser that
    this process did not start, or that does not give its process id, is closed as Playwright closes one. `pid` is
    `process_id(browser)` read earlier, for a browser that may have stopped answering since."""
    pid = process_id(browser) if pid is None else pid
    ours = pid is not None and started_here(pid)
    if pid is not None and ours:
        try:
            kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    browser.close()
    return ours


@contextmanager
def chromium(playwright: Any, **options: Any) -> Iterator[Any]:
    """A headless Chromium for one block, ended at the end of it. `options` go to `launch`."""
    browser = playwright.chromium.launch(**{"headless": True, **options})
    pid = process_id(browser)
    try:
        yield browser
    finally:
        close(browser, pid)
