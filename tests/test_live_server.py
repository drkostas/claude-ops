"""live_server: a server becomes its new version between two calls, on one line to the session."""
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_ops import live_server as ls

SRC = str(Path(ls.__file__).resolve().parents[1])

#: a whole MCP server in a few lines. `word.py` beside it is a second module, loaded when a tool is called
SERVER = '''
import json, os, sys, time
from pathlib import Path
from claude_ops import live_server
import first
VERSION = {version!r}
TOOLS = {tools!r}
def start():
    for line in sys.stdin:
        m = json.loads(line)
        if "id" not in m:
            continue
        if m["method"] == "initialize":
            out = {{"protocolVersion": "x", "capabilities": {{"tools": {{"listChanged": False}}}}, "serverInfo": {{"name": "t"}}}}
        elif m["method"] == "tools/list":
            out = {{"tools": [{{"name": n}} for n in TOOLS]}}
        else:
            import word
            hold = m["params"].get("hold")
            Path(m["params"].get("began", os.devnull)).write_text("x")
            while hold and not Path(hold).exists():
                time.sleep(0.01)
            out = {{"said": [VERSION, first.VERSION, word.VERSION], "pid": os.getpid(), "big": len(m["params"].get("big", ""))}}
        print(json.dumps({{"jsonrpc": "2.0", "id": m["id"], "result": out}}), flush=True)
live_server.run(start, roots=[os.path.dirname(os.path.abspath(__file__))])
'''


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org", *args], check=True,
                   capture_output=True)


def publish(repo, version, tools=("a",), server=None):
    (repo / "server.py").write_text(server or SERVER.format(version=version, tools=list(tools)))
    for name in ("first", "word"):
        (repo / f"{name}.py").write_text(f"VERSION = {version!r}\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", version)


class Session:
    """The client's side of one server, as a session holds it."""

    def __init__(self, repo, tmp, *program):
        env = {**os.environ, "PYTHONPATH": SRC, "CLAUDE_OPS_LIVE_SERVER_STATE": str(tmp / "state"),
               "PYTHONDONTWRITEBYTECODE": "1"}
        self.err = open(tmp / "err", "ab")
        self.p = subprocess.Popen([sys.executable, *(program or [str(repo / "server.py")])], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=self.err, env=env, cwd=tmp)
        self.n, self.told = 0, []

    def send(self, method, **params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}).encode() + b"\n")
        self.p.stdin.flush()
        return self.n

    def answer(self, ref):
        while True:
            line = self.p.stdout.readline()
            assert line, "the line to the session was closed"
            got = json.loads(line)
            if got.get("id") == ref:
                return got["result"]
            self.told.append(got.get("method"))

    def ask(self, method="call", **params):
        return self.answer(self.send(method, **params))

    def hello(self):
        got = self.ask("initialize")
        self.p.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.ask("tools/list")
        return got

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=60)
        self.p.stdout.close()
        self.err.close()
        return self.p.returncode


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "code"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    publish(r, "one")
    old = time.time() - 3600                      # it did not move just before the server started
    os.utime(r / ".git" / "HEAD", (old, old))
    return r


@pytest.fixture
def session(repo, tmp_path):
    s = Session(repo, tmp_path)
    try:
        yield s
    finally:
        if s.p.poll() is None:
            s.p.kill()
            s.p.wait()


def words(tmp_path):
    return (tmp_path / "err").read_text()


def test_a_new_version_answers_the_next_call_in_the_same_process(repo, session, tmp_path):
    hello = session.hello()
    assert hello["capabilities"]["tools"]["listChanged"] is True      # or the session would not listen for a new list
    before = session.ask()
    assert before["said"] == ["one"] * 3
    publish(repo, "two")
    after = session.ask()
    assert after == {"said": ["two"] * 3, "pid": before["pid"], "big": 0}
    assert session.told == []                                         # the same tools, so nobody is told
    note, = ls.running(tmp_path / "state")
    assert (note["pid"], note["ppid"], note["changes"]) == (session.p.pid, os.getpid(), 1)
    assert note["version"] == ls.head(repo)
    assert session.close() == 0
    assert ls.running(tmp_path / "state") == []


def test_all_modules_are_new_or_none_is(repo, session):
    session.hello()                                                   # `word` is not loaded yet, and `first` is
    publish(repo, "two")
    assert session.ask()["said"] == ["two"] * 3


def test_the_session_is_told_when_the_list_of_tools_changed(repo, session):
    session.hello()
    publish(repo, "two", tools=("a", "b"))
    session.ask()
    assert session.told == ["notifications/tools/list_changed"]
    assert [t["name"] for t in session.ask("tools/list")["tools"]] == ["a", "b"]
    publish(repo, "three", tools=("a", "b"))
    session.ask()
    assert len(session.told) == 1


def test_an_open_call_ends_on_its_version_and_the_one_behind_it_does_not_change_it(repo, session, tmp_path):
    session.hello()
    first = session.send("call", hold=str(tmp_path / "go"), began=str(tmp_path / "began"))
    while not (tmp_path / "began").exists():
        time.sleep(0.01)
    publish(repo, "two")
    second = session.send("call")
    (tmp_path / "go").write_text("x")
    assert session.answer(first)["said"] == ["one"] * 3
    assert session.answer(second)["said"][0] == "one"                 # it was handed over while the first one ran
    assert session.ask()["said"] == ["two"] * 3


def test_nothing_the_session_sent_is_lost_or_answered_twice(repo, session):
    session.hello()
    publish(repo, "two")
    big = "x" * 300_000                                               # far more than one read or one pipe holds
    refs = []
    sender = threading.Thread(target=lambda: refs.extend(session.send("call", big=big) for _ in range(5)))
    sender.start()
    got = [session.answer(n) for n in range(session.n and 3, 8)]
    sender.join()
    assert [g["big"] for g in got] == [300_000] * 5 and all(g["said"] == ["two"] * 3 for g in got)


def test_a_version_that_does_not_load_is_not_taken_and_says_why(repo, session, tmp_path):
    session.hello()
    publish(repo, "two", server="raise RuntimeError('half a change')\n")
    assert session.ask()["said"][:2] == ["one"] * 2
    bad, = ls.refused(tmp_path / "state")
    assert "half a change" in bad["why"] and bad["version"] == ls.head(repo)
    session.ask()
    assert words(tmp_path).count("was not taken") == 1                # one trial for a version, not one a call
    publish(repo, "three")
    assert session.ask()["said"] == ["three"] * 3
    assert ls.refused(tmp_path / "state") == []


def test_a_version_that_lists_no_tools_is_not_taken(repo, session, tmp_path):
    session.hello()
    publish(repo, "two", server="import sys\nfor line in sys.stdin: pass\n")
    ls_trial = ls.trial([str(repo / "server.py")], [], timeout=1.0)
    assert ls_trial == "it did not list its tools within 1 s"


def test_code_that_breaks_after_its_trial_is_loaded_until_it_works(repo, session, tmp_path):
    session.hello()
    # it proves itself, and then fails to load once, as when another change arrives in that second
    once = tmp_path / "once"
    publish(repo, "two", server=f"import os\nfrom pathlib import Path\n"
            f"if not os.environ.get('CLAUDE_OPS_LIVE_TRIAL') and not Path({str(once)!r}).exists():\n"
            f"    Path({str(once)!r}).write_text('x')\n    raise ImportError('mixed')\n" + SERVER.format(version="two", tools=["a"]))
    got = session.ask()
    assert once.exists() and got["said"] == ["two"] * 3 and got["pid"] == session.p.pid
    assert "loaded again" in words(tmp_path)


def test_while_git_writes_nothing_changes(repo, session):
    session.hello()
    publish(repo, "two")
    (repo / ".git" / "index.lock").write_text("")
    assert ls.head(repo) is None
    assert session.ask()["said"][0] == "one"
    (repo / ".git" / "index.lock").unlink()
    assert session.ask()["said"] == ["two"] * 3


def test_a_program_can_tell_that_it_took_over(repo, session, tmp_path):
    session.hello()
    asked = SERVER.format(version="two", tools=["a"]).replace("live_server.run(", "live_server.begun() and live_server.run(")
    publish(repo, "two", server=asked)
    # begun() is false at a first start, and true in the trial and in the change, so this program is taken
    assert session.ask()["said"] == ["two"] * 3 and ls.refused(tmp_path / "state") == []
    alone = subprocess.run([sys.executable, "-c", "from claude_ops import live_server as l; print(l.begun())"], capture_output=True,
                           text=True, env={**os.environ, "PYTHONPATH": SRC})
    assert alone.stdout.strip() == "False"


def test_a_version_that_does_not_hand_itself_over_is_not_taken(repo, session, tmp_path):
    """What a revert of the change that brought run() looks like. It answers its trial like any plain server."""
    session.hello()
    publish(repo, "two", server=SERVER.format(version="two", tools=["a"]).replace(
        "live_server.run(start, roots=", "(lambda s, roots: s())(start, roots="))
    assert session.ask()["said"][0] == "one" and session.ask()["said"][0] == "one"
    assert ls.refused(tmp_path / "state")[0]["why"] == "it does not call live_server.run() any more"


def test_a_process_that_cannot_be_replaced_goes_on_as_it_is(repo, tmp_path):
    """The interpreter's link is gone for a moment, as after an upgrade, when another server had tried the version already."""
    link = tmp_path / "python"
    link.symlink_to(sys.executable)
    named = f"import sys\nsys.executable = {str(link)!r}\nfrom claude_ops import live_server as l\nl.BLOCKED_S = 4.0\n"
    publish(repo, "one", server=named + SERVER.format(version="one", tools=["a"]))
    old = time.time() - 3600
    os.utime(repo / ".git" / "HEAD", (old, old))
    a, b = Session(repo, tmp_path), Session(repo, tmp_path)
    a.hello(), b.hello()
    publish(repo, "two", server=named + SERVER.format(version="two", tools=["a"]))
    assert a.ask()["said"] == ["two"] * 3
    link.unlink()
    assert b.ask()["said"][0] == "one" and "could not be replaced" in words(tmp_path)
    assert b.ask()["pid"] == b.p.pid
    assert words(tmp_path).count("could not be replaced") == 1        # not at every call, it waits a while
    link.symlink_to(sys.executable)
    time.sleep(4.1)
    assert b.ask()["said"] == ["two"] * 3
    assert a.close() == 0 and b.close() == 0


#: in front of a server: it answers its trial and then does not load until `mended` exists
BREAKS = """
import os
from pathlib import Path
from claude_ops import live_server as l
l.PATIENCE_S, l.RETRY_S = 1.0, (0.2, 0.4)
if not os.environ.get("CLAUDE_OPS_LIVE_TRIAL") and not Path({mended!r}).exists():
    raise RuntimeError("breaks after its trial")
"""


def test_a_version_that_breaks_after_its_trial_holds_back_nobody_else(repo, session, tmp_path):
    other = Session(repo, tmp_path)
    session.hello(), other.hello()
    mended = tmp_path / "mended"
    publish(repo, "two", server=BREAKS.format(mended=str(mended)) + SERVER.format(version="two", tools=["a"]))
    waits, ping = session.send("call"), session.send("ping")
    got = {m["id"]: m for m in (json.loads(session.p.stdout.readline()) for _ in range(2))}
    assert got[ping]["result"] == {}                                  # the session sees that somebody is there
    assert "does not load yet" in got[waits]["error"]["message"]
    bad, = ls.refused(tmp_path / "state")
    assert "breaks after its trial" in bad["why"]
    assert other.ask()["said"][0] == "one"                            # it does not follow into the same loop
    mended.write_text("x")
    while ls.refused(tmp_path / "state"):
        time.sleep(0.05)
    assert session.ask()["said"] == ["two"] * 3 and other.ask()["said"] == ["two"] * 3
    assert other.close() == 0


def test_one_server_with_a_fault_of_its_own_holds_the_others_only_for_a_while(repo, tmp_path, monkeypatch):
    early = "from claude_ops import live_server as l\nl.AGAIN_S = 2.0\n"
    publish(repo, "one", server=early + SERVER.format(version="one", tools=["a"]))
    old = time.time() - 3600
    os.utime(repo / ".git" / "HEAD", (old, old))
    monkeypatch.setenv("MENDED", "/nowhere")
    ill = Session(repo, tmp_path)
    monkeypatch.setenv("MENDED", str(repo))
    other = Session(repo, tmp_path)
    ill.hello(), other.hello()
    publish(repo, "two", server=early + BREAKS.replace("{mended!r}", "os.environ['MENDED']") + SERVER.format(version="two", tools=["a"]))
    ill.send("call")
    while not ls.refused(tmp_path / "state"):
        time.sleep(0.05)
    assert other.ask()["said"][0] == "one"
    time.sleep(2.1)                                                   # it goes on failing all this time
    assert other.ask()["said"] == ["two"] * 3
    tries = words(tmp_path).count("loaded again")
    while words(tmp_path).count("loaded again") < tries + 3:
        time.sleep(0.05)
    assert ls.refused(tmp_path / "state") == []                       # and it does not take the good word back
    assert ill.close() == 0 and other.close() == 0


def test_changes_can_be_switched_off_while_a_server_runs(repo, tmp_path):
    off = tmp_path / "off"
    allowed = lambda v: SERVER.format(version=v, tools=["a"]).replace(  # noqa: E731
        "live_server.run(start,", f"live_server.run(start, allow=lambda: not Path({str(off)!r}).exists(),")
    publish(repo, "one", server=allowed("one"))
    old = time.time() - 3600
    os.utime(repo / ".git" / "HEAD", (old, old))
    s = Session(repo, tmp_path)
    s.hello()
    off.write_text("")
    publish(repo, "two", server=allowed("two"))
    assert s.ask()["said"][0] == "one" and ls.refused(tmp_path / "state") == []
    off.unlink()
    assert s.ask()["said"] == ["two"] * 3
    assert s.close() == 0


def test_a_failure_while_it_decides_never_ends_the_server(repo, tmp_path):
    """`allow` reads a small file that people and programs write, so it can be half written or gone at that moment."""
    said = tmp_path / "allow.json"
    said.write_text("true")
    allowed = lambda v: SERVER.format(version=v, tools=["a"]).replace(  # noqa: E731
        "live_server.run(start,", f"live_server.run(start, allow=lambda: json.loads(Path({str(said)!r}).read_text()),")
    publish(repo, "one", server=allowed("one"))
    old = time.time() - 3600
    os.utime(repo / ".git" / "HEAD", (old, old))
    s = Session(repo, tmp_path)
    s.hello()
    said.write_text("{")
    publish(repo, "two", server=allowed("two"))
    assert s.ask()["said"][0] == "one" and s.ask()["said"][0] == "one"
    said.unlink()
    assert s.ask()["said"][0] == "one" and s.ask()["said"][0] == "one"
    assert words(tmp_path).count("could not decide") == 2             # each failure once, not once a call
    said.write_text("true")
    assert s.ask()["said"] == ["two"] * 3
    assert s.close() == 0


def test_it_says_since_when_new_versions_are_refused(tmp_path):
    path = ls._trials(tmp_path, ["x"])
    ls._said(path, ["x"], "v1", "")
    assert ls.refused(tmp_path) == []
    ls._said(path, ["x"], "v2", "broken")
    first, = ls.refused(tmp_path)
    ls._said(path, ["x"], "v3", "still broken")
    then, = ls.refused(tmp_path)
    assert (then["since"], then["version"], then["why"]) == (first["since"], "v3", "still broken") and then["at"] > first["at"]
    ls._said(path, ["x"], "v4", "")
    ls._said(path, ["x"], "v5", "broken again")
    assert ls.refused(tmp_path)[0]["since"] > first["since"]


def test_a_server_that_loads_again_ends_with_its_session(repo, tmp_path):
    s = Session(repo, tmp_path)
    s.hello()
    publish(repo, "two", server=BREAKS.format(mended="/nowhere").replace("(0.2, 0.4)", "(0.2, 60.0)")
            + SERVER.format(version="two", tools=["a"]))
    s.send("call")
    while "breaks after its trial" not in words(tmp_path):
        time.sleep(0.05)
    assert ls.running(tmp_path / "state") != []
    assert s.close() == 0
    assert ls.running(tmp_path / "state") == []


def test_one_server_tries_a_version_and_the_others_go_on_meanwhile(repo, session, tmp_path):
    session.hello()
    publish(repo, "two")
    place = ls._trials(tmp_path / "state", [str(repo / "server.py")]).with_suffix(".lock")
    place.parent.mkdir(parents=True)
    with open(place, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert session.ask()["said"][0] == "one"
        assert not place.with_suffix(".json").exists()                # it did not try beside the one that does
    assert session.ask()["said"] == ["two"] * 3


def test_many_changes_keep_one_process_and_its_open_files(repo, session):
    session.hello()
    pid = session.ask()["pid"]
    fds = lambda: len(os.listdir(f"/proc/{pid}/fd")) if Path("/proc").exists() else int(subprocess.run(  # noqa: E731
        ["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "0-999", "-Ff"], capture_output=True, text=True).stdout.count("\nf"))
    publish(repo, "v0")
    session.ask()
    before = fds()
    for i in range(1, 6):
        publish(repo, f"v{i}")
        assert session.ask() == {"said": [f"v{i}"] * 3, "pid": pid, "big": 0}
    assert before > 0 and fds() == before


def test_a_server_started_as_a_module_with_options(repo, tmp_path):
    (repo / "server.py").rename(repo / "served.py")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "as a module")
    s = Session(repo, tmp_path, "-X", "utf8", "-c", "raise SystemExit(0)")
    s.p.wait()
    s.p.stdin.close(); s.p.stdout.close(); s.err.close()              # noqa: E702
    argv = ["python", "-P", "-X", "utf8", "-m", "claude_ops.live_server", "-m", "pkg.served", "--flag"]
    assert ls._program(argv) == ["-m", "pkg.served", "--flag"] and ls._options(argv) == ["-P", "-X", "utf8"]
    plain = ["python", "-P", "-m", "pkg.served"]
    assert ls._program(plain) == ["-m", "pkg.served"] and ls._options(plain) == ["-P"]
    assert ls._program(["python", "x.py", "-m"]) == ["x.py", "-m"] and ls._options(["python", "x.py", "-m"]) == []


def test_the_command_line_is_found_without_orig_argv(repo, session, monkeypatch):
    monkeypatch.delattr(sys, "orig_argv", raising=False)
    monkeypatch.setattr(sys, "argv", ["/x/server.py", "--flag"])
    monkeypatch.setitem(sys.modules, "__main__", type(sys)("__main__"))
    assert ls._program(ls._started_as()) == ["/x/server.py", "--flag"]
    sys.modules["__main__"].__spec__ = type("Spec", (), {"name": "pkg.served"})
    assert ls._program(ls._started_as()) == ["-m", "pkg.served", "--flag"]


def test_the_version_of_a_branch_a_worktree_and_packed_refs(repo, tmp_path):
    want = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert ls.head(repo) == want
    git(repo, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "detached"))
    git(repo, "pack-refs", "--all")
    assert [ls.head(p) for p in (repo, tmp_path / "side", tmp_path / "detached")] == [want] * 3
    assert ls.head(tmp_path) is None and ls.version([repo, tmp_path]) is None and ls.version([]) is None
    assert ls.version([repo, tmp_path / "side"]) == f"{want} {want}"


def test_a_server_that_started_while_the_code_moved_takes_it_again(repo, tmp_path):
    os.utime(repo / ".git" / "HEAD")                                  # the checkout moved a moment ago
    s = Session(repo, tmp_path)
    s.hello()
    s.ask()
    assert ls.running(tmp_path / "state")[0]["changes"] == 1
    s.ask()
    assert ls.running(tmp_path / "state")[0]["changes"] == 1
    assert s.close() == 0


def test_a_note_of_a_process_that_is_gone_is_removed(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", ""])
    p.wait()
    ls._write(tmp_path / "servers" / f"{p.pid}.json", {"pid": p.pid})
    (tmp_path / "servers" / "bad.json").write_text("no")
    assert ls.running(tmp_path) == [] and list((tmp_path / "servers").iterdir()) == []


def test_the_answers_before_the_end_are_passed_on(repo, tmp_path):
    s = Session(repo, tmp_path)
    s.hello()
    ref = s.send("call", big="y" * 10)
    s.p.stdin.close()
    assert s.answer(ref)["big"] == 10
    assert s.p.wait(timeout=60) == 0
    s.p.stdout.close(); s.err.close()                                 # noqa: E702


def test_a_library_that_closes_its_output_ends_well(repo, tmp_path):
    publish(repo, "one", server=SERVER.format(version="one", tools=["a"]).replace(
        "live_server.run(start,", "live_server.run(lambda: (start(), sys.stdout.close()),"))
    s = Session(repo, tmp_path)
    s.hello()
    assert s.close() == 0


def declaring(version, schema=False, front=""):
    """A server that says in each answer what holds_schema() said when `start` began."""
    text = SERVER.format(version=version, tools=["a"]).replace("def start():\n", "def start():\n    held = live_server.holds_schema()\n")
    text = text.replace('"pid": os.getpid(), ', '"pid": os.getpid(), "held": held, ')
    if schema:
        text = text.replace('{"name": n}', '{"name": n, "outputSchema": {"type": "object"}}')
    return front + text


def declared_first(repo, tmp_path, **how):
    publish(repo, "one", server=declaring("one", **how))
    old = time.time() - 3600
    os.utime(repo / ".git" / "HEAD", (old, old))
    s = Session(repo, tmp_path)
    s.hello()
    return s


def test_a_new_version_knows_that_the_session_was_given_an_output_schema(repo, tmp_path):
    s = declared_first(repo, tmp_path, schema=True)
    assert s.ask()["held"] is False                                   # nothing was listed when it started
    once = tmp_path / "once"                                          # and "two" is loaded a second time
    publish(repo, "two", server=declaring("two", front=f"import os\nfrom pathlib import Path\n"
            f"if not os.environ.get('CLAUDE_OPS_LIVE_TRIAL') and not Path({str(once)!r}).exists():\n"
            f"    Path({str(once)!r}).write_text('x')\n    raise ImportError('mixed')\n"))
    got = s.ask()
    assert once.exists() and got["said"] == ["two"] * 3 and got["held"] is True
    s.ask("tools/list")                                               # a list without one takes nothing back
    early = tmp_path / "early"                                        # what it says while run() still reads the version
    publish(repo, "three", server=declaring("three", front=f"from claude_ops import live_server as l\nread = l.version\n"
            f"def version(roots):\n    with open({str(early)!r}, 'a') as f:\n        print(l.holds_schema(), file=f)\n"
            f"    return read(roots)\nl.version = version\n"))
    got = s.ask()
    assert got["said"][0] == "three" and got["held"] is True
    assert early.read_text().split()[0] == "True"
    assert s.close() == 0


def test_only_a_list_that_reached_the_session_counts(repo, tmp_path):
    s = declared_first(repo, tmp_path)
    publish(repo, "two", server=declaring("two"))
    got = s.ask()
    assert got["said"][0] == "two" and got["held"] is False
    publish(repo, "three", server=declaring("three", schema=True))    # listed by the change itself, unseen by the session
    assert s.ask()["said"][0] == "three"
    publish(repo, "four", server=declaring("four"))
    got = s.ask()
    assert got["said"][0] == "four" and got["held"] is False
    publish(repo, "five", server=declaring("five", schema=True))
    s.ask()
    s.ask("tools/list")                                               # now the session has it
    publish(repo, "six", server=declaring("six"))
    got = s.ask()
    assert got["said"][0] == "six" and got["held"] is True
    assert s.close() == 0


def test_a_handover_that_does_not_say_counts_as_a_held_schema(repo, tmp_path):
    older = ("from claude_ops import live_server as l\nagain = l._again\n"
             "l._again = lambda kept, *a: again({k: v for k, v in kept.items() if k != 'holds'}, *a)\n")
    s = declared_first(repo, tmp_path, front=older)
    assert s.ask()["held"] is False
    publish(repo, "two", server=declaring("two"))
    got = s.ask()
    assert got["said"][0] == "two" and got["held"] is True
    assert s.close() == 0


def test_without_run_no_schema_is_held():
    assert ls.holds_schema() is False


def test_the_module_says_how_it_is_started():
    got = subprocess.run([sys.executable, "-m", "claude_ops.live_server"], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": SRC})
    assert got.returncode == 1 and "usage" in got.stderr
