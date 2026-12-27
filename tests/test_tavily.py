"""One Tavily MCP server for several keys: it moves to the next key at a key's limit, and speaks MCP."""
import io
import json

import pytest

from claude_ops import tavily


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def keys(tmp_path, n=3, clock=None):
    return tavily.Keys([f"key-{i}" for i in range(1, n + 1)], state=tmp_path / "rest.json",
                       clock=clock or Clock())


def test_keys_come_from_the_environment():
    assert tavily.keys_from_env({"TAVILY_API_KEYS": "a,b, c"}) == ["a", "b", "c"]
    assert tavily.keys_from_env({"TAVILY_API_KEY": "solo"}) == ["solo"]
    assert tavily.keys_from_env({}) == []


def test_a_key_at_its_limit_rests_and_the_next_is_used(tmp_path):
    clock = Clock()
    ks = keys(tmp_path, clock=clock)
    calls = []

    def send(method, url, key, body):
        calls.append(key)
        return (429, {"detail": "limit"}) if key == "key-1" else (200, {"results": [], "key": key})

    key, status, out = tavily.call(ks, "POST", "/search", {"query": "x"}, send)
    assert (key, status) == ("key-2", 200) and calls == ["key-1", "key-2"]
    # the next request starts with the key that worked, and skips the resting one
    calls.clear()
    tavily.call(ks, "POST", "/search", {"query": "y"}, send)
    assert calls == ["key-2"]
    # another server reading the same state skips it too, and never sees a key in the file
    other = tavily.Keys(["key-1", "key-2", "key-3"], state=tmp_path / "rest.json", clock=clock)
    assert other.usable() == ["key-2", "key-3"]
    assert "key-1" not in (tmp_path / "rest.json").read_text()
    # an hour later the key is used again
    clock.t += tavily.REST_S[429] + 1
    assert "key-1" in other.usable()


def test_every_key_at_its_limit_is_said_with_when_one_comes_back(tmp_path):
    ks = keys(tmp_path, n=2)

    def send(method, url, key, body):
        return 432, {"detail": "plan limit"}

    with pytest.raises(tavily.Exhausted):
        tavily.call(ks, "POST", "/search", {"query": "x"}, send)
    text, err = tavily.run_tool(ks, "tavily_search", {"query": "x"}, send)
    assert err and "every Tavily key is at its limit" in text and "until its next month begins" in text


def test_usage_says_what_each_key_has_left():
    answers = {
        "plan": (200, {"key": {"usage": 10, "limit": None}, "account": {"plan_usage": 940, "plan_limit": 1000}}),
        "over": (200, {"key": {"usage": 1006, "limit": None}, "account": {"plan_usage": 1006, "plan_limit": 1000}}),
        "own": (200, {"key": {"usage": 45, "limit": 50}, "account": {"plan_usage": 100, "plan_limit": 1000}}),
        "free": (200, {"key": {"usage": 3, "limit": None}, "account": {"plan_usage": 3, "plan_limit": None}}),
        "bad": (401, {"detail": "no"}),
        "away": (0, {"error": "Tavily did not answer: timeout"}),
    }
    asked = []

    def send(method, url, key, body):
        asked.append((method, url, body))
        return answers[key]

    rows = tavily.usage(list(answers), send)
    assert set(asked) == {("GET", "https://api.tavily.com/usage", None)} and len(asked) == len(answers)
    assert [(r["used"], r["limit"], r["left"]) for r in rows] == [
        (940, 1000, 60), (1006, 1000, 0), (45, 50, 5), (None,) * 3, (None,) * 3, (None,) * 3]
    assert [r["error"] for r in rows] == [
        None, None, None, "Tavily named no limit", "HTTP 401", "Tavily did not answer: timeout"]
    assert rows[0]["key"] == tavily.fingerprint("plan") and "plan" not in json.dumps(rows[0])


def test_usage_is_printed_and_says_when_no_key_answered(monkeypatch, capsys):
    monkeypatch.setenv("TAVILY_API_KEYS", "secret-one")
    row = {"key": "h", "used": 1, "limit": 2, "left": 1, "error": None}
    monkeypatch.setattr(tavily, "usage", lambda keys: [row])
    assert tavily.main(["--usage"]) == 0 and json.loads(capsys.readouterr().out) == [row]
    monkeypatch.setattr(tavily, "usage", lambda keys: [{**row, "error": "HTTP 401"}])
    assert tavily.main(["--usage"]) == 1
    monkeypatch.delenv("TAVILY_API_KEYS")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    assert tavily.main(["--usage"]) == 2


def test_an_invalid_key_rests_a_day_and_other_errors_are_answered(tmp_path):
    ks = keys(tmp_path, n=2)

    def send(method, url, key, body):
        return (401, {"detail": "bad key"}) if key == "key-1" else (400, {"detail": "bad query"})

    text, err = tavily.run_tool(ks, "tavily_search", {"query": "x", "include_domains": []}, send)
    assert err and "bad query" in text
    assert ks.usable() == ["key-2"]


def test_each_tool_posts_to_its_endpoint_without_empty_arguments(tmp_path):
    ks = keys(tmp_path)
    seen = []

    def send(method, url, key, body):
        seen.append((method, url, body))
        return 200, {"ok": True}

    for name in ("tavily_search", "tavily_extract", "tavily_crawl", "tavily_map"):
        text, err = tavily.run_tool(ks, name, {"query": "q", "urls": ["https://example.org"],
                                               "url": "https://example.org", "country": ""}, send)
        assert not err and json.loads(text) == {"ok": True}
    assert [u.rsplit("/", 1)[-1] for _m, u, _b in seen] == ["search", "extract", "crawl", "map"]
    assert all("country" not in b for _m, _u, b in seen)
    assert tavily.run_tool(ks, "tavily_nothing", {}, send)[1] is True


def test_research_is_started_and_polled_with_the_key_that_started_it(tmp_path):
    ks = keys(tmp_path)
    answers = iter([(200, {"status": "pending"}), (200, {"status": "completed", "content": "the report"})])
    seen = []

    def send(method, url, key, body):
        seen.append((method, url.rsplit("/", 2)[-2:], key))
        if method == "POST":
            return (429, {}) if key == "key-1" else (200, {"request_id": "r1"})
        return next(answers)

    text, err = tavily.run_tool(ks, "tavily_research", {"input": "why"}, send, sleep=lambda s: None)
    assert not err and text == "the report"
    assert [k for m, _u, k in seen if m == "GET"] == ["key-2", "key-2"]


def test_it_speaks_mcp_over_stdio(tmp_path):
    ks = keys(tmp_path)

    def send(method, url, key, body):
        return 200, {"results": [{"title": "t", "url": "https://example.org"}]}

    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "tavily_search", "arguments": {"query": "x"}}},
             {"jsonrpc": "2.0", "id": 4, "method": "no/such"}]
    out = io.StringIO()
    assert tavily.serve(io.StringIO("\n".join(json.dumps(m) for m in lines) + "\n\nnot json\n"), out, ks, send) == 0
    got = sorted((json.loads(x) for x in out.getvalue().splitlines()), key=lambda g: g["id"])   # a call runs beside the rest
    assert [g["id"] for g in got] == [1, 2, 3, 4]
    assert got[0]["result"]["capabilities"] == {"tools": {}} and got[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [t["name"] for t in got[1]["result"]["tools"]] == [
        "tavily_search", "tavily_extract", "tavily_crawl", "tavily_map", "tavily_research"]
    assert got[2]["result"]["isError"] is False and "example.org" in got[2]["result"]["content"][0]["text"]
    assert got[3]["error"]["code"] == -32601


def test_a_long_call_over_stdio_holds_up_nobody_else(tmp_path):
    """One copy may answer many sessions, so a research task of minutes must not make them all wait."""
    import os
    import threading
    release, lines = threading.Event(), []

    def send(method, url, key, body):
        if body.get("query") == "slow":
            assert release.wait(20)
        return 200, {"results": [body["query"]]}

    class Out(io.StringIO):
        def write(self, s):
            lines.append(json.loads(s)["id"])
            if lines[-1] == 3:                           # the last that was asked is answered while the first still waits
                release.set()

    r, w = os.pipe()
    with os.fdopen(w, "w") as ask:
        for mid, method, query in ((1, "tools/call", "slow"), (2, "ping", None), (3, "tools/call", "quick")):
            ask.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": {
                "name": "tavily_search", "arguments": {"query": query}}}) + "\n")
    with os.fdopen(r) as stdin:
        assert tavily.serve(stdin, Out(), keys(tmp_path), send) == 0
    assert lines == [2, 3, 1]                            # and what was asked before the end is still answered


def test_keys_refused_in_the_same_moment_all_rest(tmp_path):
    import threading
    ks = keys(tmp_path, n=8)
    each = [threading.Thread(target=ks.rest, args=(k, 429)) for k in ks.keys]
    for t in each:
        t.start()
    for t in each:
        t.join()
    assert ks.usable() == [] and len(json.loads((tmp_path / "rest.json").read_text())) == 8


def test_without_a_key_it_says_so_and_stops():
    assert tavily.serve(io.StringIO(""), io.StringIO(), tavily.Keys([])) == 2


# ---- one server for every chat, over HTTP instead of one process per chat ----

def _running(keys, send):
    """Start a shared server on a port the system chooses and give back its address."""
    import threading
    import time as _t
    port = []
    threading.Thread(target=tavily.serve_http,
                     kwargs=dict(host="127.0.0.1", port=0, keys=keys, send=send,
                                 ready=port.append), daemon=True).start()
    for _ in range(400):
        if port:
            return f"http://127.0.0.1:{port[0]}/mcp"
        _t.sleep(0.005)
    raise AssertionError("the shared server did not say which port it bound")


def _post(url, body, origin=None):
    import urllib.error
    import urllib.request
    head = {"Content-Type": "application/json",
            "Accept": "application/json, text/event-stream"}
    if origin:
        head["Origin"] = origin
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(), headers=head)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, (r.read() or b"").decode()
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"").decode()


@pytest.fixture()
def shared(tmp_path, monkeypatch):
    monkeypatch.setattr(tavily, "STATE", tmp_path / "keys.json")
    return _running(tavily.Keys(["key-one"]), lambda *a, **k: (200, json.dumps({"results": []})))


def test_a_request_is_answered_with_one_json_object(shared):
    code, body = _post(shared, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert code == 200
    assert json.loads(body)["result"]["serverInfo"]["name"] == "tavily"
    code, body = _post(shared, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert code == 200 and len(json.loads(body)["result"]["tools"]) == len(tavily.TOOLS)


def test_a_notification_is_accepted_with_no_body(shared):
    # ⛔ the transport requires 202 and an empty body for a message with no id. Answering 200 with a
    # JSON-RPC object instead is accepted by some clients and refused by others, so it is checked.
    code, body = _post(shared, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert code == 202 and body == ""


def test_a_page_on_another_site_cannot_use_this_server(shared):
    # ⛔ the keys live in this process, so a page open in any browser must not reach it. A browser
    # sends Origin and a command-line client does not.
    assert _post(shared, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                 origin="https://example.org")[0] == 403
    # ⭐ the near misses on both sides: a localhost page is allowed, and so is no Origin at all,
    # so the check is refusing foreign pages rather than refusing everything
    assert _post(shared, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
                 origin="http://localhost:3000")[0] == 200
    assert _post(shared, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"})[0] == 200


def test_no_event_stream_is_offered_so_a_get_says_so(shared):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(shared, method="GET", headers={"Accept": "text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    # the transport allows a server with no stream to answer 405 here, rather than pretending
    assert code == 405


def test_the_default_transport_is_still_one_server_a_chat(monkeypatch):
    # ⛔ an existing configuration names no transport, so the plain form must keep working exactly
    # as before; only --http listens
    called = []
    monkeypatch.setattr(tavily, "serve", lambda: called.append("stdio") or 0)
    monkeypatch.setattr(tavily, "serve_http", lambda *a, **k: called.append(("http", a)) or 0)
    tavily.main([])
    assert called == ["stdio"]
    called.clear()
    tavily.main(["--http"])
    assert called == [("http", (tavily.HOST, tavily.PORT))]
    called.clear()
    tavily.main(["--http", "127.0.0.1:9999"])
    assert called == [("http", ("127.0.0.1", 9999))]


def test_a_bad_body_is_refused_rather_than_crashing_the_shared_server(shared):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(shared, method="POST", data=b"not json at all",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    assert code == 400
    # ⭐ and the server is still answering afterwards, which is the point of the check: one chat
    # sending nonsense must not take the server away from the other forty
    assert _post(shared, {"jsonrpc": "2.0", "id": 9, "method": "ping"})[0] == 200
