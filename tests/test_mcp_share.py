"""mcp_share: one stdio server for many sessions, started at the first call and stopped when idle."""
import json
import os
import select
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
    elif m.get("method") == "ping":
        say({"jsonrpc": "2.0", "id": m["id"], "result": {}})
    elif m.get("method") == "tools/call" and (m["params"].get("arguments") or {}).get("hang"):
        threading.Event().wait()                 # in the thread that reads: it runs, and does nothing more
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


def test_a_paused_server_has_not_ended(fake):
    """macOS answers the question for ended children with a paused one as well."""
    call(fake, say="before")
    pid = fake.pid
    os.kill(pid, signal.SIGSTOP)
    time.sleep(0.2)
    try:
        assert fake.pid == pid and not fake.stop_if_idle()
        said = waiting(fake, reads=False, say="after") if fake.pid else None
    finally:
        os.kill(pid, signal.SIGCONT)
    assert text(said()[0]) == "after" and fake.starts() == 1
    os.kill(pid, signal.SIGKILL)
    until(lambda: fake.pid is None)                      # and one that was killed has ended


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
        assert "write --path-in ARG=FOLDER" in capsys.readouterr().err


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


def waiting(shared, n=1, reads=True, **args):
    """`n` calls under way, each in a thread. What they were answered is in the list this gives back.

    It waits until all of them are sent and the server has read one of THESE, not one made before them. With an earlier
    call's line in the log it came back before any was sent. The server was not stuck yet, so it answered the question
    whether it is there, that answer was read after the test had moved the clock on, and the silence counted from then.

    `reads` is False for a server that is paused, which reads nothing, so there the calls are only sent."""
    def read():
        return sum("tools/call" in line for line in shared.log())

    said, before, sent, send = [], read(), [], shared._send
    shared._send = lambda proc, msg: (send(proc, msg), sent.append(msg.get("method")))
    threads = [threading.Thread(target=lambda: said.append(call(shared, **args))) for _ in range(n)]
    for t in threads:
        t.start()
    until(lambda: len(shared._waiting) == n == sent.count("tools/call") and (read() > before or not reads))
    shared._send = send

    def answers():
        for t in threads:
            t.join(20)
        return said
    return answers


def looks(shared, seconds, step=15):
    """Look every `step` seconds for so long. The second at which the server was ended, or None."""
    for at in range(step, seconds + 1, step):
        shared.clock.now += step
        if shared.stop_if_stuck():
            return at
    return None


def looks_while_written_to(shared, seconds):
    """`looks`, while somebody is in the middle of writing to the server. It is let go after 20 s, so that an end
    that waits for the writer fails the test and does not hang it."""
    ended = []
    look = threading.Thread(target=lambda: ended.append(looks(shared, seconds)))
    with shared._write:
        look.start()
        look.join(20)
    look.join(20)
    return ended[0]


def pings(shared):
    return shared.log().count("got ping")


def test_a_silence_nobody_waited_in_counts_for_nothing(fake, tmp_path):
    fake._work = lambda group: {group: 1.0}
    said = waiting(fake, wait=str(tmp_path / "go"))
    assert looks(fake, 30) is None                       # so its work has been read once
    until(lambda: fake._asked is None)                   # and its answer, which would count as life after the clock moved
    (tmp_path / "go").touch()
    said()
    fake.clock.now += 5000
    assert not fake.stop_if_stuck()
    said = waiting(fake, hang=True)
    assert looks(fake, 600) in range(120, 151)
    said()


def test_a_server_that_runs_and_does_nothing_is_ended_and_every_call_is_told(fake):
    fake._work = lambda group: {group: 1.0}
    call(fake, say="before")
    said, old = waiting(fake, 3, hang=True), fake.pid
    assert looks(fake, 600) in range(120, 151)
    for answer in said():
        assert answer["error"]["message"].startswith("the server showed no sign of life for 1")
        assert "may have been done" in answer["error"]["message"]
    assert len(said()) == 3
    with pytest.raises(ProcessLookupError):
        os.kill(old, 0)
    assert text(call(fake, say="again")) == "again" and fake.starts() == 2


def test_a_server_that_computes_is_left_alone(fake):
    """It cannot answer whether it is there, since the thread that reads computes."""
    did = iter(range(10 ** 6))
    fake._work = lambda group: {group: next(did)}
    said = waiting(fake, hang=True)
    assert looks(fake, 3000) is None and pings(fake) == 0
    fake._work = lambda group: {group: 5.0}              # and once it stops computing it is found
    assert looks(fake, 600) in range(120, 151)
    said()


def test_a_server_that_waits_for_something_else_is_left_alone(fake, tmp_path):
    """It does no work, and says that it is there each time it is asked."""
    fake._work = lambda group: {group: 1.0}
    said = waiting(fake, wait=str(tmp_path / "go"), say="late")
    for n in range(1, 41):
        fake.clock.now += 15
        before = pings(fake)
        assert not fake.stop_if_stuck()
        if pings(fake) > before or fake._asked is not None:
            until(lambda: fake._asked is None)           # its answer was read
    assert pings(fake) > 10
    (tmp_path / "go").touch()
    assert text(said()[0]) == "late" and fake.starts() == 1


@pytest.mark.parametrize("busy", [1, 7, 30])
def test_a_server_that_was_not_asked_yet_is_left_alone(fake, tmp_path, busy):
    """Somebody was writing to it at each of the first looks, so its silence says nothing."""
    fake._work = lambda group: {group: 1.0}
    said = waiting(fake, wait=str(tmp_path / "go"), say="late")
    assert looks_while_written_to(fake, 15 * busy) is None and pings(fake) == 0
    for _ in range(20):
        fake.clock.now += 15
        assert not fake.stop_if_stuck()
        until(lambda: fake._asked is None)
    (tmp_path / "go").touch()
    assert text(said()[0]) == "late" and pings(fake) > 5


def test_a_question_that_went_out_late_gets_the_whole_time(fake):
    fake._work = lambda group: {group: 1.0}
    said = waiting(fake, hang=True)
    assert looks_while_written_to(fake, 300) is None
    assert looks(fake, 600) in range(120, 151)
    said()


def test_zero_ends_no_server_and_less_is_refused(fake, capsys, monkeypatch):
    fake._work, fake.stuck_s = lambda group: {group: 1.0}, 0
    said = waiting(fake, hang=True)
    assert looks(fake, 600) is None
    fake.stop()
    said()
    monkeypatch.setattr(mcp_http, "serve", lambda *a, **k: 0)
    assert mcp_share.main(["--stuck", "-1", "--", "true"]) == 2 and "--stuck -1" in capsys.readouterr().err
    assert mcp_share.main(["--stuck", "0", "--", "true"]) == 0


def test_work_that_cannot_be_read_is_not_taken_for_none(fake):
    fake._work = lambda group: None
    said = waiting(fake, hang=True)
    assert looks(fake, 3000) is None
    fake.stop()
    assert "the server ended" in said()[0]["error"]["message"]


def test_a_server_that_reads_and_does_nothing_is_asked_once(fake, monkeypatch):
    """Reading a question is work, so a question at each look would keep a stuck server for ever."""
    asked = []
    monkeypatch.setattr(fake, "_ping", lambda proc: asked.append(proc) or True)
    fake._work = lambda group: {group: len(asked)}
    said = waiting(fake, hang=True)
    assert looks(fake, 600) is not None and len(asked) == 1
    said()


def test_a_server_whose_input_is_full_does_not_hold_up_the_look(fake):
    fake._work = lambda group: {group: 1.0}
    first = waiting(fake, hang=True)
    full = threading.Thread(target=call, args=(fake,), kwargs={"say": "x" * 2_000_000})     # blocks while it is written
    full.start()
    room = select.poll()
    room.register(fake._proc.stdin, select.POLLOUT)
    until(lambda: len(fake._waiting) == 2 and not room.poll(0))
    ended = []
    look = threading.Thread(target=lambda: ended.append(looks(fake, 600)), daemon=True)
    look.start()
    look.join(20)
    if look.is_alive():
        os.killpg(fake.pid, signal.SIGKILL)              # so that a failure lets everybody go
    assert ended and ended[0] is not None
    assert "no sign of life" in first()[0]["error"]["message"]
    full.join(20)
    assert not full.is_alive()


def behind_a_wrapper(code):
    """A program of Python started by a shell that waits for it."""
    return subprocess.Popen(["/bin/sh", "-c", '"$0" -c "$1"; true', sys.executable, code], start_new_session=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="the work of a process is read on macOS")
def test_the_work_of_a_server_is_that_of_all_its_processes():
    """A wrapper around the server does none itself."""
    proc = behind_a_wrapper("import time\nend = time.monotonic() + 60\nwhile time.monotonic() < end: pass")
    try:
        until(lambda: len(mcp_share.work_done(proc.pid) or ()) == 2)
        before = mcp_share.work_done(proc.pid)
        until(lambda: mcp_share.work_done(proc.pid) != before)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


@pytest.mark.skipif(sys.platform != "darwin", reason="the work of a process is read on macOS")
def test_a_server_that_only_sleeps_does_no_work():
    proc = behind_a_wrapper("import time; time.sleep(60)")

    def still():
        before = mcp_share.work_done(proc.pid)
        time.sleep(0.5)
        return before and len(before) == 2 and before == mcp_share.work_done(proc.pid)
    try:
        until(still)                                     # starting is work too
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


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


def test_an_end_between_the_look_and_the_start_is_seen(fake):
    """The end saw no server to end, so the start ends its own, and does not wait for a first answer."""
    def command():
        threading.Thread(target=fake.close).start()
        until(lambda: fake._closed)
        return [sys.executable, "-c", "import time; time.sleep(60)"]
    fake.command = command
    assert "being stopped" in fake.warm()
    assert fake.pid is None


def test_a_start_that_came_first_is_ended_by_the_end(fake, monkeypatch):
    """The start passed the look at the end just before it: what it started is ended, whoever does it."""
    began, go, real, made = threading.Event(), threading.Event(), subprocess.Popen, []

    def held(*a, **k):
        began.set()
        go.wait(20)
        made.append(real(*a, **k))
        return made[-1]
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
    assert not start.is_alive() and not end.is_alive()
    assert [p.returncode is not None for p in made] == [True] and fake.pid is None


def test_an_address_in_use_starts_no_server(tmp_path, capfd, monkeypatch):
    began = []
    monkeypatch.setattr(mcp_share.Shared, "warm", lambda self: began.append(1))
    with socket.create_server(("127.0.0.1", 0)) as taken:
        at = f"127.0.0.1:{taken.getsockname()[1]}"
        assert mcp_share.main(["--listen", at, "--warm", "--", "true"]) == 1
    assert not began and "cannot be used" in capfd.readouterr().err


@pytest.mark.skipif(sys.platform != "darwin", reason="the work of a process is read on macOS")
@pytest.mark.parametrize("program", [["--stuck", "2"]], indirect=True)
def test_the_program_looks_by_itself(program):
    hang = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t", "arguments": {"hang": True}}}
    assert "no sign of life" in post(program.url, hang, **ME)[1]["error"]["message"]
    assert "ended the server" in program.stderr.readline()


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
        assert "docs@market is not installed" in call(shared)["error"]["message"]
    finally:
        shared.stop()


def test_where_to_listen():
    assert mcp_http.listen_at("127.0.0.1:8770") == ("127.0.0.1", 8770)
    assert mcp_http.listen_at("8770") == mcp_http.listen_at(":8770") == ("127.0.0.1", 8770)


# -- several servers behind one address ---------------------------------------------------------------

def parked(home, **servers):
    f = home / ".claude" / "mcp-parked.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps(servers))
    return f


def stdio(tmp_path, name, **env):
    """A definition of the fake server, with a log of its own."""
    (tmp_path / "server.py").write_text(SERVER)
    (tmp_path / name).write_text("")
    return {"command": sys.executable, "args": [str(tmp_path / "server.py")], "env": {"FAKE_LOG": str(tmp_path / name), **env}}


def starts(tmp_path, name):
    return [int(line.split()[1]) for line in (tmp_path / name).read_text().splitlines() if line.startswith("start ")]


@pytest.fixture
def several(tmp_path):
    """The program with a file of three: one parked, one written out, and one nobody can run."""
    own = tmp_path / "mail-token"
    for f, word in ((tmp_path / "token", "a-made-up-word"), (own, "another-made-up-word")):
        f.write_text(word)
        f.chmod(0o600)
    parked(tmp_path, **{"notes-stdio": stdio(tmp_path, "notes")})
    (tmp_path / "shared.json").write_text(json.dumps({"listen": "127.0.0.1:0", "token_file": str(tmp_path / "token"), "servers": {
        "notes": {"definition": "notes-stdio"}, "mail": {**stdio(tmp_path, "mail"), "token_file": str(own)}, "gone": {}}}))
    p = subprocess.Popen([sys.executable, "-m", "claude_ops.mcp_share", "--config", str(tmp_path / "shared.json")],
                         stderr=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": SRC, "HOME": str(tmp_path)})
    p.wrong = p.stderr.readline()
    p.url = {}
    for _ in range(3):
        url = p.stderr.readline().split()[2]
        p.url[url.split("/")[3]] = url
    yield p
    p.terminate()
    try:
        p.wait(20)
    finally:
        p.kill()
        p.wait()
    for name in ("notes", "mail"):
        for pid in starts(tmp_path, name):
            with pytest.raises(ProcessLookupError):      # each was ended with the program
                os.kill(pid, 0)


OTHER = {"Authorization": "Bearer another-made-up-word"}


def said(answer):
    return text(answer[1])


def please(**args):
    return {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "t", "arguments": args}}


def test_each_server_of_the_file_has_its_own_path_and_token(several, tmp_path):
    assert said(post(several.url["notes"], please(say="n"), **ME)) == "n"
    assert said(post(several.url["mail"], please(say="m"), **OTHER)) == "m"
    assert post(several.url["mail"], please(say="m"), **ME)[0] == 401
    assert post(several.url["notes"], please(say="n"), **OTHER)[0] == 401
    assert post(several.url["notes"].replace("/notes/", "/nobody/"), HELLO, **ME)[0] == 404
    assert len(starts(tmp_path, "notes")) == len(starts(tmp_path, "mail")) == 1


def test_a_fault_in_one_server_leaves_the_others_alone(several, tmp_path):
    assert said(post(several.url["mail"], please(say="m"), **OTHER)) == "m"
    assert "ended" in post(several.url["notes"], please(die=True), **ME)[1]["error"]["message"]
    assert said(post(several.url["mail"], please(say="again"), **OTHER)) == "again"
    assert said(post(several.url["notes"], please(say="back"), **ME)) == "back"
    assert len(starts(tmp_path, "mail")) == 1 and len(starts(tmp_path, "notes")) == 2


def test_an_entry_that_is_wrong_says_so_to_whoever_asks(several):
    assert several.wrong.startswith("gone: not set up: gone has no command, and ")
    code, answer = post(several.url["gone"], HELLO, **ME)
    assert code == 200 and "holds no server called gone" in answer["error"]["message"]
    assert post(several.url["gone"], {"jsonrpc": "2.0", "method": "notifications/initialized"}, **ME) == (202, None)
    assert post(several.url["gone"], HELLO)[0] == 401


def test_a_changed_definition_is_used_at_the_next_start(tmp_path):
    f = parked(tmp_path, notes=stdio(tmp_path, "before"))
    shared = mcp_share.member("notes", {}, f)
    try:
        assert text(call(shared, say="one")) == "one"
        parked(tmp_path, notes=stdio(tmp_path, "after"))
        assert text(call(shared, say="two")) == "two" and starts(tmp_path, "after") == []
        shared.stop()
        assert text(call(shared, say="three")) == "three" and len(starts(tmp_path, "after")) == 1
        shared.stop()
        parked(tmp_path)                                 # and one that is gone then is said to whoever asks
        assert "holds no server called notes" in call(shared)["error"]["message"]
    finally:
        shared.stop()


def test_a_plugin_that_is_not_installed_is_named(tmp_path):
    plugins = tmp_path / "installed_plugins.json"        # a machine where nobody ever installed one has no such file
    for body in (None, "{}", '{"plugins": {}}', '{"plugins": {"docs@market": []}}'):
        if body:
            plugins.write_text(body)
        with pytest.raises(ValueError, match="the plugin docs@market is not installed"):
            mcp_share.in_plugin(["node"], "docs@market", plugins)


def test_a_definition_is_read_once_for_each_start(tmp_path, monkeypatch):
    """Read twice, a file written between the two gives the new command the old keys."""
    f = parked(tmp_path, notes=stdio(tmp_path, "notes"))
    shared = mcp_share.member("notes", {}, f)
    read, look = [], mcp_share.mcp_park.parked
    monkeypatch.setattr(mcp_share.mcp_park, "parked", lambda path: read.append(1) or look(path))
    try:
        assert text(call(shared, say="one")) == "one" and len(read) == 1
    finally:
        shared.stop()


def test_what_is_wrong_in_an_entry_is_named(tmp_path):
    f = parked(tmp_path, far={"type": "http", "url": "http://192.0.2.1/mcp"}, near={"command": "true"})
    for entry, why in (({"definition": "far"}, "reached at an address"), ({"definition": "nobody"}, "holds no server called nobody"),
                       ({"idel": 5}, "idel is not a setting"), ({"idle": "5"}, "idle has a value of the wrong kind"),
                       ({"idle": True}, "idle has a value of the wrong kind"), ({"warm": 1}, "warm has a value of the wrong kind"),
                       ({"stuck": -1}, "stuck is a number of seconds"), ({"path_in": {"path": "some/folder"}}, "the whole path of the folder"),
                       ({"plugin": "nobody@nowhere"}, "the plugin nobody@nowhere is not installed"), ("near", "write an object")):
        with pytest.raises((OSError, ValueError)) as e:
            mcp_share.member("near", {"definition": "near", **entry} if isinstance(entry, dict) else entry, f)
        assert why in str(e.value), entry
    kept = mcp_share.member("near", {"idle": 5, "call": 6, "stuck": 0, "path_in": {"path": "~/x"}}, f)
    assert (kept.idle_s, kept.call_s, kept.stuck_s) == (5, 6, 0) and kept.path_in["path"].endswith("/x")


def test_a_file_that_cannot_be_used_starts_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(mcp_http, "serve", lambda *a, **k: 0)    # so a missing refusal opens nothing
    f, near = tmp_path / "shared.json", {"near": {"command": "true"}}
    loose = tmp_path / "loose"
    loose.write_text("a-made-up-word")
    loose.chmod(0o644)
    for body, why in (("not json", "refused"), ("[]", 'write {"servers"'), ('{"servers": {}}', 'write {"servers"'),
                      ({"servers": near, "port": 5}, "port is not a setting"), ({"servers": {"a/b": {}}}, "part of an address"),
                      ({"servers": near, "listen": "0.0.0.0:0"}, "name a token_file"),
                      ({"servers": {"near": {"command": "true", "token_file": str(loose)}}}, "can be read by others")):
        f.write_text(body if isinstance(body, str) else json.dumps(body))
        assert mcp_share.main(["--config", str(f)]) == 2, body
        assert why in capsys.readouterr().err, body
    assert mcp_share.main(["--config", str(tmp_path / "none.json")]) == 2


def test_check_says_what_is_wrong_and_starts_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(mcp_http, "serve", lambda *a, **k: pytest.fail("it served"))
    f = tmp_path / "shared.json"
    f.write_text(json.dumps({"servers": {"near": {"command": "true"}}}))
    assert mcp_share.main(["--config", str(f), "--check"]) == 0 and capsys.readouterr().err == ""
    f.write_text(json.dumps({"servers": {"near": {"command": "true"}, "bad": {"idel": 5}}}))
    assert mcp_share.main(["--config", str(f), "--check"]) == 1
    assert "bad: not set up: idel is not a setting" in capsys.readouterr().err


def test_the_options_of_one_server_do_not_go_beside_a_file(tmp_path, capsys):
    f = str(tmp_path / "shared.json")
    for bad, why in ((["--config", f, "--idle", "5"], "write --idle in the --config file"), (["--config", f, "--warm"], "--warm"),
                     (["--config", f, "--", "true"], "write none after --"), (["--check"], "--check reads"), ([], "after --")):
        with pytest.raises(SystemExit):
            mcp_share.main(bad)
        assert why in capsys.readouterr().err, bad
