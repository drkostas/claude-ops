"""mcp_share: one stdio server for many sessions, started at the first call and stopped when idle."""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from claude_ops import mcp_http, mcp_share

SRC = str(Path(mcp_share.__file__).resolve().parents[1])

#: a stdio server that writes down each start and each question, and can be told how to behave
SERVER = '''
import json, os, sys, time, threading
log = open(os.environ["FAKE_LOG"], "a", buffering=1)
log.write("start %d\\n" % os.getpid())
print("a line that is not the protocol", flush=True)
out = threading.Lock()
def say(o):
    with out:
        print(json.dumps(o), flush=True)
def call(m):
    a = m["params"].get("arguments") or {}
    if a.get("die"):
        os._exit(7)
    if a.get("wait"):
        while not os.path.exists(a["wait"]):
            time.sleep(0.01)
    if a.get("ask"):
        say({"jsonrpc": "2.0", "id": "s1", "method": "roots/list"})
    if a.get("odd"):
        for o in ({"method": 5}, {"method": None, "id": 1}, {"id": [1], "result": {}}, {"id": {}, "result": {}}, {"id": None, "error": {}}, [], 3):
            say(o)
    if a.get("changed"):
        say({"jsonrpc": "2.0", "method": "notifications/%s/list_changed" % a["changed"]})
    say({"jsonrpc": "2.0", "id": m["id"], "result": {"content": [{"type": "text", "text": str(a.get("say"))}]}})
for line in sys.stdin:
    m = json.loads(line)
    log.write("got %s\\n" % (m.get("method") or "answer " + json.dumps(m.get("error"))))
    if m.get("method") == "initialize":
        say({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake"},
             "capabilities": {"tools": {"listChanged": True}, "prompts": {}, "resources": {"subscribe": True}}, "instructions": "read me"}})
    elif m.get("method") == "tools/list":
        page = (m.get("params") or {}).get("cursor")
        say({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": [{"name": page or "first"}]}})
    elif m.get("method", "").endswith("/list"):
        starts = sum(l.startswith("got " + m["method"]) for l in open(os.environ["FAKE_LOG"]))
        say({"jsonrpc": "2.0", "id": m["id"], "result": {m["method"].split("/")[-2]: ["asked %d" % starts]}})
    elif m.get("method") == "tools/call":
        threading.Thread(target=call, args=(m,)).start()
    elif m.get("method") == "nothing/here":
        say({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "no such method"}})
end = time.monotonic() + 120                     # so that one a failed test left behind goes by itself
while os.environ.get("FAKE_STAYS") and time.monotonic() < end:      # a server that does not end when its input does
    time.sleep(0.05)
'''


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def fake(tmp_path):
    (tmp_path / "server.py").write_text(SERVER)
    log = tmp_path / "log"
    log.write_text("")
    clock = Clock()
    shared = mcp_share.Shared([sys.executable, str(tmp_path / "server.py")], idle_s=100, call_s=20, clock=clock,
                              env={**os.environ, "FAKE_LOG": str(log)})
    shared.clock, shared.log = clock, lambda: log.read_text().splitlines()
    shared.starts = lambda: sum(line.startswith("start") for line in shared.log())
    yield shared
    shared.stop()


def ask(shared, method, params=None, mid=1):
    return shared.answer({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def call(shared, mid=1, **args):
    return ask(shared, "tools/call", {"name": "t", "arguments": args}, mid)


def text(answer):
    return answer["result"]["content"][0]["text"]


def until(what, s=20):
    end = time.monotonic() + s
    while not what():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.01)


def test_nothing_runs_until_something_is_asked(fake):
    assert ask(fake, "ping")["result"] == {}
    assert fake.answer({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert fake.starts() == 0 and fake.pid is None
    assert ask(fake, "initialize")["result"]["serverInfo"] == {"name": "fake"}
    assert fake.starts() == 1


def test_many_sessions_share_one_copy_and_ask_it_who_it_is_once(fake):
    for n in range(5):
        said = ask(fake, "initialize", mid=n)
        assert said["id"] == n and said["result"]["instructions"] == "read me"
        assert ask(fake, "tools/list", mid=f"b{n}")["result"]["tools"] == [{"name": "first"}]
    assert fake.starts() == 1
    assert fake.log().count("got initialize") == 1 and fake.log().count("got tools/list") == 1


def test_what_a_session_asks_when_it_connects_starts_nothing(fake):
    """A new session asks who the server is and what it lists. None of that may start a stopped server."""
    call(fake)
    fake.stop()
    assert ask(fake, "server/discover")["error"]["code"] == -32601     # so the client goes on with initialize
    for method in ("initialize", "tools/list", "prompts/list", "resources/list", "resources/templates/list"):
        assert "result" in ask(fake, method), method
    assert fake.starts() == 1 and fake.pid is None
    call(fake, changed="prompts")
    assert ask(fake, "prompts/list")["result"] == {"prompts": ["asked 3"]}     # at each start, and after the change


def test_a_later_page_of_tools_is_asked_for_and_never_kept(fake):
    ask(fake, "tools/list")
    assert ask(fake, "tools/list", {"cursor": "second"})["result"]["tools"] == [{"name": "second"}]
    assert ask(fake, "tools/list")["result"]["tools"] == [{"name": "first"}]


def test_it_does_not_promise_announcements_it_cannot_deliver(fake):
    assert ask(fake, "initialize")["result"]["capabilities"] == {"tools": {}, "prompts": {}, "resources": {}}


def test_two_sessions_using_the_same_id_each_get_their_own_answer(fake, tmp_path):
    gate, got = tmp_path / "gate", {}
    slow = threading.Thread(target=lambda: got.update(slow=call(fake, mid=1, say="slow", wait=str(gate))))
    slow.start()
    until(lambda: "got tools/call" in fake.log())
    got["quick"] = call(fake, mid=1, say="quick")        # answered while the first still waits
    assert text(got["quick"]) == "quick" and "slow" not in got
    gate.write_text("")
    slow.join(20)
    assert text(got["slow"]) == "slow" and got["slow"]["id"] == 1


def test_sessions_that_arrive_together_start_it_once(fake):
    threads = [threading.Thread(target=call, args=(fake,)) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert fake.starts() == 1


def test_it_is_stopped_when_idle_and_started_by_the_next_call(fake):
    call(fake)
    fake.clock.now = 99
    assert not fake.stop_if_idle() and fake.pid
    fake.clock.now = 100
    assert fake.stop_if_idle() and fake.pid is None
    assert not fake.stop_if_idle()                       # nothing is left to stop
    # a new session that only looks starts nothing, and a call does
    assert ask(fake, "initialize")["result"]["serverInfo"] and ask(fake, "tools/list")["result"]["tools"]
    assert fake.starts() == 1
    assert text(call(fake, say="again")) == "again" and fake.starts() == 2


def test_a_call_that_takes_long_is_not_idle(fake, tmp_path):
    gate, got = tmp_path / "gate", []
    t = threading.Thread(target=lambda: got.append(call(fake, say="done", wait=str(gate))))
    t.start()
    until(lambda: "got tools/call" in fake.log())
    fake.clock.now = 5000
    assert not fake.stop_if_idle()
    gate.write_text("")
    t.join(20)
    assert text(got[0]) == "done"
    assert not fake.stop_if_idle()                       # the idle time counts from its answer
    fake.clock.now = 5100
    assert fake.stop_if_idle()


def test_a_server_that_dies_is_said_and_the_call_is_not_made_again(fake):
    said = call(fake, die=True)
    assert "ended (exit 7)" in said["error"]["message"]
    assert fake.log().count("got tools/call") == 1
    assert text(call(fake, say="back")) == "back" and fake.starts() == 2


@pytest.mark.parametrize("then", ["the next call", "a stop", "an idle stop"])
@pytest.mark.parametrize("waitid", [True, False])
def test_a_process_number_is_signalled_only_while_it_is_the_servers(fake, monkeypatch, then, waitid):
    """A server that ended by itself gives its number back, and the system may give it to anything else."""
    if waitid and not hasattr(os, "waitid"):
        pytest.skip("this Python cannot look at a process without reaping it")
    if not waitid:
        monkeypatch.delattr(os, "waitid", raising=False)
    call(fake)
    old, sent, real = fake._proc, [], os.killpg

    def killpg(group, sig):
        if group == old.pid:
            sent.append((sig, old.returncode))
        return real(group, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    said = []
    dies = threading.Thread(target=lambda: said.append(call(fake, die=True)))
    with fake._ending:                                   # it has ended, and its group is not ended yet
        dies.start()
        until(lambda: fake.pid is None)
        if waitid:
            assert old.returncode is None                # looking did not reap it, so its number is still its own
    dies.join()
    assert "exit 7" in said[0]["error"]["message"]
    until(lambda: getattr(old, "group_ended", False))
    assert [sig for sig, _ in sent if sig] == [signal.SIGTERM]
    if waitid:
        assert sent[0] == (signal.SIGTERM, None)
    sent.clear()
    if then == "the next call":
        assert text(call(fake, say="new")) == "new"
    elif then == "a stop":
        fake.stop()
    else:
        fake.clock.now += 1000
        fake.stop_if_idle()
    assert sent == []


def test_an_odd_line_from_the_server_stops_nothing(fake):
    assert text(call(fake, odd=True, say="here")) == "here"
    assert text(call(fake, say="again")) == "again" and fake.starts() == 1


def test_a_path_outside_the_named_folder_never_reaches_the_server(fake, tmp_path, monkeypatch):
    kept, beside = tmp_path / "kept", tmp_path / "kept-too"
    for folder in (kept / "sub", beside):
        folder.mkdir(parents=True)
        (folder / "a.txt").write_text("x")
    (kept / "out").symlink_to(beside)
    (kept / "in").symlink_to(kept / "sub")
    fake.path_in = mcp_share.Shared([], path_in={"file": str(kept)}).path_in
    for bad in (beside / "a.txt", kept / ".." / "kept-too" / "a.txt", kept / "out" / "a.txt", "/etc/hosts", "", "a.txt", "a\0b"):
        said = call(fake, file=str(bad))["error"]
        assert said["code"] == -32602 and "file must be the whole path of a file in" in said["message"], bad
    monkeypatch.chdir(kept)                  # where a value that is no whole path would be taken for a file in the folder
    for bad in ("sub/a.txt", "a.txt", "", "~/a.txt", "$HOME/a.txt", f"file://{beside}/a.txt"):
        assert call(fake, file=bad)["error"]["code"] == -32602, bad
    for bad in (None, 5, ["/etc/hosts"], {"a": 1}):
        assert call(fake, file=bad)["error"]["code"] == -32602, bad
    assert fake.starts() == 0
    for good in (kept / "sub" / "a.txt", kept / "in" / "a.txt", kept / "sub" / ".." / "not-there"):
        assert text(call(fake, file=str(good), say="read")) == "read", good
    assert text(call(fake, say="no path")) == "no path"


def test_the_folder_of_a_path_is_named_whole(capsys, monkeypatch):
    monkeypatch.setattr(mcp_http, "serve", lambda *a, **k: 0)    # so a missing refusal opens nothing
    for bad in ("path", "=/tmp", "path=", "path=some/folder"):
        assert mcp_share.main(["--listen", "127.0.0.1:0", "--path-in", bad, "--", "true"]) == 2
        assert "write ARG=FOLDER" in capsys.readouterr().err


def test_a_command_that_cannot_start_is_said():
    shared = mcp_share.Shared(["/nonexistent/server"])
    assert "could not be started" in ask(shared, "tools/list")["error"]["message"]
    shared = mcp_share.Shared([sys.executable, "-c", "raise SystemExit(3)"])
    assert "ended" in ask(shared, "tools/list")["error"]["message"]


def test_no_answer_in_time_is_said(fake, tmp_path):
    call(fake)
    fake.call_s = 0.2
    assert "no answer within" in call(fake, wait=str(tmp_path / "never"))["error"]["message"]
    (tmp_path / "never").write_text("")


def test_the_servers_own_error_is_passed_on(fake):
    assert ask(fake, "nothing/here")["error"] == {"code": -32601, "message": "no such method"}


def test_a_changed_tool_list_is_asked_for_again(fake):
    ask(fake, "tools/list")
    call(fake, changed="tools")
    ask(fake, "tools/list")
    assert fake.log().count("got tools/list") == 2


def test_a_server_that_asks_the_session_something_is_told_it_cannot(fake):
    assert text(call(fake, ask=True, say="x")) == "x"
    until(lambda: any("cannot ask a session" in line for line in fake.log()))


def test_a_stop_during_a_slow_start_does_not_wait_for_it():
    shared = mcp_share.Shared([sys.executable, "-c", "import time; time.sleep(600)"], call_s=600)
    got = []
    t = threading.Thread(target=lambda: got.append(ask(shared, "tools/list")))
    t.start()
    until(lambda: shared.pid)
    began = time.monotonic()
    shared.stop()
    t.join(20)
    assert time.monotonic() - began < 20 and "ended" in got[0]["error"]["message"]


# -- over HTTP, as a program of its own ---------------------------------------------------------------

def post(url, body, **headers):
    req = urllib.request.Request(url, body if isinstance(body, bytes) else json.dumps(body).encode(),
                                 {"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None


@pytest.fixture
def program(tmp_path, request):
    (tmp_path / "server.py").write_text(SERVER)
    (tmp_path / "log").write_text("")
    token = tmp_path / "token"
    token.write_text("a-made-up-word\n")
    token.chmod(0o600)
    p = subprocess.Popen([sys.executable, "-m", "claude_ops.mcp_share", "--listen", "127.0.0.1:0", "--token-file", str(token),
                          *getattr(request, "param", []), "--", sys.executable, str(tmp_path / "server.py")], stderr=subprocess.PIPE, text=True,
                         env={**os.environ, "PYTHONPATH": SRC, "FAKE_LOG": str(tmp_path / "log"),
                              "FAKE_STAYS": "1"})
    p.url = p.stderr.readline().split()[2]
    yield p
    p.terminate()                # never kill: a killed program cannot end its server, which then stays
    try:
        p.wait(20)
    finally:
        p.kill()
        p.wait()
    for line in (tmp_path / "log").read_text().splitlines():
        if line.startswith("start "):
            with pytest.raises(ProcessLookupError):
                os.kill(int(line.split()[1]), 0)


ME = {"Authorization": "Bearer a-made-up-word"}
HELLO = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}


def test_a_request_needs_the_token_and_no_foreign_origin(program, tmp_path):
    assert post(program.url, HELLO)[0] == 401
    assert post(program.url, HELLO, Authorization="Bearer a-made-up-wor")[0] == 401
    assert post(program.url, HELLO, **ME, Origin="https://example.org")[0] == 403
    assert (tmp_path / "log").read_text() == ""          # none of them reached the server
    assert post(program.url, HELLO, **ME)[1]["result"]["serverInfo"] == {"name": "fake"}
    assert post(program.url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, **ME) == (202, None)
    assert post(program.url, b"not json", **ME)[0] == 400


@pytest.mark.parametrize("program", [["--warm"]], indirect=True)
def test_a_warm_server_is_ready_before_anybody_asks(program, tmp_path):
    until(lambda: (tmp_path / "log").read_text().count("got resources/templates/list") == 1)      # the last it is asked
    assert program.stderr.readline().startswith("started the server in ")
    before = (tmp_path / "log").read_text()
    assert before.count("got initialize") == 1 and before.count("got tools/list") == 1
    assert post(program.url, HELLO, **ME)[1]["result"]["serverInfo"] == {"name": "fake"}
    assert (tmp_path / "log").read_text() == before       # the session was answered from what was kept
    program.terminate()
    assert program.wait(20) == 0
    with pytest.raises(ProcessLookupError):
        os.kill(int(before.split()[1]), 0)


def test_a_warm_start_that_fails_is_said_and_asked_for_again(fake):
    good, fake.command = fake.command, ["/nowhere/at-all"]
    assert "could not be started" in fake.warm()
    fake.command = good
    assert fake.warm() is None and fake.starts() == 1
    assert text(call(fake, say="hi")) == "hi" and fake.starts() == 1


def test_nothing_is_started_after_the_end(fake):
    """The program ends while a warm start, or a request, is about to start the server."""
    call(fake)
    fake.close()
    assert fake.starts() == 1 and fake.pid is None
    assert "being stopped" in fake.warm() and "being stopped" in call(fake)["error"]["message"]
    assert fake.starts() == 1 and fake.pid is None


def test_a_start_that_came_first_is_ended_by_the_end(fake, monkeypatch):
    """The start passed the look at the end just before it: the end waits for it, and then ends what it started."""
    began, go, real = threading.Event(), threading.Event(), subprocess.Popen

    def held(*a, **k):
        began.set()
        go.wait(20)
        return real(*a, **k)
    monkeypatch.setattr(mcp_share.subprocess, "Popen", held)
    start = threading.Thread(target=fake.warm)
    start.start()
    assert began.wait(20)
    end = threading.Thread(target=fake.close)
    end.start()
    until(lambda: fake._closed)
    go.set()
    start.join(20)
    end.join(20)
    assert not start.is_alive() and not end.is_alive() and fake.starts() == 1 and fake.pid is None


def test_an_address_in_use_starts_no_server(tmp_path, capfd, monkeypatch):
    began = []
    monkeypatch.setattr(mcp_share.Shared, "warm", lambda self: began.append(1))
    with socket.create_server(("127.0.0.1", 0)) as taken:
        at = f"127.0.0.1:{taken.getsockname()[1]}"
        assert mcp_share.main(["--listen", at, "--warm", "--", "true"]) == 1
    assert not began and "cannot be used" in capfd.readouterr().err


def test_ending_the_program_ends_the_server(program, tmp_path):
    post(program.url, HELLO, **ME)
    child = int((tmp_path / "log").read_text().split()[1])
    os.kill(child, 0)
    program.terminate()
    assert program.wait(20) == 0
    try:
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
    finally:
        try:
            os.kill(child, signal.SIGKILL)               # so a failure here leaves nothing running
        except ProcessLookupError:
            pass


def test_a_server_behind_a_wrapper_ends_with_it(tmp_path):
    """The wrapper stays the parent of the server, and this server does not end when its input does."""
    (tmp_path / "server.py").write_text(SERVER)
    log = tmp_path / "log"
    log.write_text("")
    shared = mcp_share.Shared(["/bin/sh", "-c", '"$0" "$1"; exit $?', sys.executable, str(tmp_path / "server.py")],
                              env={**os.environ, "FAKE_LOG": str(log), "FAKE_STAYS": "1"})
    pids = []

    def server():
        call(shared)
        pids.append(int([line for line in log.read_text().splitlines() if line.startswith("start")][-1].split()[1]))
        return pids[-1]

    def gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    try:
        first = server()
        assert first != shared.pid                       # it really runs behind the wrapper
        shared.stop()
        until(lambda: gone(first), 5)
        second, wrapper = server(), shared.pid
        os.kill(wrapper, signal.SIGKILL)                 # the wrapper alone dies, and the server is left
        until(lambda: shared.pid is None)
        assert not gone(second)
        third = server()
        until(lambda: gone(second), 5)
        assert not gone(third)
    finally:
        shared.stop()
        for pid in pids:
            if not gone(pid):
                os.kill(pid, signal.SIGKILL)


def test_an_address_others_can_reach_needs_a_token(capsys, monkeypatch):
    monkeypatch.setattr(mcp_http, "serve", lambda *a, **k: 0)    # so a missing refusal opens nothing
    for where in ("0.0.0.0:0", "192.0.2.1:0", "[::]:0", "example.org:0"):
        assert mcp_share.main(["--listen", where, "--", "true"]) == 2
        assert "name a --token-file" in capsys.readouterr().err
    assert all(mcp_http.loopback(h) for h in ("127.0.0.1", "127.0.0.2", "::1", "localhost"))


def test_a_token_others_can_read_is_refused(tmp_path, capsys):
    f = tmp_path / "token"
    f.write_text("a-made-up-word")
    f.chmod(0o644)
    assert mcp_share.main(["--token-file", str(f), "--", "true"]) == 2
    assert "can be read by others" in capsys.readouterr().err
    f.chmod(0o600)
    assert mcp_share.read_token(str(f)) == "a-made-up-word"
    f.write_text("\n")
    with pytest.raises(ValueError):
        mcp_share.read_token(str(f))


def test_a_token_file_is_made_once_for_its_owner_alone(tmp_path):
    f = tmp_path / "token"
    first = mcp_share.read_token(str(f))
    assert len(first) == 64 and f.stat().st_mode & 0o777 == 0o600
    assert mcp_share.read_token(str(f)) == first


def test_a_plugins_server_is_found_again_after_an_update(tmp_path):
    installed, log = tmp_path / "installed_plugins.json", tmp_path / "log"
    log.write_text("")
    for v in ("1", "2"):
        (tmp_path / v).mkdir()
        (tmp_path / v / "server.py").write_text(SERVER.replace('"fake"', f'"version {v}"'))

    def version(v):
        installed.write_text(json.dumps({"plugins": {"docs@market": [{"installPath": str(tmp_path / v)}]}}))

    command = [sys.executable, "${CLAUDE_PLUGIN_ROOT}/server.py"]
    shared = mcp_share.Shared(lambda: mcp_share.in_plugin(command, "docs@market", installed),
                              env={**os.environ, "FAKE_LOG": str(log)})
    try:
        version("1")
        assert ask(shared, "initialize")["result"]["serverInfo"] == {"name": "version 1"}
        version("2")
        shared.stop()
        call(shared)
        assert ask(shared, "initialize")["result"]["serverInfo"] == {"name": "version 2"}
        installed.write_text('{"plugins": {}}')
        shared.stop()
        assert "docs@market is not in" in call(shared)["error"]["message"]
    finally:
        shared.stop()


def test_where_to_listen():
    assert mcp_http.listen_at("127.0.0.1:8770") == ("127.0.0.1", 8770)
    assert mcp_http.listen_at("8770") == mcp_http.listen_at(":8770") == ("127.0.0.1", 8770)
