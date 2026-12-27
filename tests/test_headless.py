"""A browser started for one block is over at the end of it, and one somebody else is using is never ended."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

from claude_ops import headless, waiting


class Session:
    def __init__(self, answer):
        self.answer, self.detached = answer, False

    def send(self, method):
        assert method == "SystemInfo.getProcessInfo"
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"processInfo": self.answer}

    def detach(self):
        self.detached = True


class Browser:
    """A stand-in that keeps the order of what is done to it."""

    def __init__(self, answer, done):
        self.session, self.done = Session(answer), done

    def new_browser_cdp_session(self):
        return self.session

    def close(self):
        self.done.append("close")


def told(pid):
    return [{"type": "renderer", "id": 1}, {"type": "browser", "id": pid}, {"type": "GPU", "id": 2}]


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def ended(pid):
    """Whether it is gone soon. A process that was ended keeps its id until its parent has read how it ended."""
    return bool(waiting.until(lambda: not running(pid), most=5))


@pytest.fixture
def child():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield p
    p.kill()
    p.wait()


def test_the_process_id_is_the_browser_s_own_and_not_a_helper_s():
    b = Browser(told(4242), [])
    assert headless.process_id(b) == 4242
    assert b.session.detached


def test_a_browser_that_does_not_say_has_no_process_id():
    assert headless.process_id(Browser(RuntimeError("not chromium"), [])) is None
    assert headless.process_id(Browser([{"type": "renderer", "id": 1}], [])) is None


def test_a_browser_this_process_started_is_ended_before_the_wait_for_it(child):
    done = []
    b = Browser(told(child.pid), done)
    assert headless.close(b, kill=lambda pid, sig: done.append((pid, sig))) is True
    assert done == [(child.pid, signal.SIGKILL), "close"]


def test_a_browser_somebody_else_started_is_only_let_go_of():
    """The parent of the tests is as near to a browser of ours as another program's process gets."""
    done = []
    b = Browser(told(os.getppid()), done)
    assert headless.close(b, kill=lambda pid, sig: done.append((pid, sig))) is False
    assert done == ["close"]


def test_a_browser_that_is_gone_already_is_still_closed(child):
    done = []

    def gone(pid, sig):
        raise ProcessLookupError

    assert headless.close(Browser(told(child.pid), done), kill=gone) is True
    assert done == ["close"]


def test_started_here_follows_the_parents_up_and_stops_at_a_loop():
    me = os.getpid()
    assert headless.started_here(30, {30: 20, 20: me, me: 1})
    assert not headless.started_here(30, {30: 20, 20: 1, me: 1})
    assert not headless.started_here(me, {me: 1})
    assert not headless.started_here(30, {30: 20, 20: 30})
    assert not headless.started_here(30, {})


@pytest.fixture(scope="module")
def playwright():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as p:
        try:
            with headless.chromium(p):
                pass
        except Exception as e:   # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {e}")
        yield p


def test_a_real_browser_ends_with_its_block_and_the_next_one_opens(playwright):
    with headless.chromium(playwright) as browser:
        page = browser.new_page()
        page.set_content("<p>hello</p>")
        assert page.inner_text("p") == "hello"
        pid = headless.process_id(browser)
        assert running(pid)
        begun = time.monotonic()
    assert time.monotonic() - begun < 10
    assert ended(pid)
    assert not browser.is_connected()
    with headless.chromium(playwright) as browser:
        assert browser.new_page().evaluate("1 + 1") == 2


def test_an_error_in_the_block_comes_out_and_the_browser_still_ends(playwright):
    with pytest.raises(ZeroDivisionError), headless.chromium(playwright) as browser:
        pid = headless.process_id(browser)
        1 / 0   # noqa: B018
    assert ended(pid)
