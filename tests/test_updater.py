"""The updater runs once for the machine, and the installed version says what it did."""
from __future__ import annotations

import http.server
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_ops import updater

SRC = str(Path(updater.__file__).resolve().parents[1])


def _until(true, within=30.0):
    """Wait for a condition, and fail instead of waiting for ever."""
    end = time.monotonic() + within
    while not true():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.02)


@pytest.fixture
def box(tmp_path):
    """An installed version kept in a file, and a run of a stand-in updater against it."""
    installed = tmp_path / "version"
    installed.write_text("1.0.0")

    class Box:
        path, lock = installed, tmp_path / "locks" / "update.lock"

        @staticmethod
        def version():
            return installed.read_text() or None

        def run(self, script, limit_s=60, **kw):
            return updater.run_once(["/bin/sh", "-c", script, "sh", str(installed)], self.version, lock=self.lock,
                                    limit_s=limit_s, **kw)
    return Box()


def test_a_new_version_is_updated_even_when_the_updater_then_fails(box):
    got = box.run('echo "Updating"; printf 1.0.1 > "$1"')
    assert (got.outcome, got.before, got.after, got.code, got.said) == ("updated", "1.0.0", "1.0.1", 0, "Updating")
    assert box.run('printf 1.0.2 > "$1"; exit 3').outcome == "updated"


def test_exit_0_with_the_same_version_is_unchanged_and_never_updated(box):
    assert box.run("echo Successfully updated").outcome == "unchanged"


def test_another_exit_code_is_failed_with_the_end_of_what_it_said(box):
    got = box.run("echo first; printf '\\033[31mno network\\033[0m\\n' >&2; exit 7")
    assert (got.outcome, got.code) == ("failed", 7)
    assert got.said.endswith("no network")


def test_an_updater_that_is_not_there_is_failed(box):
    got = updater.run_once(["/path/to/nothing"], box.version, lock=box.lock, limit_s=5)
    assert (got.outcome, got.code) == ("failed", None)
    assert "could not start" in got.said


def test_a_version_nobody_could_read_is_unknown(box):
    assert box.run(': > "$1"').outcome == "unknown"


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_past_its_limit_the_updater_and_what_it_started_are_ended(box, tmp_path):
    pids = tmp_path / "pids"
    got = box.run(f"sleep 60 & echo $! > {pids}; wait", limit_s=3)
    assert got.outcome == "timed_out"
    _until(lambda: _gone(int(pids.read_text())))
    assert box.run("true").outcome == "unchanged", "the lock is free again"


def test_an_updater_that_ends_just_inside_its_limit_is_not_timed_out(box):
    assert box.run("sleep 0.3", limit_s=10).outcome == "unchanged"


def test_a_second_run_starts_nothing_while_one_holds_the_lock(box, tmp_path):
    started, go = tmp_path / "started", tmp_path / "go"
    first = []
    t = threading.Thread(target=lambda: first.append(
        box.run(f"touch {started}; until [ -e {go} ]; do sleep 0.02; done")), daemon=True)
    t.start()
    _until(started.exists)
    got = box.run('printf 9.9.9 > "$1"')
    go.touch()
    t.join()
    assert got.outcome == "busy" and box.version() == "1.0.0"
    assert first[0].outcome == "unchanged"
    assert box.run('printf 1.0.1 > "$1"').outcome == "updated", "and once it ended the next one runs"


def test_the_lock_outlives_a_caller_that_was_killed(box, tmp_path):
    started, go = tmp_path / "started", tmp_path / "go"
    code = ("from claude_ops import updater; updater.run_once(['/bin/sh', '-c', "
            f"'touch {started}; until [ -e {go} ]; do sleep 0.02; done'], lambda: '1', lock={str(box.lock)!r}, limit_s=30)")
    caller = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": SRC})
    _until(started.exists)
    caller.kill()
    caller.wait()
    assert box.run("true").outcome == "busy"
    go.touch()
    _until(lambda: box.run("true").outcome == "unchanged")


def test_the_limit_follows_the_size_and_the_speed():
    assert updater.time_limit(120_000_000, 40_000, setup_s=60) == 3060
    for size, speed in ((0, 1), (1, 0)):
        with pytest.raises(ValueError):
            updater.time_limit(size, speed)


def test_versions_compare_by_number_and_not_by_text():
    assert updater.newer("2.1.100", "2.1.99") is True
    assert updater.newer("2.1.99", "2.1.100") is False
    assert updater.newer("2.1.99", "2.1.99") is False
    assert updater.newer(None, "2.1.99") is None and updater.newer("2.1", "2.1.99") is None


@pytest.fixture
def releases():
    """A release server: `latest` names 2.0.1, which has a compressed copy, and 2.0.0 has only the plain one."""
    files = {"/latest": b"2.0.1\n", "/stable": b"<html>not a version</html>",
             "/2.0.1/darwin-arm64/claude.zst": b"x" * 40, "/2.0.1/darwin-arm64/claude": b"x" * 100,
             "/2.0.0/darwin-arm64/claude": b"x" * 90}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = files.get(self.path)
            self.send_response(200 if body else 404)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            if self.command == "GET" and body:
                self.wfile.write(body)
        do_HEAD = do_GET

        def log_message(self, *a):
            pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()
    s.server_close()


def test_the_channel_names_a_version_or_nothing(releases):
    assert updater.latest_claude(base=releases) == "2.0.1"
    assert updater.latest_claude("stable", base=releases) is None, "a page that is no version is not one"
    assert updater.latest_claude("gone", base=releases) is None
    assert updater.latest_claude(base="http://127.0.0.1:9", timeout=2) is None


def test_the_size_is_what_is_downloaded(releases):
    assert updater.claude_download_size("2.0.1", "darwin-arm64", base=releases) == 40
    assert updater.claude_download_size("2.0.0", "darwin-arm64", base=releases) == 90
    assert updater.claude_download_size("1.9.9", "darwin-arm64", base=releases) is None
