import json
import os
import subprocess
import sys
from datetime import datetime

import pytest

from claude_ops import proclist, sessions


def test_index_reads_identity_title_and_last_activity(chat_tree, tmp_path):
    idx = sessions.build_index(chat_tree, tmp_path / "cache.json")
    by = {e["id"]: e for e in idx}
    assert by["aaa"]["title"] == "alpha-login"
    assert by["aaa"]["cwd"] == "/work/alpha" and by["aaa"]["branch"] == "main"
    assert by["aaa"]["first"] == "fix the login page"
    # a first message that is a command wrapper is skipped
    assert by["bbb"]["first"] == "write the backup script"
    assert by["bbb"]["active_at"] == datetime.fromisoformat("2026-02-01T09:30:00+00:00").timestamp()
    # newest activity first
    assert [e["id"] for e in idx] == ["bbb", "aaa"]


def test_last_activity_ignores_a_fresh_file_time(chat_tree, tmp_path):
    p = chat_tree / "-work-alpha" / "aaa.jsonl"
    os.utime(p, (2_000_000_000, 2_000_000_000))  # a copy gave it a new time
    e = sessions.read_meta(p)
    assert e["active_at"] == datetime.fromisoformat("2026-01-01T10:05:00+00:00").timestamp()


def test_index_is_incremental(chat_tree, tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    sessions.build_index(chat_tree, cache)
    calls = []
    real = sessions.read_meta
    monkeypatch.setattr(sessions, "read_meta", lambda p, prev=None: calls.append(p) or real(p, prev))
    sessions.build_index(chat_tree, cache)
    assert calls == []
    with (chat_tree / "-work-beta" / "bbb.jsonl").open("a") as f:
        f.write('{"type":"user","message":{"content":"more"}}\n')
    sessions.build_index(chat_tree, cache)
    assert [p.stem for p in calls] == ["bbb"]


def _counting_records(monkeypatch):
    parsed = []
    real = sessions._record
    monkeypatch.setattr(sessions, "_record", lambda raw: parsed.append(raw) or real(raw))
    return parsed


def test_a_grown_transcript_is_read_from_where_the_last_read_stopped(chat_tree, tmp_path, monkeypatch):
    p = chat_tree / "-work-alpha" / "aaa.jsonl"
    with p.open("a") as f:  # past the first records, where only a rename is still looked for
        f.write("".join(json.dumps({"type": "assistant", "message": {"content": "x" * 50}}) + "\n" for _ in range(60)))
    cache = tmp_path / "cache.json"
    sessions.build_index(chat_tree, cache)
    parsed = _counting_records(monkeypatch)
    with p.open("a") as f:
        f.write(json.dumps({"customTitle": "alpha-renamed"}) + "\n")
    by = {e["id"]: e for e in sessions.build_index(chat_tree, cache)}
    assert by["aaa"]["title"] == "alpha-renamed"
    assert by["aaa"]["cwd"] == "/work/alpha" and by["aaa"]["first"] == "fix the login page"
    # only the new record was parsed, not the first rename again
    assert [json.loads(r) for r in parsed] == [{"customTitle": "alpha-renamed"}]
    assert by["aaa"]["read_to"] == p.stat().st_size


def test_a_line_still_being_written_is_read_again_once_whole(chat_tree):
    p = chat_tree / "-work-alpha" / "aaa.jsonl"
    with p.open("a") as f:
        f.write('{"customTitle": "half-wri')
    first = sessions.read_meta(p)
    assert first["title"] == "alpha-login" and first["read_to"] < p.stat().st_size
    with p.open("a") as f:
        f.write('tten"}\n')
    assert sessions.read_meta(p, first)["title"] == "half-written"


def test_a_replaced_transcript_is_read_from_the_start(chat_tree, tmp_path):
    p = chat_tree / "-work-alpha" / "aaa.jsonl"
    cache = tmp_path / "cache.json"
    sessions.build_index(chat_tree, cache)
    # another chat's transcript copied over it, longer than the first
    p.write_text("".join(json.dumps(r) + "\n" for r in [
        {"type": "user", "cwd": "/work/gamma", "message": {"content": "a different chat " + "y" * 400}},
        {"customTitle": "gamma"}]))
    by = {e["id"]: e for e in sessions.build_index(chat_tree, cache)}
    assert by["aaa"]["cwd"] == "/work/gamma" and by["aaa"]["title"] == "gamma"
    assert by["aaa"]["first"].startswith("a different chat")


def test_the_cache_is_written_only_when_something_changed(chat_tree, tmp_path):
    cache = tmp_path / "cache.json"
    sessions.build_index(chat_tree, cache)
    ino = cache.stat().st_ino
    sessions.build_index(chat_tree, cache)
    assert cache.stat().st_ino == ino  # each write replaces the file, so a new inode means a write
    (chat_tree / "-work-beta" / "bbb.jsonl").unlink()
    assert [e["id"] for e in sessions.build_index(chat_tree, cache)] == ["aaa"]
    assert cache.stat().st_ino != ino
    assert [e["id"] for e in json.loads(cache.read_text())] == ["aaa"]


def test_live_folders_asks_lsof_once_for_every_process(monkeypatch):
    calls = []

    def fake(cmd, **k):
        calls.append(cmd)
        out = "11\n12\n" if cmd[0] == "pgrep" else "p11\nfcwd\nn/work/alpha\np12\nfcwd\nn/work/beta\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake)
    assert sessions.live_folders() == {"/work/alpha", "/work/beta"}
    assert [c for c in calls if c[0] == "lsof"] == [["lsof", "-a", "-p", "11,12", "-d", "cwd", "-Fn"]]
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 1, "", ""))
    calls.clear()
    assert sessions.live_folders() == set() and [c[0] for c in calls] == ["pgrep"]


def test_a_program_that_the_session_left_running_is_named_and_what_its_claude_still_holds_is_not(monkeypatch):
    mine, other = "CLAUDE_CODE_SESSION_ID=abc", "CLAUDE_CODE_SESSION_ID=abcd"
    said = "\n".join((f"  10     1 claude --resume abc {mine}", f"  11    10 /bin/server --x {mine}", f"  12    11 deep {mine}",
                      f"  20     1 /opt/bin/python3 -m tests {mine} A=1", f"  21    20 bash run.sh {mine}",
                      f"  30     1 python3 {other}", "  31     1 sleep 5", "ps: a line of its own"))
    monkeypatch.setattr(proclist, "listing", lambda: None)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, said, ""))
    assert sessions.programs_left("abc", 10) == [(20, "python3"), (21, "bash")]
    assert sessions.programs_left("abcd", 99) == [(30, "python3")] and sessions.programs_left("x", 1) == []

    for code, words in ((1, said), (0, ""), (0, "\n")):
        monkeypatch.setattr(subprocess, "run", lambda cmd, c=code, w=words, **k: subprocess.CompletedProcess(cmd, c, w, "no"))
        with pytest.raises(OSError, match="no list"):
            sessions.programs_left("abc", 10)

    def stuck(cmd, **k):
        raise subprocess.TimeoutExpired(cmd, k["timeout"])
    monkeypatch.setattr(subprocess, "run", stuck)
    with pytest.raises(TimeoutError, match="ps"):
        sessions.programs_left("abc", 10)


@pytest.mark.skipif(proclist.listing() is None, reason="the kernel gives no list of processes here")
def test_a_program_left_running_is_found_by_the_kernel_with_its_own_session_only():
    here = {**os.environ, "CLAUDE_CODE_SESSION_ID": "0d0e0f10-left"}
    runs = subprocess.Popen([sys.executable, "-c", "print('up', flush=True); input()"], env=here, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert runs.stdout.readline() == b"up\n"
        assert "CLAUDE_CODE_SESSION_ID=0d0e0f10-left" in proclist.variables(runs.pid)
        assert proclist.arguments(runs.pid)[-1].startswith("print("), "the variables are no words of the program"
        assert [p for p, _ in sessions.programs_left("0d0e0f10-left", 2 ** 22 + 7)] == [runs.pid]
        assert sessions.programs_left("0d0e0f10-left", os.getpid()) == [], "it hangs under the process that is asked for"
        assert sessions.programs_left("0d0e0f10-lef", 2 ** 22 + 7) == [], "near miss, the beginning of a session id"
    finally:
        runs.kill()
        runs.communicate()


def _answers(stuck: str):
    """A stand-in for subprocess.run where `stuck` does not answer in time and the others answer at once."""
    def run(cmd, **k):
        if cmd[0] == stuck:
            raise subprocess.TimeoutExpired(cmd, k.get("timeout"))
        out = "11\n" if cmd[0] == "pgrep" else "p11\nfcwd\nn/work/alpha\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


def test_a_stuck_process_list_raises_as_an_lsof_that_cannot_run_does(monkeypatch):
    """A pgrep or lsof that does not answer is not a list with no claude in it: read as empty, every
    chat would show as not running. The timeout raises TimeoutError, an OSError, which is what a
    caller already gets when lsof cannot be run."""
    def no_lsof(cmd, **k):
        if cmd[0] == "lsof":
            raise FileNotFoundError("lsof")
        return subprocess.CompletedProcess(cmd, 0, "11\n", "")

    monkeypatch.setattr(subprocess, "run", no_lsof)
    with pytest.raises(OSError):
        sessions.live_folders()
    for stuck in ("pgrep", "lsof"):
        monkeypatch.setattr(subprocess, "run", _answers(stuck))
        with pytest.raises(OSError) as raised:
            sessions.live_folders()
        assert isinstance(raised.value, TimeoutError) and stuck in str(raised.value)


def test_a_quick_process_list_is_read_as_before_within_its_limits(monkeypatch):
    limits = {}

    def quick(cmd, **k):
        limits[cmd[0]] = k.get("timeout")
        return _answers("nothing")(cmd, **k)

    monkeypatch.setattr(subprocess, "run", quick)
    assert sessions.live_folders() == {"/work/alpha"}
    assert limits == {"pgrep": sessions.PGREP_S, "lsof": sessions.LSOF_S}


def test_a_stuck_process_list_is_not_remembered(monkeypatch):
    """An answer that was never read is not kept for max_age: the next call asks again."""
    monkeypatch.setattr(sessions, "_RECENT", {})  # this test's own, so nothing it keeps reaches another test
    monkeypatch.setattr(subprocess, "run", _answers("lsof"))
    with pytest.raises(TimeoutError):
        sessions.live_folders(max_age=30)
    monkeypatch.setattr(subprocess, "run", _answers("nothing"))
    assert sessions.live_folders(max_age=30) == {"/work/alpha"}


def test_a_process_list_that_never_comes_is_given_up_after_the_limit(monkeypatch, tmp_path):
    """The limits reach real processes: a pgrep, then an lsof, that never answers is ended and the
    list raises, while the same two answering at once are read as before."""
    quick = {"pgrep": "#!/bin/sh\necho 11\n", "lsof": "#!/bin/sh\necho n/work/alpha\n"}

    def path_with(stuck):
        folder = tmp_path / (stuck or "quick")
        folder.mkdir()
        for name, script in quick.items():
            # exec, so the process ended is the one holding the pipes
            (folder / name).write_text("#!/bin/sh\nexec /bin/sleep 30\n" if name == stuck else script)
            (folder / name).chmod(0o755)
        return {"PATH": str(folder)}

    assert sessions.live_folders(env=path_with(None)) == {"/work/alpha"}
    monkeypatch.setattr(sessions, "PGREP_S", 0.2)
    monkeypatch.setattr(sessions, "LSOF_S", 0.2)
    for stuck in ("pgrep", "lsof"):
        with pytest.raises(TimeoutError, match=stuck):
            sessions.live_folders(env=path_with(stuck))


def test_find_and_resume_command(chat_tree, tmp_path):
    idx = sessions.build_index(chat_tree, tmp_path / "c.json")
    assert [e["id"] for e in sessions.find(idx, "LOGIN")] == ["aaa"]
    assert [e["id"] for e in sessions.find(idx, "/work/beta")] == ["bbb"]
    assert sessions.resume_command({"id": "aaa", "cwd": "/work/alpha"}) == "cd /work/alpha && claude --resume aaa"


def test_maybe_live_needs_both_recent_activity_and_a_process(chat_tree, tmp_path):
    idx = sessions.build_index(chat_tree, tmp_path / "c.json")
    now = datetime.fromisoformat("2026-02-01T09:35:00+00:00").timestamp()
    out = {e["id"]: e["maybe_live"] for e in sessions.annotate(idx, live={"/work/beta", "/work/alpha"}, now=now)}
    assert out == {"bbb": True, "aaa": False}
    out = {e["id"]: e["maybe_live"] for e in sessions.annotate(idx, live=set(), now=now)}
    assert out == {"bbb": False, "aaa": False}


def test_deep_search_finds_text_anywhere(chat_tree):
    hits = sessions.deep_search("ZEBRA", chat_tree)
    assert set(hits) == {"bbb"}
    assert sessions.deep_search("not in any chat", chat_tree) == {}


def test_two_writers_at_once_both_finish(chat_tree, tmp_path):
    """Two processes building the index at the same moment each write through a temp file of their
    own: with one shared temp name, one renamed the other's file away and failed."""
    import threading
    cache = tmp_path / "cache" / "sessions.json"
    errors: list[BaseException] = []

    def run():
        try:
            for _ in range(20):
                sessions.build_index(chat_tree, cache, force=True)
        except BaseException as e:   # noqa: BLE001 - the test reports whatever a writer raised
            errors.append(e)
    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(json.loads(cache.read_text())) == 2
    assert not list(cache.parent.glob("*.tmp"))


def test_the_index_follows_a_conversation_that_moved(tmp_path):
    """Every record names the folder it ran in. A conversation moved to another folder (the person
    resumed it elsewhere) shows the newest folder, on a full read and on an incremental one."""
    from claude_ops import sessions
    root = tmp_path / "projects"
    d = root / "-tmp-first"
    d.mkdir(parents=True)
    path = d / "0d0e0f10-1111-4222-8333-444455556666.jsonl"
    recs = [{"type": "user", "cwd": "/tmp/first", "message": {"role": "user", "content": "hello"}, "sessionId": path.stem},
            {"type": "assistant", "cwd": "/tmp/first", "message": {"role": "assistant", "content": "hi"}}]
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    first = sessions.read_meta(path)
    assert first["cwd"] == "/tmp/first"
    with path.open("a") as f:
        f.write(json.dumps({"type": "user", "cwd": "/tmp/second", "message": {"role": "user", "content": "moved"}}) + "\n")
    again = sessions.read_meta(path, first)
    assert again["cwd"] == "/tmp/second", again
    fresh = sessions.read_meta(path)
    assert fresh["cwd"] == "/tmp/second"


def test_cache_follows_the_transcript_folder(tmp_path, monkeypatch):
    """A folder other than Claude Code's own gets an index file of its own, so reading it never replaces
    the index of the real folder."""
    monkeypatch.delenv("CLAUDE_OPS_CACHE", raising=False)
    fixtures = tmp_path / "projects"
    real = sessions.Path.home() / ".claude" / "projects"
    assert sessions.default_cache(real) == sessions.Path.home() / ".cache" / "claude-ops" / "sessions.json"
    assert sessions.default_cache(fixtures) == tmp_path / "claude-ops-sessions.json"
    monkeypatch.setenv("CLAUDE_OPS_CACHE", str(tmp_path / "named.json"))
    assert sessions.default_cache(fixtures) == tmp_path / "named.json"


def test_build_index_of_another_folder_leaves_the_default_cache_alone(chat_tree, tmp_path, monkeypatch):
    """Asking for the index of a folder without naming a cache file keeps it beside that folder."""
    monkeypatch.delenv("CLAUDE_OPS_CACHE", raising=False)
    sessions.build_index(chat_tree)
    assert sessions.default_cache(chat_tree).exists()
    assert sessions.default_cache(chat_tree) != sessions.CACHE


def test_index_max_age_reuses_a_recent_answer_and_default_does_not(chat_tree, tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    sessions._RECENT.clear()
    stats = []
    real = type(chat_tree).glob
    monkeypatch.setattr(type(chat_tree), "glob", lambda self, pat: stats.append(pat) or real(self, pat))
    first = sessions.build_index(chat_tree, cache, max_age=60)
    again = sessions.build_index(chat_tree, cache, max_age=60)
    assert [e["id"] for e in again] == [e["id"] for e in first]
    assert len(stats) == 1  # the second answer did not list the folder
    sessions.build_index(chat_tree, cache)
    sessions.build_index(chat_tree, cache, force=True, max_age=60)
    assert len(stats) == 3  # no max_age and force both ask again


def test_index_max_age_gives_each_caller_its_own_entries(chat_tree, tmp_path):
    cache = tmp_path / "cache.json"
    sessions._RECENT.clear()
    one = sessions.build_index(chat_tree, cache, max_age=60)
    one[0]["maybe_live"] = True
    two = sessions.build_index(chat_tree, cache, max_age=60)
    assert "maybe_live" not in two[0]


def test_index_max_age_runs_out(chat_tree, tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    sessions._RECENT.clear()
    clock = [1000.0]
    monkeypatch.setattr(sessions.time, "monotonic", lambda: clock[0])
    sessions.build_index(chat_tree, cache, max_age=5)
    with (chat_tree / "-work-beta" / "bbb.jsonl").open("a") as f:
        f.write('{"type":"user","message":{"content":"more"}}\n')
    assert sessions.build_index(chat_tree, cache, max_age=5)[0]["id"] == "bbb"
    clock[0] += 6
    calls = []
    real = sessions.read_meta
    monkeypatch.setattr(sessions, "read_meta", lambda p, prev=None: calls.append(p) or real(p, prev))
    sessions.build_index(chat_tree, cache, max_age=5)
    assert [p.stem for p in calls] == ["bbb"]  # after 5 seconds the folder is read again and the change is seen


def test_live_folders_max_age_runs_the_process_list_once(monkeypatch):
    sessions._RECENT.clear()
    runs = []

    def fake_run(cmd, **kw):
        runs.append(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, "123\n" if cmd[0] == "pgrep" else "p123\nn/work/alpha\n", "")

    monkeypatch.setattr(sessions.subprocess, "run", fake_run)
    assert sessions.live_folders(max_age=30) == {"/work/alpha"}
    assert sessions.live_folders(max_age=30) == {"/work/alpha"}
    assert runs == ["pgrep", "lsof"]
    sessions.live_folders()
    assert runs == ["pgrep", "lsof", "pgrep", "lsof"]


def _call(t, command, cwd="/work/a", tool="Bash"):
    return {"type": "assistant", "cwd": cwd, "timestamp": datetime.utcfromtimestamp(t).isoformat() + "Z",
            "message": {"content": [{"type": "tool_use", "name": tool, "input": {"command": command}}]}}


def _write(path, records, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + "not json\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_calls_near_finds_the_call_seconds_before_a_request(tmp_path):
    at = 1_800_000_000.0
    pad = [{"type": "user", "timestamp": datetime.utcfromtimestamp(at - 30).isoformat() + "Z",
            "message": {"content": "x" * 200}}] * 20
    _write(tmp_path / "-work-a" / "s1.jsonl",
           [_call(at - 60, "osascript -e 'tell application \"Finder\" to get bounds'"), *pad,
            _call(at - 2, "osascript -e 'tell application \"Finder\" to get bounds of window of desktop'"),
            _call(at - 1, "ls", tool="Read"), _call(at + 5, "osascript Finder late")], mtime=at + 5)
    _write(tmp_path / "-work-a" / "s1" / "subagents" / "agent-x.jsonl",
           [_call(at - 4, "OSASCRIPT finder from a helper", cwd="/work/a/helper")], mtime=at - 4)
    _write(tmp_path / "-work-a" / "s1" / "subagents" / "workflows" / "wf_1-ab" / "agent-y.jsonl",
           [_call(at - 5, "osascript finder from a workflow", cwd="/work/a/run")], mtime=at - 4)
    _write(tmp_path / "-work-b" / "s2.jsonl", [_call(at - 3, "osascript Finder")], mtime=at - 3600)
    got = sessions.calls_near(at, ["osascript", "Finder"], tmp_path, chunk=64)
    # newest first; the call a minute before, the one after the window and a call without the words are left out
    assert [(c["session"], c["time"], c["tool"], c["folder"]) for c in got] == [
        ("s1", at - 2, "Bash", "/work/a"), ("s1", at - 4, "Bash", "/work/a/helper"),
        ("s1", at - 5, "Bash", "/work/a/run")]
    assert "get bounds of window of desktop" in got[0]["input"]["command"]
    # a transcript not changed since the window began is never read
    assert all(c["session"] != "s2" for c in got)


def test_calls_near_reads_only_around_a_moment_long_past(tmp_path, monkeypatch):
    start = 1_800_000_000.0
    p = tmp_path / "-w" / "s.jsonl"
    # ten days of one call a minute, one of them the write asked about, and a line with no time after each hour
    calls = [_call(start + 60 * i, "cat > note.md" if i == 7200 else f"ls {i}") for i in range(14_400)]
    lines = [r for i, c in enumerate(calls) for r in ([c, {"type": "summary"}] if i % 60 == 0 else [c])]
    _write(p, lines, mtime=start + 60 * 14_400)
    seen = []
    real = sessions._record
    monkeypatch.setattr(sessions, "_record", lambda raw: seen.append(1) or real(raw))
    at = start + 60 * 7200 + 1
    got = sessions.calls_near(at, ["note.md"], tmp_path, chunk=4096)
    assert [(c["session"], c["time"]) for c in got] == [("s", at - 1)]
    assert len(seen) < 100, f"{len(seen)} of {len(lines)} lines were read for one moment"


def test_calls_near_keeps_a_call_written_out_of_order(tmp_path):
    at = 1_800_000_000.0
    _write(tmp_path / "-w" / "s.jsonl",
           [_call(at - 4000 + i, "ls") for i in range(3000)]
           + [_call(at + 200, "ls"), _call(at - 2, "cat > note.md"), _call(at + 201, "ls")], mtime=at + 201)
    assert [c["time"] for c in sessions.calls_near(at, ["note.md"], tmp_path, chunk=64)] == [at - 2]
    assert sessions.calls_near(at, ["x"], tmp_path / "missing") == []
