"""Run a program's updater once for a whole machine, and say what it did.

A program that updates itself in the background does so in every copy that is open. With many sessions
open, each downloads the same release, they share the line, and none may finish before its own time limit.
The way out is one download for all of them: switch the background check off (for Claude Code,
`DISABLE_AUTOUPDATER=1` in the `env` of its settings file, which leaves `claude update` working) and run
the updater from one scheduled job:

    from claude_ops import updater
    newest = updater.latest_claude()
    if newest and updater.newer(newest, config.installed_version()):
        size = updater.claude_download_size(newest)
        result = updater.run_once([str(config.CLAUDE_BIN), "update"], config.installed_version,
                                  lock="/path/to/update.lock",
                                  limit_s=updater.time_limit(size, slowest=80_000))
        print(result.outcome, result.before, result.after)

What it holds to:

- One at a time. The lock is held by the updater's own process too, so a caller that ends early leaves no
  room for a second download beside the first. A second caller gets `busy` at once and starts nothing.
- The version decides, never the exit code. `updated` means the installed version read after the run
  differs from the one read before. An updater that exits 0 and changed nothing is `unchanged`.
- A version that could not be read is None, and the outcome is then `unknown`, never a guess.
- The time limit comes from the size of the download and the slowest speed worth waiting for. When it
  passes, the updater and everything it started are ended.

`claude update` has a limit of its own as well. Measured with 2.1.355, one try is given up after about ten
minutes ("Download timed out: exceeded the total deadline"), and a run ends with exit 1 after two. A release
of 120 MB therefore needs about 200 KB/s, which a line shared with many background downloads cannot give.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import platform
import re
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

#: where Claude Code's native installer reads its releases
CLAUDE_RELEASES = "https://downloads.claude.ai/claude-code-releases"
VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
#: how much of the end of the updater's output a result keeps
SAID_CHARS = 2000
#: between the request to end and the forced end of an updater past its limit
END_GRACE_S = 10
#: what a time limit adds to the download itself: checking, unpacking and a first try that failed
SETUP_S = 300


@dataclass(frozen=True)
class Result:
    """What one run did. `outcome` is one of:

    updated    the installed version changed
    unchanged  the updater exited 0 and the version is the one there was
    failed     it exited with another code, or could not be started, and the version did not change
    timed_out  it was ended at its time limit, and the version did not change
    busy       another run holds the lock, and nothing was started
    unknown    the installed version could not be read before or after
    """
    outcome: str
    before: str | None
    after: str | None
    code: int | None
    seconds: float
    said: str


def time_limit(size: int, slowest: float, setup_s: float = SETUP_S) -> float:
    """Seconds an updater may take to download `size` bytes at no less than `slowest` bytes a second."""
    if size <= 0 or slowest <= 0:
        raise ValueError("a time limit needs a size and a speed above zero")
    return setup_s + size / slowest


def newer(version: str | None, than: str | None) -> bool | None:
    """Whether `version` comes after `than`, by its three numbers. None when either is not a version."""
    if not (version and than and VERSION.fullmatch(version) and VERSION.fullmatch(than)):
        return None
    a, b = ([int(n) for n in re.split(r"[-+]", v)[0].split(".")] for v in (version, than))
    return a > b


def latest_claude(channel: str = "latest", timeout: float = 20, base: str = CLAUDE_RELEASES) -> str | None:
    """The version Claude Code's release channel (`latest` or `stable`) names now, or None when it could not
    be read. A few bytes, so it can be asked often."""
    try:
        with urllib.request.urlopen(f"{base}/{channel}", timeout=timeout) as r:
            text = r.read(200).decode("utf-8", "replace").strip()
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return text if VERSION.fullmatch(text) else None


def claude_platform() -> str:
    """This machine's name in Claude Code's releases, such as `darwin-arm64`."""
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(platform.machine().lower(), platform.machine().lower())
    return f"{platform.system().lower()}-{arch}"


def claude_download_size(version: str, where: str | None = None, timeout: float = 20,
                         base: str = CLAUDE_RELEASES) -> int | None:
    """The bytes `claude update` downloads for `version`: the compressed program, or the plain one when the
    release has no compressed copy. None when neither answers."""
    for name in ("claude.zst", "claude"):
        ask = urllib.request.Request(f"{base}/{version}/{where or claude_platform()}/{name}", method="HEAD")
        try:
            with urllib.request.urlopen(ask, timeout=timeout) as r:
                size = int(r.headers.get("Content-Length") or 0)
        except (OSError, ValueError, urllib.error.URLError):
            continue
        if size > 0:
            return size
    return None


def _end(proc: subprocess.Popen) -> None:
    """End an updater and everything it started: asked first, forced after END_GRACE_S."""
    for sig, wait in ((signal.SIGTERM, END_GRACE_S), (signal.SIGKILL, None)):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            proc.wait(wait)
        except subprocess.TimeoutExpired:
            continue
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)     # what the updater started and left behind


def run_once(argv: Sequence[str], version: Callable[[], str | None], *, lock: os.PathLike | str, limit_s: float,
             env: Mapping[str, str] | None = None) -> Result:
    """Run the updater `argv` once, unless another run holds `lock`. `version` reads the installed version,
    and is called before and after. The updater gets no terminal and no input."""
    if limit_s <= 0:
        raise ValueError("limit_s must be above zero")
    began = time.monotonic()
    Path(lock).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return Result("busy", None, None, None, 0.0, "another update is running")
        before = version()
        code, late = None, False
        with tempfile.TemporaryFile() as out:
            try:
                # the lock's descriptor goes with the updater, so the lock lasts as long as the download does
                proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                        env=None if env is None else dict(env), start_new_session=True, pass_fds=(fd,))
            except OSError as e:
                said = f"could not start: {e.strerror or type(e).__name__}"
            else:
                try:
                    code = proc.wait(limit_s)
                except subprocess.TimeoutExpired:
                    late = True
                    _end(proc)
                    code = proc.returncode
                out.seek(max(0, out.seek(0, os.SEEK_END) - 4 * SAID_CHARS))
                said = _ANSI.sub("", out.read().decode("utf-8", "replace")).strip()[-SAID_CHARS:]
        after = version()
        if before is None or after is None:
            outcome = "unknown"
        elif after != before:
            outcome = "updated"
        elif late:
            outcome = "timed_out"
        else:
            outcome = "unchanged" if code == 0 else "failed"
        return Result(outcome, before, after, code, round(time.monotonic() - began, 1), said)
    finally:
        os.close(fd)
