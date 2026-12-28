"""meter: the status line kept at most once a minute, a response counted once however many lines repeat
it, a transcript read from its position, telemetry through the collector, and the report. All data invented."""
import gzip
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from claude_ops import meter

NOW = 1_800_000_000.0
PAYLOAD = {"session_id": "s-1", "model": {"id": "claude-opus-9", "display_name": "Opus"},
           "workspace": {"current_dir": "/tmp/project"},
           "context_window": {"used_percentage": 12.5, "current_usage": {"input_tokens": 10, "output_tokens": 500,
                              "cache_read_input_tokens": 100000, "cache_creation_input_tokens": 2000}},
           "cost": {"total_cost_usd": 1.25},
           "rate_limits": {"five_hour": {"used_percentage": 4, "resets_at": NOW + 100},
                           "seven_day": {"used_percentage": 19.5, "resets_at": NOW + 1000}, "nothing": {"resets_at": 1}},
           "prompt_cache": {"hit_ratio": 0.97, "expected_rebuilds": 1, "last_miss_cause": {"causes": ["tools_changed"]}}}


def rows(db, q="SELECT * FROM statusline"):
    conn = meter.connect(db)
    try:
        return conn.execute(q).fetchall()
    finally:
        conn.close()


def test_no_test_opens_the_real_store():
    real = pathlib.Path.home() / ".local" / "state" / "claude-ops"
    named = os.environ.get("CLAUDE_OPS_METER_DB", "")
    assert named and str(meter.DB) == named and real not in pathlib.Path(named).parents
    meter.connect().close()
    assert pathlib.Path(named).exists()


def test_a_reading_keeps_the_figures_and_a_missing_one_stays_unknown():
    r = meter.reading(PAYLOAD, NOW)
    assert (r["session_id"], r["model"], r["cwd"], r["context_tokens"], r["context_pct"], r["cost_usd"]) == \
        ("s-1", "claude-opus-9", "/tmp/project", 102010, 12.5, 1.25)
    assert json.loads(r["limits"]) == {"five_hour": {"percent": 4.0, "resets_at": NOW + 100},
                                       "seven_day": {"percent": 19.5, "resets_at": NOW + 1000}}
    assert (r["hit_ratio"], r["expected_rebuilds"], json.loads(r["miss_causes"])) == (0.97, 1.0, ["tools_changed"])
    bare = meter.reading({"session_id": "s-2", "context_window": {"current_usage": None}}, NOW)
    assert all(bare[k] is None for k in ("model", "context_tokens", "context_pct", "cost_usd", "limits", "hit_ratio",
                                         "expected_rebuilds", "miss_causes")), "absent is unknown, never 0"


def test_the_status_line_is_written_at_most_once_a_minute_per_session(tmp_path):
    db = tmp_path / "m.sqlite3"
    assert meter.take(PAYLOAD, db=db, now=NOW) is True
    assert meter.take(PAYLOAD, db=db, now=NOW + 59) is False
    assert meter.take({**PAYLOAD, "session_id": "s-2"}, db=db, now=NOW + 59) is True
    assert meter.take(PAYLOAD, db=db, now=NOW + 60) is True
    assert meter.take({}, db=db, now=NOW) is False
    assert len(rows(db)) == 3


def test_the_status_line_command_prints_nothing_and_never_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(meter, "DB", tmp_path / "m.sqlite3")
    out = io.StringIO()
    assert meter.statusline_main(io.StringIO(json.dumps(PAYLOAD)), out) == 0
    assert out.getvalue() == "" and len(rows(tmp_path / "m.sqlite3")) == 1
    assert meter.statusline_main(io.StringIO("not json"), out) == 0 and out.getvalue() == ""
    monkeypatch.setenv("CLAUDE_OPS_METER_LINE", "1")
    assert meter.statusline_main(io.StringIO(json.dumps(PAYLOAD)), out) == 0 and "102k context" in out.getvalue()


def line(mid, output, *, sid="s-1", model="claude-opus-9", at="2027-01-15T08:00:00Z", read=1000, write=10, side=False,
         effort=None):
    return (json.dumps({"type": "assistant", "sessionId": sid, "timestamp": at, "cwd": "/tmp/project", "isSidechain": side,
                        **({"effort": effort} if effort else {}),
                        "message": {"id": mid, "model": model, "content": [{"type": "text", "text": "words"}],
                                    "usage": {"input_tokens": 2, "output_tokens": output, "cache_read_input_tokens": read,
                                              "cache_creation_input_tokens": write}}}) + "\n").encode()


def test_a_response_written_on_several_lines_counts_once():
    got = meter.responses_in([line("m1", 5), line("m1", 90), line("m1", 40), line("m2", 7),
                              b'{"type": "user", "message": {"content": "usage"}}\n', b"not json usage\n"])
    assert sorted(got) == ["m1", "m2"] and got["m1"]["output"] == 90 and got["m1"]["cache_read"] == 1000
    assert "words" not in json.dumps(got), "no message text is kept"


def test_a_transcript_is_read_from_its_position_and_again_when_replaced(tmp_path):
    conn = meter.connect(tmp_path / "m.sqlite3")
    f = tmp_path / "a.jsonl"
    f.write_bytes(line("m1", 5) + line("m1", 9))
    assert meter.read_file(conn, f) == 1
    assert meter.read_file(conn, f) == 0, "a file that did not change is not read"
    start = conn.execute("SELECT read_to FROM positions").fetchone()[0]
    with f.open("ab") as fh:
        fh.write(line("m2", 3) + line("m3", 3)[:40])
    assert meter.read_file(conn, f) == 1
    assert conn.execute("SELECT read_to FROM positions").fetchone()[0] == start + len(line("m2", 3)), \
        "a line still being written is read next time"
    with f.open("ab") as fh:
        fh.write(line("m3", 3)[40:])
    assert meter.read_file(conn, f) == 1
    assert conn.execute("SELECT count(*), sum(output) FROM responses").fetchone() == (3, 15)
    f.write_bytes(line("m9", 1) + b"x" * 5000 + b"\n")
    assert meter.read_file(conn, f) == 1, "a file replaced by another is read from its start"
    assert conn.execute("SELECT count(*) FROM responses").fetchone()[0] == 4
    conn.close()


def test_the_effort_level_of_a_response_is_kept_and_a_record_without_one_stays_unknown(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "p1").mkdir(parents=True)
    # m1 is written on two lines and only the first names the level, m2 names none, m3 names another level
    (root / "p1" / "s-1.jsonl").write_bytes(
        line("m1", 5, effort="high") + line("m1", 9) + line("m2", 3, at="2027-01-15T08:01:00Z")
        + line("m3", 4, at="2027-01-15T08:02:00Z", effort="low"))
    meter.read_all(root=root, db=db)
    assert rows(db, "SELECT message_id, output, effort FROM responses ORDER BY 1") == [
        ("m1", 9, "high"), ("m2", 3, None), ("m3", 4, "low")]
    # a second read from the start changes nothing, and a later line without a level never erases one
    conn = meter.connect(db)
    conn.execute("DELETE FROM positions")
    conn.commit()
    conn.close()
    meter.read_all(root=root, db=db)
    assert rows(db, "SELECT message_id, effort FROM responses ORDER BY 1") == [("m1", "high"), ("m2", None), ("m3", "low")]
    got = meter.assignments("s-1", since=0, until=4e9, db=db)
    assert [(r["message_id"], r["effort"]) for r in got] == [("m1", "high"), ("m2", None), ("m3", "low")]
    # a level that is not a word is not kept
    assert meter._effort({"effort": 3}) is None and meter._effort({"effort": ""}) is None


def call_line(mid, uses, *, sid="s-1", at="2027-01-15T08:00:00Z", side=False):
    """An assistant line that calls tools: `uses` is (call id, tool name, input)."""
    content = [{"type": "tool_use", "id": use, "name": name, "input": given} for use, name, given in uses]
    return (json.dumps({"type": "assistant", "sessionId": sid, "timestamp": at, "isSidechain": side,
                        "message": {"id": mid, "model": "claude-opus-9", "content": content,
                                    "usage": {"input_tokens": 2, "output_tokens": 5, "cache_read_input_tokens": 0,
                                              "cache_creation_input_tokens": 0}}}) + "\n").encode()


def test_the_tools_a_response_calls_are_kept_by_name_and_label_and_never_their_input(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "-p" / "s-1" / "subagents").mkdir(parents=True)
    hidden = "word-nobody-may-keep"
    marks = meter.Marks(labels={"Bash": {"command": {"commit": r"\bgit commit\b", "pull request": r"\bgh pr create\b"}}})
    (root / "-p" / "s-1.jsonl").write_bytes(
        call_line("m1", [("u1", "Edit", {"file_path": "/x", "new_string": hidden}),
                         ("u2", "Bash", {"command": f"TOKEN={hidden} git commit -m x && gh pr create"})])
        + call_line("m1", [("u3", "Bash", {"command": f"echo {hidden}"})])
        + call_line("m2", [("u4", "a name that is not a name, " + hidden, {}), ("", "Read", {}), ("u5", "Read", "not an object")]))
    (root / "-p" / "s-1" / "subagents" / "agent-a1.jsonl").write_bytes(call_line("m3", [("u6", "Grep", {"pattern": hidden})], side=True))
    meter.read_all(root=root, db=db, marks=marks)
    conn = meter.connect(db)
    kept = conn.execute("SELECT tool_use_id, message_id, session_id, name, label FROM tools ORDER BY tool_use_id").fetchall()
    assert kept == [("u1", "m1", "s-1", "Edit", ""), ("u2", "m1", "s-1", "Bash", "commit,pull request"),
                    ("u3", "m1", "s-1", "Bash", ""), ("u5", "m2", "s-1", "Read", ""), ("u6", "m3", "s-1", "Grep", "")], kept
    dump = "\n".join(conn.iterdump())
    assert hidden not in dump, "no input of a tool reaches the store, in any table"
    conn.execute("DELETE FROM positions")
    conn.commit()
    conn.close()
    meter.read_all(root=root, db=db, marks=marks)
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM tools").fetchone()[0] == 5, "a second read from the start counts each call once"
    conn.close()
    by = {r["message_id"]: r["tools"] for r in meter.assignments("s-1", since=0, until=4e9, db=db)}
    assert by["m1"] == [["Edit", ""], ["Bash", "commit,pull request"], ["Bash", ""]] and by["m3"] == [["Grep", ""]]
    other = meter.Marks(labels={"Bash": {"command": {"echo": r"\becho\b"}}})
    meter.read_all(root=root, db=db, marks=other)
    conn = meter.connect(db)
    assert dict(conn.execute("SELECT tool_use_id, label FROM tools WHERE name = 'Bash'")) == {"u2": "", "u3": "echo"}, \
        "changed labels are read again over the old ones"
    conn.close()


def test_labels_are_part_of_the_configuration_only_when_given():
    assert meter.Marks().fingerprint == meter.Marks(labels={}).fingerprint, "a configuration without labels reads as before"
    assert meter.Marks(labels={"Bash": {"command": {"a": "a"}}}).fingerprint != meter.Marks().fingerprint
    assert meter.Marks().label("Bash", {"command": "git commit"}) == ""
    with pytest.raises(ValueError):
        meter.Marks(labels={"Bash": {"command": "not a mapping"}})


def test_a_store_from_before_the_tools_gains_them_and_reads_each_transcript_again(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    conn.execute("DROP TABLE tools")
    conn.execute("INSERT INTO positions(path, read_to, seam, size) VALUES ('/x.jsonl', 5, 's', 5)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM tools").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM positions").fetchone()[0] == 0, "each transcript is read once more"
    conn.execute("INSERT INTO positions(path, read_to, seam, size) VALUES ('/x.jsonl', 5, 's', 5)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM positions").fetchone()[0] == 1, "and only once"
    conn.close()


def test_every_chat_and_its_subagents_are_read_and_a_moved_copy_counts_once(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "p1" / "s-1" / "subagents").mkdir(parents=True)
    (root / "p2").mkdir()
    (root / "p1" / "s-1.jsonl").write_bytes(line("m1", 5))
    (root / "p1" / "s-1" / "subagents" / "agent-a.jsonl").write_bytes(line("m2", 5, side=True))
    (root / "p2" / "s-1.jsonl").write_bytes(line("m1", 5))
    got = meter.read_all(root=root, db=db)
    assert got["files"] == 3
    assert rows(db, "SELECT message_id, subagent FROM responses ORDER BY 1") == [("m1", 0), ("m2", 1)]
    assert meter.read_all(root=root, db=db)["responses"] == 0
    run = root / "p1" / "s-1" / "subagents" / "workflows" / "wf_1-ab"
    run.mkdir(parents=True)
    (run / "agent-b.jsonl").write_bytes(line("m3", 5, side=True))
    (run / "journal.jsonl").write_bytes(line("m4", 5))
    assert meter.read_all(root=root, db=db)["responses"] == 1, "an agent of a workflow is read, and the run's journal is not"
    assert rows(db, "SELECT message_id, session_id, subagent, agent FROM responses ORDER BY 1") == [
        ("m1", "s-1", 0, None), ("m2", "s-1", 1, "a"), ("m3", "s-1", 1, "b")]
    (root / "p1" / "s-9.jsonl").write_bytes(line("m9", 1))
    assert meter.read_all(root=root, db=db, since=time.time() + 60)["files"] == 0, "an older file is passed over"


def test_the_weighting_is_the_clients():
    assert [meter.tier(m) for m in ("claude-fable-9", "claude-opus-9", "claude-sonnet-9", "claude-haiku-9", None)] == [10, 5, 3, 1, 3]
    assert meter.weighted("claude-opus-9", 1, 2, 3, 4) == (3 + 10 + 50 + 100) * 5


def attr(k, v):
    return {"key": k, "value": {"stringValue": v}}


def metrics(value, *, kind="cacheRead", temporality=1, tool=None, nanos=int(NOW * 1e9)):
    return {"resourceMetrics": [{"resource": {"attributes": [attr("user.email", "a@example.org"), attr("user.account_uuid", "acc-1")]},
            "scopeMetrics": [{"metrics": [{"name": "claude_code.token.usage", "sum": {"aggregationTemporality": temporality, "dataPoints": [
                {"asDouble": value, "timeUnixNano": str(nanos),
                 "attributes": [attr("session.id", "s-1"), attr("type", kind), attr("model", "claude-opus-9"), attr("query_source", "main")]
                 + ([attr("mcp_tool.name", tool)] if tool else [])}]}}]}]}]}


def test_telemetry_rows_keep_names_and_numbers_and_no_person():
    r = meter.metric_rows(metrics(50.0, tool="search"))
    assert len(r) == 1 and r[0]["value"] == 50.0 and r[0]["session_id"] == "s-1" and r[0]["account"] == "acc-1"
    assert (r[0]["kind"], r[0]["model"], r[0]["query_source"], r[0]["mcp_tool"]) == ("cacheRead", "claude-opus-9", "main", "search")
    assert "a@example.org" not in json.dumps(r), "an email address is not a column"
    seen = {}
    assert meter.metric_rows(metrics(50.0, temporality=2), seen)[0]["value"] == 50.0
    assert meter.metric_rows(metrics(80.0, temporality=2), seen)[0]["value"] == 30.0, "a cumulative series becomes its change"
    assert meter.metric_rows(metrics(80.0, temporality=2), seen) == [], "and no change is no row"


def test_the_account_a_session_ran_under_is_read_from_its_telemetry_and_a_silent_session_is_unknown(tmp_path):
    db = tmp_path / "m.sqlite3"

    def row(minute, session, account, kind="input"):
        return {**dict.fromkeys(meter.COLUMNS, ""), "minute": minute, "session_id": session, "account": account,
                "metric": "claude_code.token.usage", "kind": kind, "value": 1.0}

    conn = meter.connect(db)
    meter.save_metrics(conn, [
        row(100, "s-1", "acc-a"), row(101, "s-1", "acc-a", kind="output"),
        row(105, "s-1", "acc-b"), row(105, "s-1", "acc-a"),  # the minute of a change names both
        row(107, "s-1", "acc-b"), row(109, "s-1", "acc-a"), row(109, "s-1", "acc-b"),  # and so does the change back
        row(103, "s-2", "acc-b"),
        row(104, "", "acc-a"), row(104, "s-3", "")])  # no session, and no account: neither says anything
    conn.commit()
    conn.close()
    got = meter.accounts(since=100 * 60, until=110 * 60, db=db)
    assert got == {"s-1": [(6000.0, "acc-a"), (6300.0, "acc-b"), (6540.0, "acc-a")], "s-2": [(6180.0, "acc-b")]}, got
    one = got["s-1"]
    assert meter.account_at(one, 6299.9) == "acc-a" and meter.account_at(one, 6300.0) == "acc-b"
    assert meter.account_at(one, 6539.0) == "acc-b" and meter.account_at(one, 9999.0) == "acc-a"
    assert meter.account_at(one, 10.0) == "acc-a", "before its first report a session ran under the account it names first"
    assert meter.account_at(got.get("s-9"), 6100.0) is None, "a session that sent no telemetry is unknown"
    assert meter.account_at([], 6100.0) is None
    # only the window is read: the entry starts where the session's telemetry begins in it
    assert meter.accounts(since=106 * 60, until=108 * 60, db=db) == {"s-1": [(6420.0, "acc-b")]}
    assert meter.accounts(since=200 * 60, until=210 * 60, db=db) == {}


def test_the_collector_binds_this_machine_sums_by_the_minute_and_refuses_another_format(tmp_path):
    db = tmp_path / "m.sqlite3"
    made = {}

    from http.server import ThreadingHTTPServer

    def factory(addr, handler):
        made["server"] = ThreadingHTTPServer((addr[0], 0), handler)
        made["addr"] = addr
        return made["server"]

    t = threading.Thread(target=meter.serve, kwargs={"db": db, "server": factory}, daemon=True)
    t.start()
    while "server" not in made:
        time.sleep(0.01)
    assert made["addr"][0] == "127.0.0.1"
    url = f"http://127.0.0.1:{made['server'].server_address[1]}/v1/metrics"

    def post(body, headers):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    js = {"Content-Type": "application/json"}
    assert post(json.dumps(metrics(10.0)).encode(), js) == 200
    assert post(gzip.compress(json.dumps(metrics(5.0)).encode()), {**js, "Content-Encoding": "gzip"}) == 200
    assert post(b"\x00\x01", {"Content-Type": "application/x-protobuf"}) == 415
    assert post(b"not json", js) == 400
    made["server"].shutdown()
    assert rows(db, "SELECT session_id, account, kind, value FROM telemetry") == [("s-1", "acc-1", "cacheRead", 15.0)]


def test_the_collector_answers_503_while_another_writer_holds_the_store(tmp_path, monkeypatch):
    db = tmp_path / "m.sqlite3"
    meter.connect(db).close()
    monkeypatch.setattr(meter, "COLLECT_WAIT_S", 0.2)
    made = {}

    from http.server import ThreadingHTTPServer

    def factory(addr, handler):
        made["server"] = ThreadingHTTPServer((addr[0], 0), handler)
        return made["server"]

    threading.Thread(target=meter.serve, kwargs={"db": db, "server": factory}, daemon=True).start()
    while "server" not in made:
        time.sleep(0.01)
    url = f"http://127.0.0.1:{made['server'].server_address[1]}/v1/metrics"

    def post():
        req = urllib.request.Request(url, data=json.dumps(metrics(10.0)).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, None
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Retry-After")

    holder = sqlite3.connect(db)
    holder.execute("BEGIN IMMEDIATE")
    assert post() == (503, "0")
    holder.rollback()
    holder.close()
    assert post() == (200, None)
    made["server"].shutdown()
    assert rows(db, "SELECT kind, value FROM telemetry") == [("cacheRead", 10.0)]


def test_the_collector_gives_up_before_the_exporter_does():
    e = meter.env_block(4999)
    ms = e.get("OTEL_EXPORTER_OTLP_METRICS_TIMEOUT") or e.get("OTEL_EXPORTER_OTLP_TIMEOUT")
    exporter_s = int(ms) / 1000 if ms else meter.EXPORTER_TIMEOUT_S
    assert meter.COLLECT_WAIT_S < exporter_s, "a batch saved after the exporter gave up is sent again and counted twice"


def test_a_store_locked_at_start_is_set_up_once_it_is_free_and_then_saves(tmp_path, monkeypatch, capsys):
    db = tmp_path / "m.sqlite3"
    real, tries = meter.connect, []

    def locked_twice(*a, **kw):
        tries.append(1)
        if len(tries) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **kw)
    monkeypatch.setattr(meter, "connect", locked_twice)
    monkeypatch.setattr(meter, "_pause", lambda s: None)
    server = _collector(db)
    assert len(tries) == 3, "the schema is set up before the port opens, trying again while the store is locked"
    assert capsys.readouterr().err.count("the store is locked by another writer") == 1, "said once, not each try"
    assert _post(server, json.dumps(metrics(1.0)).encode()) == (200, None)
    assert len(tries) == 3, "a request does not set the store up again"
    server.shutdown()
    assert rows(db, "SELECT kind, value FROM telemetry") == [("cacheRead", 1.0)]


def test_the_503_comes_inside_the_deadline_even_when_every_pause_runs_long(tmp_path, monkeypatch):
    db = tmp_path / "m.sqlite3"
    meter.connect(db).close()
    monkeypatch.setattr(meter, "COLLECT_WAIT_S", 0.5)
    # a loaded machine: each pause takes three times what it asked for, as SQLite's own busy wait did
    monkeypatch.setattr(meter, "_pause", lambda s: time.sleep(3 * s))
    server = _collector(db)
    holder = sqlite3.connect(db)
    holder.execute("BEGIN IMMEDIATE")
    began = time.monotonic()
    got = _post(server, json.dumps(metrics(1.0)).encode())
    took = time.monotonic() - began
    holder.rollback()
    holder.close()
    assert got == (503, "0")
    assert took < 0.5 + 3 * meter.WRITE_RETRY_S + 0.5, f"answered after {took:.2f} s, past the 0.5 s deadline"
    assert _post(server, json.dumps(metrics(2.0)).encode()) == (200, None), "and saves once the store is free"
    server.shutdown()
    assert rows(db, "SELECT kind, value FROM telemetry") == [("cacheRead", 2.0)]


def test_open_writer_holds_the_lock_or_gives_up_at_its_deadline(tmp_path):
    db = tmp_path / "m.sqlite3"
    meter.connect(db).close()
    conn = meter.open_writer(db, deadline=time.monotonic() + 1)
    assert conn is not None and conn.in_transaction, "a free store gives a connection inside BEGIN IMMEDIATE"
    began = time.monotonic()
    assert meter.open_writer(db, deadline=time.monotonic() + 0.2) is None, "a second writer waits, then gives up"
    assert time.monotonic() - began < 0.2 + 0.5
    conn.execute("ROLLBACK")
    conn.close()
    late = meter.open_writer(db, deadline=time.monotonic() - 1)
    assert late is not None, "a free store is taken even with the deadline passed"
    late.execute("ROLLBACK")
    late.close()


def _collector(db):
    made = {}

    from http.server import ThreadingHTTPServer

    def factory(addr, handler):
        made["server"] = ThreadingHTTPServer((addr[0], 0), handler)
        return made["server"]

    threading.Thread(target=meter.serve, kwargs={"db": db, "server": factory}, daemon=True).start()
    while "server" not in made:
        time.sleep(0.01)
    return made["server"]


def _post(server, body, timeout=5):
    req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/v1/metrics", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, None
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Retry-After")


def _printed(capsys, words, within=5.0):
    """What the collector printed, once `words` is in it (its handler runs on another thread)."""
    out, end = "", time.monotonic() + within
    while time.monotonic() < end:
        out += capsys.readouterr().err
        if words in out:
            break
        time.sleep(0.02)
    return out


def test_a_caller_that_hangs_up_gets_one_line_and_its_batch_is_not_saved_twice(tmp_path, monkeypatch, capsys):
    import socket
    import struct

    db = tmp_path / "m.sqlite3"
    meter.connect(db).close()
    entered, go = threading.Event(), threading.Event()
    save = meter.save_metrics

    def slow(conn, rows):
        entered.set()
        assert go.wait(5)
        save(conn, rows)
    monkeypatch.setattr(meter, "save_metrics", slow)
    server = _collector(db)
    body = json.dumps(metrics(10.0)).encode()

    s = socket.create_connection(server.server_address)
    s.sendall(b"POST /v1/metrics HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
              + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
    assert entered.wait(5)
    assert _post(server, body) == (503, "1"), "a copy sent while the first is being saved is asked for again"
    # the exporter gives up as it does at its timeout: the connection ends with a reset
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    s.close()
    go.set()
    err = _printed(capsys, "hung up")
    assert "Traceback" not in err and "BrokenPipe" not in err and "ConnectionReset" not in err, err
    assert "the caller hung up before the answer to POST /v1/metrics (200 after" in err, err
    assert "its batch saved), 1 since the collector started" in err, err

    monkeypatch.setattr(meter, "save_metrics", save)
    assert _post(server, body) == (200, None), "the exporter sends the batch again after its timeout"
    assert "came again and was not saved twice, 1 since the collector started" in _printed(capsys, "came again")
    assert _post(server, json.dumps(metrics(5.0)).encode()) == (200, None), "a new batch is saved"
    server.shutdown()
    assert rows(db, "SELECT kind, value FROM telemetry") == [("cacheRead", 15.0)]


def test_a_cumulative_batch_answered_503_keeps_its_change_when_sent_again(tmp_path, monkeypatch):
    db = tmp_path / "m.sqlite3"
    meter.connect(db).close()
    monkeypatch.setattr(meter, "COLLECT_WAIT_S", 0.2)
    server = _collector(db)
    body = json.dumps(metrics(50.0, temporality=2)).encode()
    holder = sqlite3.connect(db)
    holder.execute("BEGIN IMMEDIATE")
    assert _post(server, body) == (503, "0")
    holder.rollback()
    holder.close()
    assert _post(server, body) == (200, None)
    assert _post(server, json.dumps(metrics(80.0, temporality=2, nanos=int(NOW * 1e9) + 1)).encode()) == (200, None)
    server.shutdown()
    assert rows(db, "SELECT sum(value) FROM telemetry") == [(80.0,)], "50, then the change of 30, and nothing lost"


def test_the_environment_turns_telemetry_on_toward_this_machine():
    e = meter.env_block(4999)
    assert e["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1" and e["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4999"
    assert e["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/json" and e["OTEL_LOGS_EXPORTER"] == "none"


def _as_root(calls):
    """What sudo would do, on a test's own file."""
    def run(argv, **kw):
        calls.append(argv)
        assert argv[:2] == ["sudo", "-n"], "never a password prompt"
        if argv[2].endswith("tee"):
            pathlib.Path(argv[3]).write_text(kw["input"])
    return run


def test_turning_on_keeps_the_rest_of_the_file_and_writes_only_once(tmp_path):
    f = tmp_path / "managed-settings.json"
    f.write_text(json.dumps({"keep": 1, "env": {"OTHER": "x", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://old"}}))
    calls = []
    assert meter.turn_on(path=f, port=4999, run=_as_root(calls)) is True
    got = json.loads(f.read_text())
    assert got["keep"] == 1 and got["env"]["OTHER"] == "x"
    assert got["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4999" and got["env"]["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
    calls.clear()
    assert meter.turn_on(path=f, port=4999, run=_as_root(calls)) is False and calls == [], "already on writes nothing"


def test_turning_on_makes_a_missing_file_and_refuses_one_it_cannot_read(tmp_path):
    f = tmp_path / "folder" / "managed-settings.json"
    calls = []
    f.parent.mkdir()
    assert meter.turn_on(path=f, run=_as_root(calls)) is True and calls[0][2].endswith("mkdir")
    assert json.loads(f.read_text())["env"]["OTEL_METRICS_EXPORTER"] == "otlp"
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    calls.clear()
    try:
        meter.turn_on(path=bad, run=_as_root(calls))
    except ValueError:
        pass
    else:
        raise AssertionError("a file it cannot read must not be replaced")
    assert calls == [] and bad.read_text() == "not json"


def test_the_report_labels_its_figures_and_counts_the_chats_it_can_see(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    conn.executemany(meter._SAVE, [
        {"message_id": "m1", "session_id": "s-1", "at": NOW - 10, "model": "claude-opus-9", "input": 0, "output": 0, "cache_read": 1000, "cache_write": 0, "subagent": 0, "cwd": "/x"},
        {"message_id": "m2", "session_id": "s-1", "at": NOW - 10, "model": "claude-opus-9", "input": 0, "output": 0, "cache_read": 1000, "cache_write": 0, "subagent": 1, "cwd": "/x"},
        {"message_id": "m3", "session_id": "s-2", "at": NOW - 10, "model": "claude-haiku-9", "input": 0, "output": 0, "cache_read": 10000, "cache_write": 0, "subagent": 0, "cwd": "/y"},
        {"message_id": "m4", "session_id": "s-3", "at": NOW - 90000, "model": "claude-opus-9", "input": 0, "output": 0, "cache_read": 9, "cache_write": 0, "subagent": 0, "cwd": "/z"}])
    conn.commit()
    conn.close()
    meter.take(PAYLOAD, db=db, now=NOW - 30)
    meter.take({"session_id": "s-old"}, db=db, now=NOW - 5000)
    r = meter.report(db=db, now=NOW)
    by = {c["session_id"]: c for c in r["chats"]}
    assert r["weighted_total"] == 20000.0 and set(by) == {"s-1", "s-2", "s-old"}
    assert by["s-1"]["responses"] == 2 and by["s-1"]["subagent_responses"] == 1 and by["s-1"]["share"] == 0.5
    assert by["s-1"]["context_tokens"] == 102010 and by["s-1"]["hit_ratio"] == 0.97 and by["s-1"]["miss_causes"] == ["tools_changed"]
    assert by["s-2"].get("context_tokens") is None, "no status line is unknown, not 0"
    assert (r["fresh_chats"], r["known_chats"]) == (1, 2)
    assert r["official_limits"]["seven_day"]["percent"] == 19.5 and r["labels"]["weighted"] == "estimated"


def test_the_report_gives_each_chats_name_cache_counters_and_prefix(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    conn.executemany(meter._SAVE, [
        {"message_id": "a", "session_id": "s-1", "at": NOW - 3000, "model": "claude-opus-9", "input": 5, "output": 1, "cache_read": 100, "cache_write": 900, "subagent": 0, "cwd": "/x"},
        {"message_id": "b", "session_id": "s-1", "at": NOW - 10, "model": "claude-opus-9", "input": 1, "output": 1, "cache_read": 5000, "cache_write": 0, "subagent": 0, "cwd": "/x"},
        {"message_id": "c", "session_id": "s-1", "at": NOW - 4000, "model": "claude-haiku-9", "input": 1, "output": 1, "cache_read": 7, "cache_write": 0, "subagent": 1, "cwd": "/x"}])
    conn.commit()
    conn.close()
    meter.take({**PAYLOAD, "session_name": "north", "prompt_cache": {"ttl": "1h", "requests": 9, "misses": 2, "hit_ratio": 0.9,
                "miss_causes": {"tools_changed": 2}, "miss_recache_tokens": 800, "recache_tokens_if_cold": 5000}}, db=db, now=NOW - 5)
    c = meter.report(db=db, now=NOW)["chats"][0]
    assert (c["session_name"], c["cache_ttl"], c["cache_requests"], c["cache_misses"]) == ("north", "1h", 9, 2)
    assert c["misses_by_cause"] == {"tools_changed": 2} and (c["miss_recache_tokens"], c["recache_tokens_if_cold"]) == (800, 5000)
    assert c["prefix_tokens"] == 1005, "the first response of the chat itself, a subagent's left out"
    assert c["growth"]["floor"] == 1005 and c["growth"]["prompt"] == 5001, "the chat's own calls, in the report"
    meter.take({"session_id": "s-3", "prompt_cache": {}}, db=db, now=NOW - 4)
    bare = {x["session_id"]: x for x in meter.report(db=db, now=NOW)["chats"]}["s-3"]
    assert bare["session_name"] is None and bare["cache_requests"] is None and bare.get("prefix_tokens") is None


def _said(mid, at, input_, read, write, output, *blocks, session="s-1"):
    return json.dumps({"type": "assistant", "sessionId": session, "timestamp": at, "message": {
        "id": mid, "model": "claude-opus-9", "content": list(blocks),
        "usage": {"input_tokens": input_, "output_tokens": output, "cache_read_input_tokens": read,
                  "cache_creation_input_tokens": write}}}).encode() + b"\n"


def _handed_files(at, chars=3000, session="s-1"):
    return json.dumps({"type": "attachment", "sessionId": session, "timestamp": at,
                       "attachment": {"type": "instructions", "content": "x" * chars}}).encode() + b"\n"


def test_growth_splits_a_prompt_since_its_compaction_and_adds_up(tmp_path):
    f = tmp_path / "a.jsonl"
    think = {"type": "thinking", "thinking": "", "signature": "z" * 50}
    call = {"type": "tool_use", "name": "Bash", "input": {"command": "y" * 280}}
    f.write_bytes(b"".join([
        _said("old", "2027-01-15T08:00:00Z", 1, 900000, 100, 500),
        _said("floor", "2027-01-15T09:00:00Z", 1, 30000, 120000, 1000, think, call),
        _said("two", "2027-01-15T09:01:00Z", 1, 150000, 1500, 400, think),
        _handed_files("2027-01-15T09:02:00Z"),
        _said("three", "2027-01-15T09:02:30Z", 1, 151900, 40000, 200),
        _said("four", "2027-01-15T09:03:00Z", 1, 191900, 3000, 100),
    ]))
    conn = meter.connect(tmp_path / "m.sqlite3")
    meter.read_file(conn, f)
    g = meter.growth(conn, "s-1")
    assert (g["floor"], g["prompt"], g["calls"], g["compactions"]) == (150001, 194901, 4, 1)
    assert g["output_kept"] == 1600, "the last response's output has reached no prompt yet"
    assert g["reloaded"] == 191901 - 151501 - 400, "what arrived with the files, its response's output apart"
    assert g["reloads"] == 1
    assert g["output_kept"] + g["arrived"] + g["reloaded"] == g["grown"], "the split adds up to the growth"
    assert 0 < g["thinking"] < g["output_kept"], "the output less what its visible blocks show"
    assert "x" * 50 not in json.dumps(g), "no text is kept"
    assert meter.growth(conn, "nobody") is None
    conn.close()


def test_files_handed_with_a_compaction_belong_to_the_floor(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_bytes(_said("old", "2027-01-15T08:00:00Z", 1, 900000, 100, 500)
                  + _handed_files("2027-01-15T08:59:00Z")
                  + _said("floor", "2027-01-15T09:00:00Z", 1, 30000, 120000, 10)
                  + _said("next", "2027-01-15T09:01:00Z", 1, 150000, 20, 10))
    conn = meter.connect(tmp_path / "m.sqlite3")
    meter.read_file(conn, f)
    g = meter.growth(conn, "s-1")
    assert (g["reloads"], g["reloaded"], g["floor"]) == (0, 0, 150001)
    conn.close()


def test_a_compaction_is_read_from_its_own_row_however_little_it_took(tmp_path):
    f = tmp_path / "a.jsonl"
    boundary = json.dumps({"type": "system", "subtype": "compact_boundary", "sessionId": "s-1",
                           "timestamp": "2027-01-15T08:59:00Z"}).encode() + b"\n"
    f.write_bytes(_said("old", "2027-01-15T08:00:00Z", 1, 211000, 100, 500)
                  + boundary + _handed_files("2027-01-15T08:59:30Z")
                  + _said("floor", "2027-01-15T09:00:00Z", 1, 30000, 120000, 10)
                  + _said("next", "2027-01-15T09:01:00Z", 1, 150000, 20, 10))
    conn = meter.connect(tmp_path / "m.sqlite3")
    meter.read_file(conn, f)
    g = meter.growth(conn, "s-1")
    assert (g["compactions"], g["floor"], g["reloaded"], g["reloads"]) == (1, 150001, 0, 0), \
        "211k to 150k is a compaction, though it kept over 70%, and no arrival is negative"
    assert g["arrived"] == 150021 - 150001 - 10
    conn.close()


def test_a_store_from_before_the_effort_level_gains_it_and_reads_each_transcript_again(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript("""CREATE TABLE responses(message_id TEXT PRIMARY KEY, session_id TEXT, at REAL, model TEXT, input INTEGER,
        output INTEGER, cache_read INTEGER, cache_write INTEGER, subagent INTEGER NOT NULL DEFAULT 0, cwd TEXT,
        shown INTEGER NOT NULL DEFAULT 0, agent TEXT);
        CREATE TABLE positions(path TEXT PRIMARY KEY, read_to INTEGER NOT NULL, seam TEXT, size INTEGER);
        CREATE TABLE compactions(session_id TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(session_id, at));
        CREATE TABLE prompts(session_id TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(session_id, at));""")
    conn.execute("INSERT INTO responses(message_id, session_id, at, input, output, cache_read, cache_write, shown) "
                 "VALUES ('a', 's', 1, 1, 2, 3, 4, 7)")
    conn.execute("INSERT INTO positions VALUES ('/x', 10, 'seam', 10)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT output, shown, effort FROM responses").fetchone() == (2, 7, None), "the counts stay"
    assert conn.execute("SELECT count(*) FROM positions").fetchone() == (0,), "each transcript is read once more"
    conn.execute("INSERT INTO positions VALUES ('/y', 1, 's', 1)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM positions").fetchone() == (1,), "and only once"
    conn.close()


def test_an_older_store_gains_the_columns_and_reads_each_transcript_again(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript("""CREATE TABLE responses(message_id TEXT PRIMARY KEY, session_id TEXT, at REAL, model TEXT, input INTEGER,
        output INTEGER, cache_read INTEGER, cache_write INTEGER, subagent INTEGER NOT NULL DEFAULT 0, cwd TEXT);
        CREATE TABLE positions(path TEXT PRIMARY KEY, read_to INTEGER NOT NULL, seam TEXT, size INTEGER);""")
    conn.execute("INSERT INTO responses(message_id, session_id, at, input, output, cache_read, cache_write) VALUES ('a', 's', 1, 1, 2, 3, 4)")
    conn.execute("INSERT INTO positions VALUES ('/x', 10, 'seam', 10)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT output, shown, effort FROM responses").fetchone() == (2, 0, None), "the counts stay"
    assert conn.execute("SELECT count(*) FROM positions").fetchone() == (0,)
    conn.close()
    conn = meter.connect(db)
    conn.execute("INSERT INTO positions VALUES ('/y', 1, 's', 1)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM positions").fetchone() == (1,), "only the first open reads again"
    conn.close()


def test_a_store_from_before_compactions_reads_each_transcript_again(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    conn.execute("DROP TABLE compactions")
    conn.execute("INSERT INTO positions VALUES ('/x', 10, 'seam', 10)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM positions").fetchone() == (0,)
    conn.close()


def test_prune_keeps_the_responses(tmp_path):
    db = tmp_path / "m.sqlite3"
    meter.take(PAYLOAD, db=db, now=NOW - 60 * 86400)
    meter.take(PAYLOAD, db=db, now=NOW)
    conn = meter.connect(db)
    conn.executemany(meter._SAVE, [{"message_id": "m1", "session_id": "s-1", "at": NOW - 60 * 86400, "model": "x", "input": 1, "output": 1, "cache_read": 1, "cache_write": 1, "subagent": 0, "cwd": None}])
    conn.commit()
    conn.close()
    assert meter.prune(db=db, now=NOW) == {"statusline": 1, "telemetry": 0, "standing": 0, "limits": 0}
    assert len(rows(db, "SELECT 1 FROM responses")) == 1


def test_per_call_around_compares_the_calls_on_each_side(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    def add(mid, at, read, sub=0, session="s-1"):
        conn.execute("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent) "
                     "VALUES (?, ?, ?, 'claude-opus-9', 0, 0, ?, 0, ?)", (mid, session, at, read, sub))
    for i in range(3):
        add(f"b{i}", NOW - 100 + i, 400000)
        add(f"a{i}", NOW + 100 + i, 100000)
    add("sub", NOW - 1, 9, sub=1)
    add("other", NOW + 1, 9, session="s-2")
    conn.commit()
    conn.close()
    got = meter.per_call_around("s-1", NOW, calls=3, db=db)
    assert (got["calls_before"], got["calls_after"]) == (3, 3)
    assert got["change"] == -0.75
    early = meter.per_call_around("s-1", NOW, calls=4, db=db)
    assert early["change"] is None and early["before"] == got["before"]
    assert meter.per_call_around("nobody", NOW, db=db) == {"before": None, "after": None, "calls_before": 0, "calls_after": 0, "change": None}


def test_per_call_around_says_nothing_across_a_model_change(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    for i, (mid, at, model) in enumerate([("b0", NOW - 2, "claude-opus-9"), ("b1", NOW - 1, "claude-opus-9"),
                                          ("a0", NOW + 1, "claude-haiku-9"), ("a1", NOW + 2, "claude-haiku-9")]):
        conn.execute("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent) "
                     "VALUES (?, 's-1', ?, ?, 0, 0, 1000, 0, 0)", (mid, at, model))
    conn.commit()
    conn.close()
    got = meter.per_call_around("s-1", NOW, calls=2, db=db)
    assert got["change"] is None and got["before"] > got["after"] and got["calls_after"] == 2


def test_a_chats_day_is_its_own_curve_and_each_side_of_its_spend(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_bytes(b"".join([
        _said("before", "2027-01-15T07:00:00Z", 1, 900000, 100, 500),
        _said("one", "2027-01-15T09:00:00Z", 1, 1000, 2000, 100),
        _said("two", "2027-01-15T09:01:00Z", 1, 3000, 500, 100),
    ]))
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    meter.read_file(conn, f)
    at = conn.execute("SELECT at FROM responses WHERE message_id = 'two'").fetchone()[0]
    conn.execute("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent) "
                 "VALUES ('helper', 's-1', ?, 'claude-opus-9', 1, 10, 500000, 0, 1)", (at + 1,))
    conn.execute("INSERT INTO compactions(session_id, at) VALUES ('s-1', ?)", (at + 2,))
    conn.execute("INSERT INTO compactions(session_id, at) VALUES ('s-1', ?)", (at - 86400,))
    conn.commit()
    conn.close()

    day = meter.chat_day("s-1", db=db, since=at - 3600, until=at + 3600)
    assert [p for _, p in day["curve"]] == [3001, 3501], "only the chat's own calls in the window, the subagent's left out"
    assert day["compactions"] == [at + 2], "a compaction outside the window is left out"
    assert (day["chat"]["responses"], day["subagents"]["responses"]) == (2, 1)
    assert day["subagents"]["weighted"] > 0 and day["chat"]["weighted"] > 0, "each side has its own spend"
    assert day["unknown_since"] == at + 2 and day["growth"] is None, "a compaction after the last response: nothing is known since"
    assert day["curve"][-1] == (at, 3501), "the curve keeps what was read, and unknown_since says it is from before"

    conn = meter.connect(db)
    conn.execute("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent) "
                 "VALUES ('helper-2', 's-1', ?, 'claude-opus-9', 1, 10, 500000, 0, 1)", (at + 3,))
    conn.commit()
    conn.close()
    day = meter.chat_day("s-1", db=db, since=at - 3600, until=at + 3600)
    assert day["unknown_since"] == at + 2, "a subagent's response says nothing of the chat's own prompt"

    conn = meter.connect(db)
    conn.execute("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent) "
                 "VALUES ('three', 's-1', ?, 'claude-opus-9', 1, 10, 900, 0, 0)", (at + 4,))
    conn.commit()
    conn.close()
    day = meter.chat_day("s-1", db=db, since=at - 3600, until=at + 3600)
    assert day["unknown_since"] is None and day["curve"][-1] == (at + 4, 901), "its next response is its size again"
    assert day["growth"]["floor"] == 901 and day["growth"]["prompt"] == 901, "the same reading as meter.growth, from the new start"

    empty = meter.chat_day("nobody", db=db, since=at - 3600, until=at + 3600)
    assert empty["curve"] == [] and empty["compactions"] == [] and empty["chat"]["responses"] == 0 and empty["growth"] is None
    assert empty["unknown_since"] is None, "no compaction, nothing to be unknown since"


def _spent(conn, rows):
    """(id, session, at, model, input, output, cache_read, cache_write, subagent)"""
    conn.executemany("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent) "
                     "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()


def test_a_windows_spend_splits_by_cause_and_adds_up(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    m = "claude-opus-9"
    _spent(conn, [
        ("old", "s-1", 50.0, m, 1, 10, 900000, 900000, 0),
        ("first", "s-1", 1000.0, m, 1, 10, 0, 100000, 0),
        ("warm", "s-1", 1010.0, m, 1, 20, 100000, 1000, 0),
        ("idle", "s-1", 9000.0, m, 1, 30, 0, 101000, 0),
        ("helper", "s-1", 9001.0, m, 1, 40, 0, 5000, 1),
        ("warm-2", "s-1", 9010.0, m, 1, 50, 101000, 2000, 0),
        ("small", "s-1", 9020.0, m, 1, 60, 1000, 40000, 0),
        ("warm-3", "s-1", 9030.0, m, 1, 70, 41000, 2000, 0),
        ("marked", "s-1", 9040.0, m, 1, 80, 1000, 42000, 0),
        ("other", "s-2", 1000.0, "claude-fable-9", 1, 1, 0, 10, 0),
    ])
    conn.execute("INSERT INTO compactions(session_id, at) VALUES ('s-1', 9035.0)")
    conn.commit()
    conn.close()

    got = meter.by_cause(db=db, since=500.0, until=9500.0)
    one = next(c for c in got["chats"] if c["session_id"] == "s-1")
    written = lambda *tokens: sum(meter.weighted(m, 0, 0, 0, t) for t in tokens)  # noqa: E731
    assert one["causes"]["fresh"] == written(100000, 5000, 40000, 42000), "a first response, a subagent's, a fall in the prompt and a compaction's own row"
    assert one["causes"]["expired"] == written(101000), "the same size written again, with nothing read: the prefix ran out"
    assert one["causes"]["written"] == written(1000, 2000, 2000), "what each ordinary call added"
    assert one["causes"]["output"] == meter.weighted(m, 0, 10 + 20 + 30 + 40 + 50 + 60 + 70 + 80, 0, 0)
    assert one["causes"]["reread"] == sum(meter.weighted(m, 1, 0, r, 0) for r in (0, 100000, 0, 0, 101000, 1000, 41000, 1000))
    assert one["responses"] == 8, "the response before the window is left out"
    assert sum(one["causes"].values()) == one["weighted"]
    assert got["weighted"] == sum(c["weighted"] for c in got["chats"]) == sum(got["causes"].values()), "it all adds up"
    assert got["responses"] == 9 and got["chats"][0]["session_id"] == "s-1", "the dearest chat first"


def test_an_empty_window_splits_into_nothing(tmp_path):
    got = meter.by_cause(db=tmp_path / "m.sqlite3", since=1.0, until=2.0)
    assert got["weighted"] == 0 and got["responses"] == 0 and got["chats"] == []
    assert set(got["causes"]) == set(meter.CAUSES), "every cause is there, at nothing"


CONTEXT = """## Context Usage

**Model:** claude-opus-9
**Tokens:** 41.4k / 1m (4%)

### Estimated usage by category

| Category | Tokens | Percentage |
|----------|--------|------------|
| System prompt | 3.5k | 0.3% |
| MCP tools (deferred) | 45.3k | 4.5% |
| Memory files | 30k | 3% |
| Skills | 1.2k | 0.1% |
| Free space | 876.9k | 87.7% |

### MCP Tools

| Tool | Server | Tokens |
|------|--------|--------|
| mcp__docs__read | docs | 300 |

### Memory Files

| Type | Path | Tokens |
|------|------|--------|
| User | /home/user/.claude/CLAUDE.md | 20k |
| Project | /work/app/CLAUDE.md | 10k |

### Skills

| Skill | Source | Tokens |
|-------|--------|--------|
| big | User | ~1.1k |
| small | User | ~90 |
| tiny | Built-in | < 20 |
"""


def _answers(text, seen=None):
    def run(argv, **kw):
        if seen is not None:
            seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"type": "result", "result": text}), stderr="")
    return run


def test_context_tables_read_as_parts():
    parts = meter.standing_parts(CONTEXT)
    assert ("category", "Skills", 1200) in parts and ("category", "Memory files", 30000) in parts
    assert ("file", "/home/user/.claude/CLAUDE.md", 20000) in parts and ("file", "/work/app/CLAUDE.md", 10000) in parts
    assert ("skill", "big", 1100) in parts and ("skill", "tiny", 20) in parts
    assert not [p for p in parts if p[1] in ("Tokens", "mcp__docs__read", "Path", "Skill")]


def test_a_standing_read_runs_no_hooks_and_saves_no_session(tmp_path):
    db, seen = tmp_path / "m.sqlite3", []
    assert meter.read_standing(tmp_path, db=db, now=100.0, run=_answers(CONTEXT, seen), env={"PATH": "/x"})
    argv, kw = seen[0]
    assert argv[:3] == ["claude", "-p", "/context"] and "--no-session-persistence" in argv and "--strict-mcp-config" in argv
    assert json.loads(argv[argv.index("--settings") + 1]) == {"disableAllHooks": True}
    assert kw["cwd"] == str(tmp_path) and kw["env"] == {"PATH": "/x"} and kw["stdin"] == subprocess.DEVNULL
    got = meter.standing(db=db)[str(tmp_path)]
    assert got["at"] == 100.0 and ("file", "/work/app/CLAUDE.md", 10000) in got["parts"]


def test_a_standing_read_that_says_nothing_keeps_nothing(tmp_path):
    db = tmp_path / "m.sqlite3"

    def refused(argv, **kw):
        raise OSError("no such program")

    def late(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, stdout="not json", stderr="")

    assert meter.read_standing(tmp_path / "gone", db=db, run=_answers(CONTEXT)) is None
    for run in (refused, late, broken, _answers("no tables here")):
        assert meter.read_standing(tmp_path, db=db, run=run) is None
    assert meter.standing(db=db) == {}


def test_the_newest_standing_reading_of_a_folder_wins_and_old_ones_go(tmp_path):
    db = tmp_path / "m.sqlite3"
    meter.read_standing(tmp_path, db=db, now=100.0, run=_answers(CONTEXT))
    meter.read_standing(tmp_path, db=db, now=200.0, run=_answers(CONTEXT.replace("| 10k |", "| 7k |")))
    assert ("file", "/work/app/CLAUDE.md", 7000) in meter.standing(db=db)[str(tmp_path)]["parts"]
    assert ("file", "/work/app/CLAUDE.md", 10000) not in meter.standing(db=db)[str(tmp_path)]["parts"]
    assert meter.prune(db=db, keep_days=1, now=86400 + 150.0)["standing"] > 0
    assert meter.standing(db=db)[str(tmp_path)]["at"] == 200.0


def test_carrying_prices_each_part_by_the_calls_of_its_folders(tmp_path):
    db = tmp_path / "m.sqlite3"
    app, other, gone = tmp_path / "app", tmp_path / "other", tmp_path / "gone"
    app.mkdir()
    other.mkdir()
    meter.read_standing(app, db=db, now=500.0, run=_answers(CONTEXT))
    meter.read_standing(other, db=db, now=500.0, run=_answers(CONTEXT.replace("| Project | /work/app/CLAUDE.md | 10k |\n", "")))
    conn = meter.connect(db)
    opus, fable = "claude-opus-9", "claude-fable-9"
    rows = [
        # (id, session, at, model, input, output, read, write, subagent, cwd): the first call of a conversation pays the whole prefix
        ("a1", "s-a", 1000.0, opus, 1, 10, 0, 100000, 0, str(app)),
        ("a2", "s-a", 1010.0, opus, 1, 10, 100000, 500, 0, str(app)),
        ("a3", "s-a", 1020.0, opus, 1, 10, 100500, 500, 0, str(app)),
        ("h1", "s-a", 1030.0, opus, 1, 10, 0, 9000, 1, str(app)),
        ("b1", "s-b", 1000.0, fable, 1, 10, 0, 80000, 0, str(other)),
        ("c1", "s-c", 1000.0, opus, 1, 10, 900, 100, 0, str(gone)),
        ("o1", "s-old", -2000000.0, opus, 1, 10, 900, 100, 0, str(app)),
        ("e1", "s-end", 2000.0, opus, 1, 10, 0, 70000, 0, str(app)),  # at the end of the window, which is no part of it
    ]
    conn.executemany("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent, cwd) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    assert meter.busiest_folders(db=db, days=1, now=2000.0, limit=2)[:1] == [str(app)]
    got = meter.carrying(db=db, since=500.0, until=2000.0, now=2000.0)
    assert (got["responses"], got["responses_read"]) == (5, 4)
    by = {(p["kind"], p["name"]): p for p in got["parts"]}
    # app: one call wrote it and two read it, on Opus. other: one call wrote it, on Fable
    app_w, other_w = 12.5 * 5 + 2 * 5, 12.5 * 10
    app_e, other_e = 1.25 + 2 * 0.1, 1.25
    home = by[("file", "/home/user/.claude/CLAUDE.md")]
    assert home["folders"] == {str(app): 20000, str(other): 20000}
    assert home["weighted"] == 20000 * (app_w + other_w) and home["equivalents"] == 20000 * (app_e + other_e)
    only = by[("file", "/work/app/CLAUDE.md")]
    assert only["folders"] == {str(app): 10000} and only["weighted"] == 10000 * app_w
    assert by[("skills", "Skills")]["tokens"] == 1200
    # What a first call paid beyond the named parts: 100,001 less 31,200 in app and 80,001 less 21,200 in other. s-c's
    # folder has no reading, so it is held against app, the busiest, which leaves 0. s-old is too old for either figure
    assert (got["first_calls"], got["first_call"], got["rest"]) == (3, 80001, 58801)
    assert by[("rest", "rest")]["folders"] == {str(app): 58801, str(other): 58801}
    assert by[("rest", "rest")]["weighted"] == 58801 * (app_w + other_w)
    assert got["carried"]["weighted"] == sum(p["weighted"] for p in got["parts"])
    assert got["carried"]["equivalents"] == sum(p["equivalents"] for p in got["parts"])
    assert got["parts"][0]["weighted"] == max(p["weighted"] for p in got["parts"])
    assert got["folders"][str(app)] == {"at": 500.0, "responses": 3}
    assert got["skills"][0] == ("big", 1100)


def test_carrying_with_nothing_read_is_unknown_and_not_zero(tmp_path):
    got = meter.carrying(db=tmp_path / "m.sqlite3", since=1.0, until=2.0)
    assert got["parts"] == [] and got["rest"] is None and got["first_call"] is None and got["skills"] == []
    assert got["responses_read"] == 0


def _long_ago(db, calls, late=()):
    """A store with one conversation of `calls` responses that began long before the window, and one that began in it.
    `late` are more rows, as (id, session, at, read, subagent)."""
    conn = meter.connect(db)
    old = [(f"o{i}", "s-old", 1000.0 + i / 1000, 100, 0) for i in range(calls)]
    new = [("n0", "s-new", 9_000_000.0, 700, 0), ("n1", "s-new", 9_000_001.0, 900, 0)]
    conn.executemany("INSERT INTO responses(message_id, session_id, at, model, input, output, cache_read, cache_write, subagent, cwd) "
                     "VALUES (?, ?, ?, 'claude-opus-9', 0, 1, ?, 0, ?, '/work')", [*old, *new, *late])
    conn.commit()
    conn.close()


def _steps(monkeypatch, ask):
    """What `ask` made the database do, in hundreds of its own steps, which no load on the machine changes."""
    count, real = [0], meter.connect

    def counted(*a, **k):
        conn = real(*a, **k)
        conn.set_progress_handler(lambda: count.__setitem__(0, count[0] + 1), 100)
        return conn

    with monkeypatch.context() as m:
        m.setattr(meter, "connect", counted)
        got = ask()
    return count[0], got


def test_a_long_history_costs_the_first_calls_nothing(tmp_path, monkeypatch):
    until = 9_000_100.0
    cost = {}
    for calls in (10, 20_000):
        db = tmp_path / f"{calls}.sqlite3"
        # the old conversation goes on in the window, so both figures have to ask when it began
        _long_ago(db, calls, late=[("late", "s-old", 9_000_002.0, 5000, 0)])
        carried, got = _steps(monkeypatch, lambda db=db: meter.carrying(db=db, since=until - 1000, until=until, now=until))
        assert (got["first_calls"], got["first_call"]) == (1, 700), "s-old began before the window, however late it still calls"
        # the report's own part alone, since its growth figure counts a conversation's compactions from the start
        told, prefixes = _steps(monkeypatch, lambda db=db: meter._prefixes(meter.connect(db), ["s-new", "s-old"]))
        assert dict(prefixes) == {"s-new": 700, "s-old": 100}
        rep = meter.report(db=db, since=until - 1000, until=until, now=until)
        assert {c["session_id"]: c["prefix_tokens"] for c in rep["chats"]} == {"s-new": 700, "s-old": 100}
        cost[calls] = (carried, told)
    assert cost[20_000][0] <= cost[10][0] + 5, f"carrying read the old conversation's history: {cost}"
    assert cost[20_000][1] <= cost[10][1] + 5, f"the prefixes read the old conversation's history: {cost}"


def test_a_first_call_is_the_chats_own_and_has_a_time(tmp_path):
    db = tmp_path / "m.sqlite3"
    # a subagent answered before the chat did, a response has no time, and one conversation is a subagent's alone
    _long_ago(db, 1, late=[("h", "s-new", 8_999_999.0, 9, 1), ("t", "s-new", None, 9, 0), ("x", "s-sub", 9_000_000.0, 9, 1)])
    conn = meter.connect(db)
    assert meter._active_since(conn, 8_000_000.0) == ["s-new", "s-sub"]
    assert meter._active_since(conn, 9_000_001.0) == ["s-new"], "a response at the very start of the window counts"
    assert meter._first_calls(conn, ["s-new", "s-sub", "s-none"]) == [("s-new", 9_000_000.0, "/work", 700)]
    conn.close()


# ------------------------------------------------------------------------------ what each response was for
import datetime as _dt  # noqa: E402

import pytest  # noqa: E402

BASE = _dt.datetime(2027, 1, 15, 8, 0, tzinfo=_dt.timezone.utc)
MARKS = meter.Marks(prompt=r"Ticket (TKT-\d+)", calls={"close_ticket": ["ticket"], "reply": ["about"]})


@pytest.fixture(autouse=True)
def _no_marks_file(tmp_path, monkeypatch):
    monkeypatch.setattr(meter, "MARKS", tmp_path / "no-marks.json")


def iso(s):
    return (BASE + _dt.timedelta(seconds=s)).isoformat().replace("+00:00", "Z")


def compact(d):
    return (json.dumps(d, separators=(",", ":")) + "\n").encode()


def ask(text, s, *, sid="s-1"):
    return compact({"type": "user", "sessionId": sid, "timestamp": iso(s), "message": {"role": "user", "content": text}})


def result(s, text, *, sid="s-1"):
    return compact({"type": "user", "sessionId": sid, "timestamp": iso(s), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_x", "content": text}]}})


def queued(text, s, *, sid="s-1"):
    return compact({"type": "attachment", "sessionId": sid, "timestamp": iso(s),
                    "attachment": {"type": "queued_command", "prompt": text}})


def said(mid, s, *, output=7, calls=(), sid="s-1", side=False, agent=None):
    blocks = [{"type": "tool_use", "id": use, "name": name, "input": given} for name, given, use in calls] or \
             [{"type": "text", "text": "secret words"}]
    d = {"type": "assistant", "sessionId": sid, "timestamp": iso(s), "isSidechain": side,
         "message": {"id": mid, "model": "claude-opus-9", "content": blocks,
                     "usage": {"input_tokens": 3, "output_tokens": output, "cache_read_input_tokens": 1001,
                               "cache_creation_input_tokens": 11}}}
    if agent:
        d["agentId"] = agent
    return compact(d)


def told(use):
    return (f"<task-notification>\n<task-id>b1</task-id>\n<tool-use-id>{use}</tool-use-id>\n"
            "<status>completed</status>\n<summary>done</summary>\n</task-notification>")


def notice(use, s):
    return ask(told(use), s)


def chat(root):
    """One invented chat with every case of the rule, and a subagent."""
    (root / "p" / "s-1" / "subagents").mkdir(parents=True)
    (root / "p" / "s-1.jsonl").write_bytes(b"".join([
        said("m0", -5),
        ask("Ticket TKT-1, please fix the secret words", 0), said("m1", 1),
        said("m2", 2, calls=[("close_ticket", {"ticket": "TKT-1"}, "toolu_c1"), ("Agent", {"prompt": "look"}, "toolu_agent")]),
        result(3, "a result that names Ticket TKT-9"),
        ask("Ticket TKT-2\n\nTicket TKT-3", 10), said("m3", 11),
        said("m4", 12, output=1), said("m4", 12.5, calls=[("close_ticket", {"ticket": "TKT-3"}, "toolu_c2")]),
        said("m5", 13, calls=[("reply", {"about": "not an id at all"}, "toolu_c3")]),
        ask("Ticket TKT-4", 20), said("m6", 21, calls=[("Bash", {"command": "make", "run_in_background": True}, "toolu_bg")]),
        notice("toolu_bg", 30), said("m7", 31),
        ask("hello", 40), said("m8", 41),
        ask("next", 70), said("m10", 71), queued("Ticket TKT-5 arrived", 72), said("m11", 73),
    ]))
    sub = root / "p" / "s-1" / "subagents"
    (sub / "agent-x1.jsonl").write_bytes(said("sa1", 50, side=True, agent="x1") + said("sa2", 51, side=True, agent="x1"))
    (sub / "agent-x1.meta.json").write_text(json.dumps({"toolUseId": "toolu_agent"}))


def test_each_response_goes_to_the_item_its_turn_names_and_says_how_sure(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=MARKS)
    got = {a["message_id"]: (a["items"], a["kind"]) for a in meter.assignments("s-1", since=0, until=NOW * 2, db=db)}
    assert got == {
        "m0": ([], "unattributed"),  # before the first prompt
        "m1": (["TKT-1"], "measured"), "m2": (["TKT-1"], "measured"),
        "m3": (["TKT-2", "TKT-3"], "shared"),  # a prompt that pasted two, before any call
        "m4": (["TKT-3"], "split"),  # its call's line came after its first line
        "m5": (["TKT-3"], "split"),  # a field that is not an id names nothing
        "m6": (["TKT-4"], "measured"), "m7": (["TKT-4"], "linked"),
        "m8": ([], "unattributed"),
        "sa1": (["TKT-1"], "measured"), "sa2": (["TKT-1"], "measured"),  # where the call that started it was made
        "m10": (["TKT-5"], "measured"), "m11": (["TKT-5"], "measured"),  # a message that arrived while the turn ran
    }
    turns = {a["message_id"]: a["turn"] for a in meter.assignments("s-1", since=0, until=NOW * 2, db=db)}
    assert turns["m0"] is None and turns["sa1"] == turns["m1"] == BASE.timestamp()


def test_a_window_with_no_response_reads_none_of_the_sessions_history(tmp_path, monkeypatch):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=MARKS)
    read = []

    class Turns(meter._Turns):
        def __init__(self, conn, session_id, key):
            read.append(session_id)
            super().__init__(conn, session_id, key)

    monkeypatch.setattr(meter, "_Turns", Turns)
    first = meter.assignments("s-1", since=0, until=NOW * 2, db=db)[0]["at"]
    read.clear()
    assert meter.assignments("s-1", since=0, until=first, db=db) == [] and meter.assignments("s-9", since=0, until=NOW * 2, db=db) == []
    assert read == []
    # a window that holds one response, by a hair, is read in full
    assert len(meter.assignments("s-1", since=0, until=first + 0.001, db=db)) == 1 and read == ["s-1"]


def test_turns_that_background_jobs_woke_are_worked_out_once_each(tmp_path, monkeypatch):
    # each turn is woken by the five jobs the turn before it started, so there are 5 ** 7 ways back to the first
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "p").mkdir(parents=True)
    lines = [ask("Ticket TKT-1", 0)]
    for turn in range(8):
        if turn:  # the first of the five starts the turn, and the others arrive while it runs
            lines.append(notice(f"toolu_{turn - 1}_0", turn * 100))
            lines += [queued(told(f"toolu_{turn - 1}_{n}"), turn * 100 + n) for n in range(1, 5)]
        job = {"command": "make", "run_in_background": True}
        lines.append(said(f"r{turn}", turn * 100 + 10, calls=[("Bash", job, f"toolu_{turn}_{n}") for n in range(5)]))
        lines.append(said(f"r{turn}b", turn * 100 + 20))
    (root / "p" / "s-1.jsonl").write_bytes(b"".join(lines))
    meter.read_all(root=root, db=db, marks=MARKS)
    asked, real = [], meter._Turns.at
    monkeypatch.setattr(meter._Turns, "at", lambda self, *a: asked.append(1) or real(self, *a))
    got = {a["message_id"]: (tuple(a["items"]), a["kind"]) for a in meter.assignments("s-1", since=0, until=NOW * 2, db=db)}
    assert got["r0"] == (("TKT-1",), "measured")
    assert {got[f"r{turn}{part}"] for turn in range(1, 8) for part in ("", "b")} == {(("TKT-1",), "linked")}
    assert len(asked) < 500, f"{len(asked)} moments were asked about for {len(got)} responses"


def test_the_items_and_the_rest_add_up_to_the_report_to_the_token(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=MARKS)
    since, until = BASE.timestamp() - 3600, BASE.timestamp() + 3600
    got = meter.attribute("s-1", since=since, until=until, db=db)
    chat_row = next(c for c in meter.report(db=db, since=since, until=until, now=until)["chats"] if c["session_id"] == "s-1")
    for name in meter.COUNTS:
        assert got["total"][name] == chat_row[name]
        assert sum(i[name] for i in got["items"]) + got["unattributed"][name] == chat_row[name]
    assert got["total"]["responses"] == chat_row["responses"] == 13
    assert abs(sum(i["weighted"] for i in got["items"]) + got["unattributed"]["weighted"] - chat_row["weighted"]) < 1e-6
    assert abs(sum(got["kinds"].values()) - chat_row["weighted"]) < 1e-6
    items = {i["item"]: i for i in got["items"]}
    # m3 is shared by two: an odd count gives its extra token to the first in order
    assert (items["TKT-2"]["output"], items["TKT-3"]["output"] - 7 - 7) == (4, 3)
    assert set(items["TKT-4"]["kinds"]) == {"measured", "linked"}
    assert got["unattributed"]["responses"] == 2


def test_short_forms_of_an_id_name_one_item_through_key(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "p").mkdir(parents=True)
    (root / "p" / "s-1.jsonl").write_bytes(ask("Ticket TKT-1234", 0) + said("m1", 1)
                                           + said("m2", 2, calls=[("close_ticket", {"ticket": "TKT-12"}, "toolu_1")]))
    meter.read_all(root=root, db=db, marks=MARKS)
    plain = {a["message_id"]: a["kind"] for a in meter.assignments("s-1", since=0, until=NOW * 2, db=db)}
    assert plain == {"m1": "split", "m2": "split"}
    keyed = meter.assignments("s-1", since=0, until=NOW * 2, db=db, key=lambda tag: tag[:6])
    assert {(tuple(a["items"]), a["kind"]) for a in keyed} == {(("TKT-12",), "measured")}


def test_the_store_keeps_ids_and_never_the_text_around_them(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=MARKS)
    conn = meter.connect(db)
    try:
        dump = json.dumps([conn.execute(f"SELECT * FROM {t}").fetchall()  # noqa: S608 - the store's own tables
                           for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")])
        tags = {r[0] for r in conn.execute("SELECT tag FROM marks WHERE place IN ('prompt', 'call')")}
    finally:
        conn.close()
    assert "secret" not in dump and "please" not in dump and "not an id" not in dump
    assert tags == {"TKT-1", "TKT-2", "TKT-3", "TKT-4", "TKT-5"}, "an id in a tool's result is not a prompt's"


def test_a_tools_result_is_never_parsed(tmp_path, monkeypatch):
    f = tmp_path / "a.jsonl"
    f.write_bytes(ask("Ticket TKT-1", 0) + result(1, "x" * 100000) + said("m1", 2))
    parsed = []
    real = meter._parse
    monkeypatch.setattr(meter, "_parse", lambda raw: parsed.append(len(raw)) or real(raw))
    conn = meter.connect(tmp_path / "m.sqlite3")
    assert meter.read_file(conn, f, MARKS) == 1
    conn.close()
    assert len(parsed) == 2 and max(parsed) < 1000


def test_a_skipped_window_keeps_no_prompt_or_mark_and_still_counts_the_spend(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    skip = meter.Marks(prompt=MARKS.prompt.pattern, calls=dict(MARKS.calls),
                       skip=[{"session": "s-1", "from": iso(9), "to": iso(35)}])
    meter.read_all(root=root, db=db, marks=skip)
    assert rows(db, "SELECT count(*) FROM marks WHERE at >= %s AND at < %s" % (BASE.timestamp() + 9, BASE.timestamp() + 35)) == [(0,)]
    answers = meter.assignments("s-1", since=0, until=NOW * 2, db=db)
    got = {a["message_id"]: (a["items"], a["kind"]) for a in answers}
    assert all(got[m] == ([], "unattributed") for m in ("m3", "m4", "m5", "m6", "m7")), "never the turn before the window"
    assert got["m2"] == (["TKT-1"], "measured") and got["m11"] == (["TKT-5"], "measured")
    assert next(a["turn"] for a in answers if a["message_id"] == "m3") == BASE.timestamp() + 9, "the window is a turn of its own"
    assert meter.attribute("s-1", since=0, until=NOW * 2, db=db)["unattributed"]["responses"] == 7
    assert rows(db, "SELECT count(*) FROM responses") == [(13,)]


def test_a_changed_configuration_marks_every_transcript_again(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=meter.Marks())
    assert rows(db, "SELECT count(*) FROM marks WHERE place IN ('prompt', 'call')") == [(0,)]
    assert rows(db, "SELECT count(*) FROM prompts") == [(6,)], "the turns are kept with no configuration"
    assert meter.read_all(root=root, db=db, marks=meter.Marks())["files"] == 2
    assert meter.read_all(root=root, db=db, marks=meter.Marks())["responses"] == 0
    assert meter.read_all(root=root, db=db, marks=MARKS)["responses"] == 13, "read again from the start"
    assert rows(db, "SELECT count(*) FROM marks WHERE place IN ('prompt', 'call')") == [(7,)]
    assert rows(db, "SELECT count(*), sum(output) FROM responses") == [(13, 7 * 13)], "the counts stay"


def test_the_configuration_comes_from_a_file_and_a_bad_one_is_refused(tmp_path):
    assert meter.Marks.load(tmp_path / "missing.json").fingerprint == meter.Marks().fingerprint
    f = tmp_path / "marks.json"
    f.write_text(json.dumps({"prompt": r"Ticket (TKT-\d+)", "calls": {"close_ticket": ["ticket"]},
                             "skip": [{"session": "s-1", "from": iso(0), "to": iso(5)}]}))
    got = meter.Marks.load(f)
    assert got.ids("Ticket TKT-7 and Ticket TKT-8") == ["TKT-7", "TKT-8"] and got.calls == {"close_ticket": ("ticket",)}
    assert got.skipped("s-1", BASE.timestamp() + 1) and not got.skipped("s-1", BASE.timestamp() + 5)
    with pytest.raises(ValueError, match="group"):
        meter.Marks(prompt=r"Ticket TKT-\d+")
    with pytest.raises(ValueError, match="skipped window"):
        meter.Marks(skip=[{"session": "s-1", "from": "soon"}])
    f.write_text("[1]")
    with pytest.raises(ValueError, match="object"):
        meter.Marks.load(f)
    f.write_text("{not json")
    with pytest.raises(ValueError):
        meter.Marks.load(f)


def test_a_store_from_before_turns_reads_each_transcript_again(tmp_path):
    db = tmp_path / "m.sqlite3"
    conn = meter.connect(db)
    conn.execute("DROP TABLE prompts")
    conn.execute("INSERT INTO positions VALUES ('/x', 10, 'seam', 10)")
    conn.commit()
    conn.close()
    conn = meter.connect(db)
    assert conn.execute("SELECT count(*) FROM positions").fetchone() == (0,)
    assert "agent" in [r[1] for r in conn.execute("PRAGMA table_info(responses)")]
    conn.close()


def test_meter_items_prints_a_chats_split(tmp_path, monkeypatch, capsys):
    from claude_ops import cli
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=MARKS)
    monkeypatch.setattr(meter, "DB", db)
    monkeypatch.setattr(time, "time", lambda: BASE.timestamp() + 3600)
    assert cli.main(["meter", "items", "--session", "s-1", "--days", "1"]) == 0
    assert {i["item"] for i in json.loads(capsys.readouterr().out)["items"]} == {"TKT-1", "TKT-2", "TKT-3", "TKT-4", "TKT-5"}
    with pytest.raises(SystemExit, match="--session"):
        cli.main(["meter", "items"])


def test_jobs_say_when_background_work_started_and_came_back(tmp_path):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    chat(root)
    meter.read_all(root=root, db=db, marks=MARKS)
    got = meter.jobs("s-1", since=0, until=NOW * 2, db=db)
    assert [(j["tool_use_id"], j["started"] - BASE.timestamp(), j["noticed"] and j["noticed"] - BASE.timestamp(),
             j["last"] and j["last"] - BASE.timestamp()) for j in got] == [("toolu_agent", 2, None, 51), ("toolu_bg", 21, 30, None)]
    assert meter.jobs("s-1", since=BASE.timestamp() + 10, until=NOW * 2, db=db)[0]["tool_use_id"] == "toolu_bg"


def test_a_read_that_is_stopped_keeps_each_file_it_finished(tmp_path, monkeypatch):
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "p").mkdir(parents=True)
    for n in range(3):
        (root / "p" / f"s-{n}.jsonl").write_bytes(said(f"m{n}", n, sid=f"s-{n}"))
    real, seen = meter.read_file, []

    def stop_at_the_third(conn, path, marks=None, pace=None):
        if len(seen) == 2:
            raise KeyboardInterrupt
        seen.append(path)
        return real(conn, path, marks, pace)

    monkeypatch.setattr(meter, "read_file", stop_at_the_third)
    with pytest.raises(KeyboardInterrupt):
        meter.read_all(root=root, db=db, marks=MARKS)
    assert rows(db, "SELECT count(*) FROM responses") == [(2,)] and rows(db, "SELECT count(*) FROM positions") == [(2,)]


def _transcript(n, twice=()):
    """`n` responses, one line each, and the ones in `twice` written on two lines, as a response written in parts."""
    out = b""
    for i in range(n):
        out += line(f"m{i}", i + 1)
        if i in twice:
            out += line(f"m{i}", i + 5)
    return out


def _still(rows):
    """A pace whose pieces keep one size."""
    return meter._Pace(rows=rows, low=rows, high=rows)


def _saved(conn):
    return conn.execute("SELECT message_id, at, input, output, cache_read, cache_write, shown FROM responses "
                        "ORDER BY message_id").fetchall()


def _whole(tmp_path, f):
    """The rows one commit saves from `f`, to compare pieces with."""
    conn = meter.connect(tmp_path / "whole.sqlite3")
    try:
        meter.read_file(conn, f, pace=_still(10**6))
        return _saved(conn)
    finally:
        conn.close()


def test_a_large_transcript_is_saved_in_pieces_each_with_its_position(tmp_path, monkeypatch):
    f = tmp_path / "a.jsonl"
    f.write_bytes(_transcript(23, twice={4, 9}))
    real, pieces = meter._save_piece, []

    def spy(conn, path, piece, read_to, seam, size, pace, agent_row=None):
        pieces.append((read_to, size, sorted(piece.found)))
        return real(conn, path, piece, read_to, seam, size, pace, agent_row)

    monkeypatch.setattr(meter, "_save_piece", spy)
    conn = meter.connect(tmp_path / "m.sqlite3")
    assert meter.read_file(conn, f, pace=_still(5)) == 23
    assert [len(ids) for _at, _size, ids in pieces] == [5, 5, 5, 5, 3]
    assert [size for _at, size, _ids in pieces] == [None] * 4 + [f.stat().st_size], \
        "a piece before the end saves no size, so the next read goes on from it"
    data = f.read_bytes()
    for read_to, _size, ids in pieces:
        assert data[:read_to].endswith(b"\n") and sorted(meter.responses_in(data[:read_to].splitlines(True))) == \
            sorted(sum((p[2] for p in pieces if p[0] <= read_to), [])), "each position ends the lines its rows came from"
    assert "m4" in pieces[0][2] and "m9" in pieces[1][2], "the two lines of one response stay in one piece"
    assert _saved(conn) == _whole(tmp_path, f), "the pieces save what one commit saves, shown included"
    assert meter.read_file(conn, f, pace=_still(5)) == 0
    conn.close()


def test_a_read_stopped_between_two_pieces_goes_on_from_the_last(tmp_path, monkeypatch):
    f, db = tmp_path / "a.jsonl", tmp_path / "m.sqlite3"
    f.write_bytes(_transcript(23, twice={4, 9}))
    real, calls = meter._save_piece, []

    def crash_at_the_third(*a, **k):
        calls.append(1)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return real(*a, **k)

    monkeypatch.setattr(meter, "_save_piece", crash_at_the_third)
    conn = meter.connect(db)
    with pytest.raises(KeyboardInterrupt):
        meter.read_file(conn, f, pace=_still(5))
    conn.close()
    monkeypatch.setattr(meter, "_save_piece", real)
    conn = meter.connect(db)
    read_to, size = conn.execute("SELECT read_to, size FROM positions").fetchone()
    before = meter.responses_in(f.read_bytes()[:read_to].splitlines(True))
    assert size is None and len(before) == 10
    assert [r[0] for r in _saved(conn)] == sorted(before), "the position matches the rows saved"
    assert meter.read_file(conn, f, pace=_still(5)) == 13, "the next read goes on after the last piece"
    assert _saved(conn) == _whole(tmp_path, f)
    conn.close()


def test_the_pace_halves_after_a_long_hold_and_grows_after_short_ones():
    p = meter._Pace(hold=1.0, rows=2000, low=50, high=8000)
    p.after(0.6)
    assert p.rows == 1000
    p.after(0.3)
    assert p.rows == 1000, "a hold between an eighth and a half of the limit keeps the size"
    p.after(0.1)
    assert p.rows == 2000
    for _ in range(10):
        p.after(0.01)
    assert p.rows == 8000
    for _ in range(20):
        p.after(5.0)
    assert p.rows == 50 and p.longest == 5.0


def test_a_slow_piece_makes_the_next_ones_smaller(tmp_path, monkeypatch):
    f = tmp_path / "a.jsonl"
    f.write_bytes(_transcript(30))
    ticks = iter(range(1000))
    pace = meter._Pace(hold=1.0, rows=8, low=1, high=8, clock=lambda: next(ticks) * 0.9)
    real, sizes = meter._save_piece, []

    def spy(conn, path, piece, *a, **k):
        sizes.append(len(piece.found))
        return real(conn, path, piece, *a, **k)

    monkeypatch.setattr(meter, "_save_piece", spy)
    conn = meter.connect(tmp_path / "m.sqlite3")
    assert meter.read_file(conn, f, pace=pace) == 30
    assert sizes[:5] == [8, 4, 2, 1, 1] and pace.longest == pytest.approx(0.9), \
        "each piece held 0.9 s against a limit of 1 s, so the next is half its size"
    conn.close()


class _Libc:
    """Stands in for the C library's disk policy calls."""

    def __init__(self, policy, refuse=False):
        self.policy, self.refuse, self.calls = policy, refuse, []

    def getiopolicy_np(self, iotype, scope):
        return self.policy

    def setiopolicy_np(self, iotype, scope, policy):
        self.calls.append((iotype, scope, policy))
        if self.refuse:
            return -1
        self.policy = policy
        return 0


def test_a_throttled_process_writes_at_the_normal_policy_and_gets_its_own_back():
    lib = _Libc(3)
    with meter._unthrottled(lib):
        assert lib.policy == 1
    assert lib.policy == 3 and lib.calls == [(0, 0, 1), (0, 0, 3)], "the process scope, raised and then put back"
    with pytest.raises(RuntimeError), meter._unthrottled(lib):
        raise RuntimeError
    assert lib.policy == 3, "and put back when the writes fail"
    lib = _Libc(0)
    with meter._unthrottled(lib):
        pass
    assert lib.calls == [], "a process that is not throttled is left alone"
    lib = _Libc(4, refuse=True)
    with meter._unthrottled(lib):
        pass
    assert lib.calls == [(0, 0, 1)], "a raise the system refuses is not undone"


def test_every_write_of_a_read_runs_at_the_normal_policy(tmp_path, monkeypatch):
    lib = _Libc(3)
    monkeypatch.setattr(meter, "_libc", lambda: lib)
    root, db = tmp_path / "projects", tmp_path / "m.sqlite3"
    (root / "p").mkdir(parents=True)
    (root / "p" / "s-1.jsonl").write_bytes(_transcript(12))
    conn = meter.connect(db)
    conn.execute("INSERT OR REPLACE INTO settings(name, value) VALUES ('marks', 'before')")
    conn.commit()
    conn.close()
    seen = []
    real_connect = meter.connect

    def traced(*a, **k):
        c = real_connect(*a, **k)
        c.set_trace_callback(lambda sql: seen.append((sql.split()[0].upper(), lib.policy)))
        return c

    monkeypatch.setattr(meter, "connect", traced)
    got = meter.read_all(root=root, db=db, marks=MARKS)
    assert got["files"] == 1 and got["responses"] == 12 and "longest_hold_s" in got
    writes = [(sql, policy) for sql, policy in seen if sql in ("INSERT", "DELETE", "UPDATE", "COMMIT")]
    assert writes and all(policy == 1 for _sql, policy in writes), writes
    assert lib.policy == 3, "the throttled policy is back once the read is done"


@pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/sbin/taskpolicy"), reason="macOS only")
def test_under_taskpolicy_throttle_the_process_policy_is_raised_and_put_back():
    code = ("from claude_ops import meter\n"
            "lib = meter._libc()\n"
            "before = lib.getiopolicy_np(0, 0)\n"
            "with meter._unthrottled():\n"
            "    inside = lib.getiopolicy_np(0, 0)\n"
            "print(before, inside, lib.getiopolicy_np(0, 0))\n")
    got = subprocess.run(["/usr/sbin/taskpolicy", "-d", "throttle", sys.executable, "-c", code],
                         capture_output=True, text=True, timeout=60)
    before, inside, after = (int(x) for x in got.stdout.split())
    assert before == 3 and inside not in (3, 4, 5) and after == 3, got.stdout + got.stderr
