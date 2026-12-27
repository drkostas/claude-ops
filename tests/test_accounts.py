import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import urllib.error
from email.message import Message

from claude_ops import accounts as ac

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
H = dt.timedelta(hours=1)


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS keychain")
def test_item_round_trip_never_puts_the_secret_on_a_command_line():
    service = f"claude-ops-test-accounts-{os.getpid()}"      # its own entry, so two runs at once do not delete each other's
    seen = []

    def run(argv, **kw):
        seen.append(list(argv))
        return subprocess.run(argv, **kw)

    secret_a, secret_r = "a" * 20, "r" * 20
    data = {"claudeAiOauth": {"accessToken": secret_a, "refreshToken": secret_r}}
    try:
        assert ac.write_item(service, "tester", data, run=run)
        assert ac.read_item(service, "tester", run=run) == data
        assert not any(secret_a in " ".join(a) or secret_r in " ".join(a) for a in seen)
    finally:
        subprocess.run(["security", "delete-generic-password", "-s", service, "-a", "tester"],
                       capture_output=True)
    assert ac.read_item(service, "tester") is None


def fake(answer):
    calls = []

    class Answer:
        def read(self):
            return json.dumps(answer).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fetch(req, timeout=15):
        calls.append(req)
        return Answer()
    return fetch, calls


def test_usage_reads_the_two_limits():
    fetch, calls = fake({"five_hour": {"utilization": 21.0, "resets_at": "2026-10-18T14:09:59+00:00"},
                         "seven_day": {"utilization": 6.0, "resets_at": "2026-10-25T06:59:59+00:00"}})
    u = ac.usage("tok", fetch=fetch)
    assert u["session"] == (21.0, dt.datetime(2026, 10, 18, 14, 9, 59, tzinfo=UTC))
    assert u["weekly"][0] == 6.0
    assert calls[0].get_header("Authorization") == "Bearer tok"
    assert calls[0].get_header("User-agent") == ac.USER_AGENT


def test_usage_reads_every_row_and_an_absent_limit_as_no_limit():
    # the shape the endpoint answers with: the old keys, a null for a limit the account has no window
    # of, and a limits list with the account-wide weekly row and a weekly row scoped to one model
    reset = "2026-11-05T12:59:59+00:00"
    fetch, _ = fake({"five_hour": None, "seven_day": {"utilization": 97.0, "resets_at": reset},
                     "seven_day_opus": None,
                     "limits": [{"kind": "weekly_all", "group": "weekly", "percent": 97, "resets_at": reset,
                                 "scope": None, "is_active": True},
                                {"kind": "weekly_scoped", "group": "weekly", "percent": 55, "resets_at": reset,
                                 "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}},
                                {"kind": "weekly_scoped", "group": "weekly", "percent": 3, "resets_at": reset,
                                 "scope": {"model": None, "surface": "cowork"}},
                                {"kind": "monthly_thing", "percent": 9, "resets_at": None},
                                {"kind": "five_hour", "percent": None}]})
    u = ac.usage("tok", fetch=fetch)
    when = dt.datetime(2026, 11, 5, 12, 59, 59, tzinfo=UTC)
    assert u["session"] == (None, None), "no 5-hour row is no 5-hour limit, not a failed read and not 0%"
    assert u["weekly"] == (97.0, when)
    assert u["weekly/fable"] == (55.0, when) and u["weekly/cowork"] == (3.0, when)
    assert u["monthly/monthly_thing"] == (9.0, None), "a kind the module does not know is still read, under its own name"
    assert list(u) == ["session", "weekly", "weekly/fable", "weekly/cowork", "monthly/monthly_thing"]
    assert ac.limit_name({"kind": "weekly_all"}) == "weekly" and ac.limit_name({"kind": "five_hour"}) == "session"
    assert ac.limit_name({"kind": "weekly_scoped", "group": "weekly", "scope": {"model": {"display_name": "Opus 4"}}}) == "weekly/opus-4"
    assert ac.limits_in({}) == {"session": (None, None), "weekly": (None, None)}


def test_an_absent_limit_binds_nothing():
    none = {"session": (None, None), "weekly": (19.0, NOW + 100 * H), "weekly/fable": (14.0, NOW + 100 * H)}
    assert ac.usable_at(none, NOW) == NOW
    assert ac.usable_at({"session": (None, None), "weekly": (None, None)}, NOW) == NOW
    assert ac.usable_at({}, NOW) is None
    # an account with no session limit is switched to, and described by what binds it
    north = {"session": (None, None), "weekly": (90.5, NOW + 72 * H), "weekly/fable": (55.0, NOW + 72 * H)}
    d = ac.decide("north", {"north": north, "south": none}, NOW, limits={"north": {"weekly": 90.0}})
    assert (d.action, d.account) == ("switch", "south") and "weekly limit" in d.reason
    assert "19% weekly" in d.reason and "session" not in d.reason and "fable" not in d.reason
    assert ac.decide("south", {"north": north, "south": none}, NOW).action == "stay"
    assert ac.choose("south", {"north": north, "south": none}, NOW) is None


def test_a_row_scoped_to_one_model_moves_and_pauses_nothing():
    # a model row at 100% limits that model. Work on other models goes on, so nothing moves.
    full = {"session": (None, None), "weekly": (40.0, NOW + 72 * H), "weekly/fable": (100.0, NOW + 72 * H)}
    room = {"session": (None, None), "weekly": (20.0, NOW + 100 * H), "weekly/fable": (100.0, NOW + 100 * H)}
    assert ac.usable_at(full, NOW) == NOW and ac.usable_at(full, NOW, stops={"weekly": 90.0}) == NOW
    d = ac.decide("north", {"north": full, "south": room}, NOW, limits={"north": {"weekly": 90.0}})
    assert d.action == "stay", "in use with a full model row, the account stays"
    # and a full model row takes no room away from a target
    spent = {"session": (None, None), "weekly": (99.0, NOW + 72 * H)}
    d = ac.decide("north", {"north": spent, "south": room}, NOW)
    assert (d.action, d.account) == ("switch", "south")
    assert ac.choose("north", {"north": full, "south": room}, NOW) is None
    assert ac.scoped_rows(full) == {"weekly/fable": (100.0, NOW + 72 * H)}
    assert ac.scoped_rows({"session": (None, None), "weekly": (1.0, None)}) == {} and ac.scoped_rows(None) == {}
    assert ac.wide_rows(full) == {"weekly": full["weekly"]}, "a model row and a limit not reported are left out"
    assert ac.wide_rows(None) == {} and ac.wide_rows({"session": (None, None)}) == {}


def test_profile_names_the_account():
    fetch, _ = fake({"account": {"email": "a@example.org", "uuid": "u1"}, "organization": {"uuid": "o1"}})
    assert ac.profile("tok", fetch=fetch) == {"email": "a@example.org", "uuid": "u1", "org": "o1"}


def test_renew_keeps_the_rest_and_dates_the_new_token():
    fetch, calls = fake({"access_token": "new-a", "refresh_token": "new-r", "expires_in": 28800})
    old = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 0,
                             "scopes": ["user:inference", "user:profile"], "subscriptionType": "max"},
           "mcpOAuth": {}}
    new = ac.renew(old, fetch=fetch, now=NOW)
    o = new["claudeAiOauth"]
    assert (o["accessToken"], o["refreshToken"], o["subscriptionType"]) == ("new-a", "new-r", "max")
    assert o["expiresAt"] == int((NOW.timestamp() + 28800) * 1000)
    assert new["mcpOAuth"] == {}
    body = json.loads(calls[0].data)
    assert body == {"grant_type": "refresh_token", "refresh_token": "r", "client_id": ac.CLIENT_ID,
                    "scope": "user:inference user:profile"}
    assert ac.expired(old, NOW) and not ac.expired(new, NOW)
    # Cloudflare refuses Python-urllib's own user agent at the token endpoint (403, error code 1010)
    assert calls[0].get_header("User-agent") == ac.USER_AGENT and "urllib" not in ac.USER_AGENT


def _login(**o):
    return {"claudeAiOauth": {"accessToken": "secret-access", "refreshToken": "secret-refresh", **o}}


def test_refresh_ends_reads_the_refresh_tokens_own_end():
    ends = NOW + 3 * 24 * H
    assert ac.refresh_ends(_login(refreshTokenExpiresAt=int(ends.timestamp() * 1000))) == ends
    # a login that does not say, or says it in a shape that is no time, gives no time
    for bad in (None, 0, -5, "1795000000000", True, [], {}, 1e20, float("inf"), float("nan")):
        assert ac.refresh_ends(_login(refreshTokenExpiresAt=bad)) is None, bad
    # and a corrupt number never stops a read of the whole login
    assert ac.describe(_login(expiresAt=1e20, refreshTokenExpiresAt=float("inf")), NOW) == {
        "login": True, "access_ends": None, "refresh_ends": None, "renewable": None}
    assert ac.refresh_ends(_login()) is None
    assert ac.refresh_ends({}) is None and ac.refresh_ends(None) is None


def test_renewable_needs_a_refresh_token_whose_end_has_not_passed():
    ms = lambda at: int(at.timestamp() * 1000)   # noqa: E731
    assert ac.renewable(_login(refreshTokenExpiresAt=ms(NOW + H)), NOW) is True
    assert ac.renewable(_login(refreshTokenExpiresAt=ms(NOW - H)), NOW) is False
    assert ac.renewable(_login(refreshTokenExpiresAt=ms(NOW)), NOW) is False
    # one that holds a refresh token but does not say when it ends cannot be told, never True
    assert ac.renewable(_login(), NOW) is None
    assert ac.renewable({"claudeAiOauth": {"accessToken": "a"}}, NOW) is False
    assert ac.renewable(None, NOW) is False
    # the access token's own end says nothing about it: a lapsed access token is renewed
    assert ac.renewable(_login(expiresAt=ms(NOW - H), refreshTokenExpiresAt=ms(NOW + H)), NOW) is True


def test_describe_never_carries_a_token():
    ms = lambda at: int(at.timestamp() * 1000)   # noqa: E731
    login = _login(expiresAt=ms(NOW + 8 * H), refreshTokenExpiresAt=ms(NOW + 30 * 24 * H), scopes=["user:inference"])
    d = ac.describe(login, NOW)
    assert d == {"login": True, "access_ends": (NOW + 8 * H).isoformat(),
                 "refresh_ends": (NOW + 30 * 24 * H).isoformat(), "renewable": True}
    assert "secret" not in json.dumps(d)
    assert ac.describe(None, NOW) == {"login": False, "access_ends": None, "refresh_ends": None, "renewable": False}
    assert ac.describe(_login(), NOW)["renewable"] is None


def test_usable_at():
    assert ac.usable_at({"session": (50.0, NOW + H), "weekly": (10.0, NOW + 100 * H)}, NOW) == NOW
    assert ac.usable_at({"session": (98.0, NOW + 2 * H), "weekly": (10.0, NOW + 100 * H)}, NOW) == NOW + 2 * H
    assert ac.usable_at({"session": (99.0, NOW + 2 * H), "weekly": (100.0, NOW + 100 * H)}, NOW) == NOW + 100 * H
    assert ac.usable_at(None, NOW) is None


def test_choose_switches_only_to_an_account_usable_sooner():
    weekly_gone = {"session": (0.0, NOW + H), "weekly": (100.0, NOW + 72 * H)}
    session_full = {"session": (98.5, NOW + 2 * H), "weekly": (40.0, NOW + 100 * H)}
    assert ac.choose("north", {"north": session_full, "south": weekly_gone}, NOW) is None
    weekly_soon = {"session": (0.0, NOW + H), "weekly": (100.0, NOW + H)}
    assert ac.choose("north", {"north": session_full, "south": weekly_soon}, NOW) is None
    assert ac.choose("north", {"north": session_full, "south": weekly_soon}, NOW + H) == "south"
    # decide, the newer rule, waits out a session block that ends within the hour instead
    assert ac.decide("north", {"north": session_full, "south": weekly_soon}, NOW + H).action == "pause"


def test_choose_on_the_error_before_the_threshold_and_never_on_unknown():
    fine = {"session": (60.0, NOW + 3 * H), "weekly": (40.0, NOW + 100 * H)}
    assert ac.choose("a", {"a": fine, "b": fine}, NOW, hit=True) == "b"
    assert ac.choose("a", {"a": fine, "b": fine}, NOW) is None
    assert ac.choose("a", {"a": fine, "b": None}, NOW, hit=True) is None
    assert ac.choose("a", {"a": None, "b": fine}, NOW) is None


def test_limit_hit(tmp_path):
    t = tmp_path / "c.jsonl"
    rec = {"type": "assistant", "isApiErrorMessage": True, "timestamp": "2026-10-18T10:00:00Z",
           "message": {"content": [{"type": "text", "text": "You've hit your session limit · resets 2:50pm"}]}}
    t.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n" + json.dumps(rec) + "\n")
    assert ac.limit_hit(t)["kind"] == "session"
    rec["message"]["content"][0]["text"] = "You've hit your limit · resets 6pm"
    t.write_text(json.dumps(rec) + "\n")
    assert ac.limit_hit(t)["kind"] == "limit"
    t.write_text(t.read_text() + json.dumps({"type": "user", "message": {"content": "go on"}}) + "\n")
    assert ac.limit_hit(t) is None
    assert ac.limit_hit(tmp_path / "missing.jsonl") is None


@pytest.mark.parametrize("words, quota, kind", [
    # the record names the limit, whatever the sentence calls it
    ("You've hit your 5-hour limit · resets 2:50pm", {"status": "rejected", "rateLimitType": "five_hour"}, "session"),
    ("You've hit your monthly spend limit", {"status": "rejected", "rateLimitType": "seven_day"}, "weekly"),
    ("A sentence nobody has seen yet", {"status": "rejected", "rateLimitType": "seven_day"}, "weekly"),
    # the fields win over the words when they differ
    ("You've hit your weekly limit", {"status": "rejected", "rateLimitType": "five_hour"}, "session"),
    # an older record has the sentence alone, and an unknown limit is left to it
    ("You've hit your weekly limit · resets Dec 10", None, "weekly"),
    ("You've hit your Weekly limit", {}, "weekly"),
    ("You've hit your limit", {"status": "rejected", "rateLimitType": "seven_day_other"}, "limit"),
    ("You've hit your Fable limit", {"status": "rejected", "rateLimitType": "seven_day_other"}, None),
    # an error that is no stop of the account
    ("API Error: Server is temporarily limiting requests (not your usage limit)", None, None),
    ("API Error: 529 Overloaded", {"status": "allowed", "rateLimitType": "five_hour"}, None),
    ("API Error: 529 Overloaded", "not a block", None),
    # a field of another shape is left to the sentence, and never an error
    ("You've hit your weekly limit", {"status": "rejected", "rateLimitType": ["five_hour"]}, "weekly"),
    ("You've hit your weekly limit", {"status": "rejected", "rateLimitType": {"name": "five_hour"}}, "weekly"),
])
def test_a_stop_is_read_from_its_fields_before_its_words(tmp_path, words, quota, kind):
    rec = {"type": "assistant", "isApiErrorMessage": True, "timestamp": "2026-10-18T10:00:00Z", "error": "rate_limit",
           "message": {"content": [{"type": "text", "text": words}]}}
    if quota is not None:
        rec["quotaLimits"] = quota
    t = tmp_path / "c.jsonl"
    t.write_text(json.dumps(rec) + "\n")
    hit = ac.limit_hit(t)
    assert (hit and hit["kind"]) == kind
    assert hit is None or (hit["text"], hit["at"]) == (words, "2026-10-18T10:00:00Z")


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS keychain")
def test_a_login_as_long_as_a_real_one_is_saved_whole_and_a_longer_one_is_refused():
    service = "claude-ops-test-accounts-long"
    data = {"claudeAiOauth": {"accessToken": "x" * 150, "refreshToken": "y" * 150, "scopes": ['a"b', "c\\d"]},
            "mcpOAuth": {f"server{i}": {"accessToken": "t" * 40, "url": "https://e.example/p?q=1&r=2"}
                         for i in range(18)}}
    assert len(json.dumps(data)) > 2000
    try:
        assert ac.write_item(service, "tester", data)
        assert ac.read_item(service, "tester") == data
        too_long = {"blob": "z" * ac.STDIN_LIMIT}
        with pytest.raises(ValueError):
            ac.write_item(service, "tester", too_long)
        assert ac.read_item(service, "tester") == data      # the refused write changed nothing
    finally:
        subprocess.run(["security", "delete-generic-password", "-s", service, "-a", "tester"],
                       capture_output=True)


def test_login_for_finds_the_saved_login_of_an_account():
    import subprocess
    logins = {"live": {"claudeAiOauth": {"accessToken": "t-live"}},
              "saved-b": {"claudeAiOauth": {"accessToken": "t-b"}},
              "stale": {"claudeAiOauth": {"accessToken": "t-old"}}}

    def run(argv, **kw):
        login = logins.get(argv[argv.index("-s") + 1])
        return subprocess.CompletedProcess(argv, 0 if login else 44, json.dumps(login) if login else "", "")

    uuids = {"t-live": "uuid-a", "t-b": "uuid-b"}

    class Answer:
        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps(self.body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fetch(req, timeout=15):
        token = req.get_header("Authorization").split()[-1]
        if token not in uuids:
            raise OSError("401")
        return Answer({"account": {"email": "x@example.org", "uuid": uuids[token]}, "organization": {}})

    items = [("missing", "u"), ("stale", "u"), ("live", "u"), ("saved-b", "u")]
    assert ac.login_for("uuid-b", items, run=run, fetch=fetch) == logins["saved-b"]
    assert ac.login_for("uuid-a", items, run=run, fetch=fetch) == logins["live"]
    assert ac.login_for("uuid-z", items, run=run, fetch=fetch) is None


def test_read_item_tells_a_missing_item_from_a_keychain_that_did_not_answer():
    def missing(argv, **kw):
        return subprocess.CompletedProcess(argv, ac.NOT_FOUND, "", "The specified item could not be found in the keychain.")

    def locked(argv, **kw):
        return subprocess.CompletedProcess(argv, 36, "", "User interaction is not allowed.")
    assert ac.read_item("svc", "tester", run=missing) is None
    assert ac.read_item("svc", "tester", run=missing, strict=True) is None
    assert ac.read_item("svc", "tester", run=locked) is None
    with pytest.raises(ac.Unreadable):
        ac.read_item("svc", "tester", run=locked, strict=True)


# --- the account named in a Claude Code config file ------------------------------------------

BLOCK_A = {"accountUuid": "a-1", "emailAddress": "a@example.org", "organizationUuid": "o-1",
           "displayName": "A", "profileFetchedAt": 1}
BLOCK_B = {"accountUuid": "b-2", "emailAddress": "b@example.org", "organizationUuid": "o-2"}


def config_file(tmp_path, block=BLOCK_A, extra=None, newline=True):
    f = tmp_path / "claude.json"
    data = {"numStartups": 5, "mcpServers": {"x": {"command": "x"}}, **(extra or {})}
    if block is not None:
        data["oauthAccount"] = block
    f.write_text(json.dumps(data, indent=2) + ("\n" if newline else ""))
    return f


def test_read_account_is_the_block_or_none(tmp_path):
    f = config_file(tmp_path)
    assert ac.read_account(f) == BLOCK_A
    assert ac.read_account(f) is not ac.read_account(f)              # a copy each time
    assert ac.read_account(config_file(tmp_path, block=None)) is None
    assert ac.read_account(tmp_path / "missing.json") is None
    (tmp_path / "bad.json").write_text("{not json")
    assert ac.read_account(tmp_path / "bad.json") is None
    (tmp_path / "list.json").write_text("[1, 2]")
    assert ac.read_account(tmp_path / "list.json") is None
    assert ac.account_email(BLOCK_A) == "a@example.org" and ac.account_email(None) is None


def test_account_block_from_a_profile():
    p = {"email": "b@example.org", "uuid": "b-2", "org": "o-2"}
    assert ac.account_block(p) == BLOCK_B
    assert ac.account_block({}) == {"accountUuid": None, "emailAddress": None, "organizationUuid": None}


def test_write_account_replaces_only_the_block_and_keeps_the_rest(tmp_path):
    f = config_file(tmp_path, extra={"projects": {"/path/to": {"allowed": True}}})
    os.chmod(f, 0o600)
    before = json.loads(f.read_text())
    backup = tmp_path / "claude.json.backup"
    out = ac.write_account(f, BLOCK_B, backup=backup)
    assert out["changed"] is True and out["backup"] == str(backup)
    after = json.loads(f.read_text())
    assert after["oauthAccount"] == BLOCK_B
    assert {k: v for k, v in after.items() if k != "oauthAccount"} == \
           {k: v for k, v in before.items() if k != "oauthAccount"}
    assert json.loads(backup.read_text()) == before                     # the copy is the file as it was
    assert (f.stat().st_mode & 0o777) == 0o600                          # the mode survives the rename
    assert f.read_text().endswith("}\n")                                # and so does the final newline
    assert ac.read_account(f) == BLOCK_B
    assert out["mtime_ns"] == f.stat().st_mtime_ns
    assert ac.changed_since(f, out["mtime_ns"]) is False
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_write_account_writes_nothing_when_the_block_is_already_there(tmp_path):
    f = config_file(tmp_path, newline=False)
    stat = f.stat()
    backup = tmp_path / "claude.json.backup"
    out = ac.write_account(f, dict(BLOCK_A), backup=backup)
    assert out == {"changed": False, "backup": None, "mtime_ns": stat.st_mtime_ns}
    assert f.stat().st_mtime_ns == stat.st_mtime_ns and not backup.exists()


def test_write_account_starts_over_when_another_program_wrote_meanwhile(tmp_path, monkeypatch):
    f = config_file(tmp_path)
    real = ac._read_bytes
    calls = []

    def other_writer_between(path):
        calls.append(len(calls))
        if len(calls) == 2:                 # the check before the first rename: Claude Code wrote
            data = json.loads(real(path))
            data["numStartups"] = 6
            data["oauthAccount"] = BLOCK_A
            Path(path).write_text(json.dumps(data, indent=2) + "\n")
        return real(path)

    monkeypatch.setattr(ac, "_read_bytes", other_writer_between)
    out = ac.write_account(f, BLOCK_B)
    after = json.loads(f.read_text())
    assert out["changed"] is True
    assert after["oauthAccount"] == BLOCK_B and after["numStartups"] == 6   # built on what it wrote
    assert len(calls) == 4                                                 # two tries, two reads each


def test_write_account_gives_up_after_its_tries_and_writes_nothing(tmp_path, monkeypatch):
    f = config_file(tmp_path)
    real = ac._read_bytes
    n = {"reads": 0}

    def always_changing(path):
        n["reads"] += 1
        if n["reads"] % 2 == 0:
            data = json.loads(real(path))
            data["numStartups"] = n["reads"]
            Path(path).write_text(json.dumps(data, indent=2) + "\n")
        return real(path)

    monkeypatch.setattr(ac, "_read_bytes", always_changing)
    with pytest.raises(ac.ConfigChanged):
        ac.write_account(f, BLOCK_B, tries=2)
    assert json.loads(f.read_text())["oauthAccount"] == BLOCK_A
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_write_account_refuses_a_file_that_is_not_a_config(tmp_path):
    with pytest.raises(ValueError):
        ac.write_account(tmp_path / "missing.json", BLOCK_B)
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(ValueError):
        ac.write_account(tmp_path / "bad.json", BLOCK_B)
    (tmp_path / "list.json").write_text("[]")
    with pytest.raises(ValueError):
        ac.write_account(tmp_path / "list.json", BLOCK_B)


def test_changed_since_sees_the_next_rewrite(tmp_path):
    f = config_file(tmp_path)
    out = ac.write_account(f, BLOCK_B)
    assert ac.changed_since(f, out["mtime_ns"]) is False
    os.utime(f, ns=(out["mtime_ns"] + 1_000_000, out["mtime_ns"] + 1_000_000))
    assert ac.changed_since(f, out["mtime_ns"]) is True
    assert ac.changed_since(tmp_path / "missing.json", 0) is None


# --- a 429 says how long to wait ------------------------------------------------------------

def refusing(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    calls = []

    def fetch(req, timeout=15):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, code, "refused", headers, None)
    return fetch, calls


def test_a_429_is_rate_limited_with_its_retry_after():
    fetch, calls = refusing(429, "3448")
    with pytest.raises(ac.RateLimited) as got:
        ac.usage("tok", fetch=fetch)
    assert got.value.retry_after_s == 3448 and got.value.url == ac.USAGE_URL
    assert got.value.until(NOW) == NOW + dt.timedelta(seconds=3448)
    assert "429" in str(got.value) and "3448" in str(got.value)
    assert len(calls) == 1                                  # asked once, never again by itself
    with pytest.raises(ac.RateLimited) as got:
        ac.profile("tok", fetch=refusing(429, "60")[0])
    assert got.value.retry_after_s == 60 and got.value.url == ac.PROFILE_URL


def test_a_429_without_retry_after_is_still_rate_limited_but_says_no_time():
    with pytest.raises(ac.RateLimited) as got:
        ac.usage("tok", fetch=refusing(429)[0])
    assert got.value.retry_after_s is None and got.value.until(NOW) is None
    assert "no Retry-After" in str(got.value)


def test_other_http_errors_come_through_as_they_were():
    with pytest.raises(urllib.error.HTTPError) as got:
        ac.usage("tok", fetch=refusing(401)[0])
    assert got.value.code == 401
    with pytest.raises(urllib.error.HTTPError):
        ac.profile("tok", fetch=refusing(500, "10")[0])


# --- a refresh token the endpoint no longer accepts ------------------------------------------

def answering(code, body: bytes):
    """A fetch that refuses with `code` and `body` as the error answer."""
    import io
    calls = []

    def fetch(req, timeout=15):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, code, "Bad Request", Message(), io.BytesIO(body))
    return fetch, calls


SAVED = {"claudeAiOauth": {"accessToken": "at-0123456789", "refreshToken": "rt-9876543210", "expiresAt": 0,
                           "scopes": ["user:inference"]}}


def test_renew_says_the_login_expired_when_the_grant_is_refused():
    fetch, calls = answering(400, b'{"error": "invalid_grant", "error_description": "Refresh token expired"}')
    with pytest.raises(ac.LoginExpired) as got:
        ac.renew(SAVED, fetch=fetch, now=NOW)
    assert got.value.detail == "Refresh token expired"
    assert "Refresh token expired" in str(got.value) and "new sign-in" in str(got.value)
    assert isinstance(got.value.__cause__, urllib.error.HTTPError) and got.value.__cause__.code == 400
    assert len(calls) == 1                                  # asked once, never again by itself
    first = str(got.value)
    # a revoked or reused token is the same refusal, with or without words
    with pytest.raises(ac.LoginExpired) as got:
        ac.renew(SAVED, fetch=answering(400, b'{"error": "invalid_grant"}')[0], now=NOW)
    assert got.value.detail == ""
    # nothing secret reaches the message, which a caller writes to a log
    for said in (first, str(got.value)):
        assert "rt-9876543210" not in said and "at-0123456789" not in said


def test_renew_keeps_any_other_refusal_as_it_was():
    # a malformed request, a blocked client or an outage may pass on a later try
    for code, body in ((400, b'{"error": "invalid_request"}'), (400, b"not json"), (400, b""),
                       (403, b'{"error": "invalid_grant"}'), (500, b"")):
        with pytest.raises(urllib.error.HTTPError) as got:
            ac.renew(SAVED, fetch=answering(code, body)[0], now=NOW)
        assert not isinstance(got.value, ac.LoginExpired) and got.value.code == code, (code, body)
        assert got.value.read() == body, (code, body)      # its caller can still read what the endpoint said
    with pytest.raises(urllib.error.HTTPError) as got:
        ac.renew(SAVED, fetch=refusing(400)[0], now=NOW)    # an error answer with no body at all
    assert got.value.code == 400


def test_renew_raises_a_refusal_it_read_with_its_address_reason_and_headers():
    import io
    headers = Message()
    headers["Retry-After"] = "30"

    def fetch(req, timeout=15):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", headers,
                                     io.BytesIO(b'{"error": "invalid_client"}'))
    with pytest.raises(urllib.error.HTTPError) as got:
        ac.renew(SAVED, fetch=fetch, now=NOW)
    e = got.value
    assert (e.code, e.reason, e.url, e.headers.get("Retry-After")) == (401, "Unauthorized", ac.TOKEN_URL, "30")
    assert e.read() == b'{"error": "invalid_client"}'
    assert e.__traceback__ is not None and "rt-9876543210" not in str(e)


def test_retry_after_reads_seconds_or_an_http_date():
    assert ac.retry_after_seconds("120") == 120
    assert ac.retry_after_seconds(" 7 ") == 7
    assert ac.retry_after_seconds("Sun, 18 Oct 2026 12:30:00 GMT", now=NOW) == 1800
    assert ac.retry_after_seconds("Sun, 18 Oct 2026 11:00:00 GMT", now=NOW) == 0     # a date in the past
    assert ac.retry_after_seconds(None) is None and ac.retry_after_seconds("") is None
    assert ac.retry_after_seconds("soon") is None


def test_decide_waits_out_a_short_session_block_instead_of_spending_the_other_weekly():
    # the readings of one afternoon: in use at 98% of its session limit, 43 minutes from its reset,
    # with weekly room; the other at 6% session and 97% weekly, which a switch would spend for days
    north = {"session": (98.0, NOW + dt.timedelta(minutes=43)), "weekly": (48.0, NOW + 60 * H)}
    south = {"session": (6.0, NOW + 4 * H), "weekly": (97.0, NOW + 70 * H)}
    d = ac.decide("north", {"north": north, "south": south}, NOW)
    assert (d.action, d.account, d.until) == ("pause", "north", NOW + dt.timedelta(minutes=43))
    assert "within the hour" in d.reason
    assert ac.choose("north", {"north": north, "south": south}, NOW) == "south"   # choose keeps the old rule


def test_decide_switches_to_room_and_prefers_the_most_weekly_room():
    north = {"session": (98.0, NOW + 3 * H), "weekly": (48.0, NOW + 60 * H)}
    south = {"session": (6.0, NOW + 4 * H), "weekly": (40.0, NOW + 70 * H)}
    east = {"session": (10.0, NOW + 4 * H), "weekly": (20.0, NOW + 70 * H)}
    near = {"session": (6.0, NOW + 4 * H), "weekly": (92.0, NOW + 70 * H)}
    d = ac.decide("north", {"north": north, "south": south, "east": east}, NOW)
    assert (d.action, d.account) == ("switch", "east") and "has room" in d.reason
    assert ac.decide("north", {"north": north, "near": near, "south": south}, NOW).account == "south"
    assert ac.choose("north", {"north": north, "south": south}, NOW) == "south"


def test_a_reason_names_the_hour_of_this_machine(monkeypatch):
    """The usage API answers in UTC, and the person who reads the reason looks at their own clock."""
    full = {"session": (30.0, NOW + 3 * H), "weekly": (99.0, NOW + 20 * H)}      # it resets at 08:00 UTC
    try:
        for zone, hour in (("UTC", "08:00"), ("Asia/Tokyo", "17:00"), ("America/New_York", "04:00")):
            monkeypatch.setenv("TZ", zone)
            time.tzset()
            d = ac.decide("north", {"north": full}, NOW)
            assert (d.action, d.until) == ("pause", NOW + 20 * H) and d.reason.endswith(f"at {hour}"), (zone, d.reason)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_decide_waits_for_the_soonest_weekly_reset_when_every_account_is_near_it():
    north = {"session": (30.0, NOW + 3 * H), "weekly": (98.0, NOW + 72 * H)}
    south = {"session": (6.0, NOW + 4 * H), "weekly": (96.0, NOW + 20 * H)}
    d = ac.decide("north", {"north": north, "south": south}, NOW)
    assert (d.action, d.account, d.until) == ("pause", "south", NOW + 20 * H)
    assert "to switch to then" in d.reason
    # and when the account in use resets first, the wait is on it
    south_late = {"session": (6.0, NOW + 4 * H), "weekly": (96.0, NOW + 90 * H)}
    d = ac.decide("north", {"north": north, "south": south_late}, NOW)
    assert (d.action, d.account, d.until) == ("pause", "north", NOW + 72 * H)


def test_decide_on_a_limit_hit_and_on_unknown_usage():
    fine = {"session": (60.0, NOW + 3 * H), "weekly": (40.0, NOW + 100 * H)}
    assert ac.decide("a", {"a": fine, "b": fine}, NOW).action == "stay"
    # the limit was hit before a reading showed it: a session block three hours from its reset
    # is left for the other account, one that ends within the hour is waited out
    assert ac.decide("a", {"a": fine, "b": fine}, NOW, hit="session").account == "b"
    soon = {"session": (60.0, NOW + dt.timedelta(minutes=30)), "weekly": (40.0, NOW + 100 * H)}
    hit = ac.decide("a", {"a": soon, "b": fine}, NOW, hit="session")
    assert (hit.action, hit.until) == ("pause", NOW + dt.timedelta(minutes=30))
    assert ac.decide("a", {"a": fine, "b": fine}, NOW, hit="weekly").account == "b"
    assert ac.decide("a", {"a": None, "b": fine}, NOW).action == "stay"
    assert ac.decide("a", {"a": fine, "b": None}, NOW, hit="weekly").action == "pause"   # unknown is never chosen


def test_decide_takes_a_target_whose_session_limit_is_merely_usable():
    # the weekly floor is the rule; a target's session limit resets within hours either way, so one at
    # 90% of it with weekly room is still a switch when the account in use is blocked for hours
    north = {"session": (99.0, NOW + 4 * H), "weekly": (85.0, NOW + 100 * H)}
    south = {"session": (90.0, NOW + 3 * H), "weekly": (40.0, NOW + 100 * H)}
    d = ac.decide("north", {"north": north, "south": south}, NOW)
    assert (d.action, d.account) == ("switch", "south")
    spent = {"session": (98.5, NOW + 3 * H), "weekly": (40.0, NOW + 100 * H)}
    assert ac.decide("north", {"north": north, "south": spent}, NOW).action == "pause"


def test_usable_at_with_a_share_of_its_own_per_limit():
    # an account that must last the week stops at 90% of its weekly limit while its session limit
    # keeps the threshold
    u = {"session": (30.0, NOW + 3 * H), "weekly": (90.5, NOW + 72 * H)}
    assert ac.usable_at(u, NOW) == NOW
    assert ac.usable_at(u, NOW, stops={"weekly": 90.0}) == NOW + 72 * H
    assert ac.usable_at(u, NOW, stops={"session": 20.0}) == NOW + 3 * H
    assert ac.stop_for({"north": {"weekly": 90.0}}, "north", "weekly") == 90.0
    assert ac.stop_for({"north": {"weekly": 90.0}}, "north", "session") == ac.THRESHOLD
    assert ac.stop_for(None, "south", "weekly") == ac.THRESHOLD


def test_decide_stops_an_account_at_its_own_share():
    # north must last the week: it is spent at 90% of its weekly limit, south keeps the threshold
    limits = {"north": {"weekly": 90.0}}
    north = {"session": (30.0, NOW + 3 * H), "weekly": (90.5, NOW + 72 * H)}
    south = {"session": (6.0, NOW + 4 * H), "weekly": (40.0, NOW + 70 * H)}
    d = ac.decide("north", {"north": north, "south": south}, NOW, limits=limits)
    assert (d.action, d.account) == ("switch", "south") and "weekly limit" in d.reason
    assert ac.decide("north", {"north": north, "south": south}, NOW).action == "stay"
    # with south full, every chat waits for the earliest reset
    full = {"session": (6.0, NOW + 4 * H), "weekly": (98.0, NOW + 20 * H)}
    d = ac.decide("north", {"north": north, "south": full}, NOW, limits=limits)
    assert (d.action, d.account, d.until) == ("pause", "south", NOW + 20 * H)
    # south runs to the threshold as before
    south95 = {"session": (6.0, NOW + 4 * H), "weekly": (95.0, NOW + 20 * H)}
    assert ac.decide("south", {"north": north, "south": south95}, NOW, limits=limits).action == "stay"
    # and an account's own share bounds its room too: with its session limit stopped at 50%, north
    # at 60% of it is not switched to
    blocked = {"session": (98.0, NOW + 4 * H), "weekly": (50.0, NOW + 20 * H)}
    north60 = {"session": (60.0, NOW + 3 * H), "weekly": (40.0, NOW + 72 * H)}
    assert ac.decide("south", {"north": north60, "south": blocked}, NOW).account == "north"
    d = ac.decide("south", {"north": north60, "south": blocked}, NOW, limits={"north": {"session": 50.0}})
    assert (d.action, d.account, d.until) == ("pause", "north", NOW + 3 * H)


def test_decide_counts_the_reset_of_an_account_it_may_not_switch_to_yet():
    # the chats were moved off "east" when it refused them; both accounts are now at their weekly limit,
    # and east resets two days before the account in use. Left out of the usage, east's reset is lost and
    # the pause names north's; named in not_yet, the pause ends at east's reset, and it is not switched to
    north = {"session": (30.0, NOW + 3 * H), "weekly": (100.0, NOW + 100 * H)}
    east = {"session": (0.0, NOW + 3 * H), "weekly": (100.0, NOW + 45 * H)}
    lost = ac.decide("north", {"north": north, "east": None}, NOW)
    assert (lost.action, lost.account, lost.until) == ("pause", "north", NOW + 100 * H)
    d = ac.decide("north", {"north": north, "east": east}, NOW, not_yet=["east"])
    assert (d.action, d.account, d.until) == ("pause", "east", NOW + 45 * H)


def test_decide_never_switches_to_a_not_yet_account_that_reads_as_room():
    # it refused the chats while it read under its limits, so it waits for its next reset, and an account
    # with real room is still the one switched to
    north = {"session": (99.0, NOW + 4 * H), "weekly": (99.0, NOW + 100 * H)}
    east = {"session": (20.0, NOW + 3 * H), "weekly": (40.0, NOW + 60 * H)}
    d = ac.decide("north", {"north": north, "east": east}, NOW, not_yet=["east"])
    assert (d.action, d.account, d.until) == ("pause", "east", NOW + 3 * H)
    south = {"session": (10.0, NOW + 4 * H), "weekly": (50.0, NOW + 70 * H)}
    d = ac.decide("north", {"north": north, "east": east, "south": south}, NOW, not_yet=["east"])
    assert (d.action, d.account) == ("switch", "south")
    # with no reset ahead known for it, it gives the wait nothing, and the account in use is waited for
    blank = {"session": (20.0, None), "weekly": (40.0, None)}
    d = ac.decide("north", {"north": north, "east": blank}, NOW, not_yet=["east"])
    assert (d.action, d.account, d.until) == ("pause", "north", NOW + 100 * H)
    # a name not in the usage changes nothing
    assert ac.decide("north", {"north": north, "south": south}, NOW, not_yet=["nobody"]).account == "south"


HOLDS = {"north": ac.HOLD, "south": ac.HOLD}
FRESH = {"session": (0.0, NOW + 5 * H), "weekly": (0.0, NOW + 168 * H)}


def test_decide_leaves_a_held_account_at_its_share_and_not_a_point_before():
    under = {"session": (20.0, NOW + 3 * H), "weekly": (79.9, NOW + 60 * H)}
    at = {"session": (20.0, NOW + 3 * H), "weekly": (80.0, NOW + 60 * H)}
    assert ac.decide("north", {"north": under, "south": FRESH}, NOW, holds=HOLDS).action == "stay"
    d = ac.decide("north", {"north": at, "south": FRESH}, NOW, holds=HOLDS)
    assert (d.action, d.account) == ("switch", "south")
    assert "held at 80% of its weekly limit" in d.reason and "south has room" in d.reason
    # without holds the same readings stay, as they did before holds existed
    assert ac.decide("north", {"north": at, "south": FRESH}, NOW).action == "stay"
    # an account not named in holds is never held
    assert ac.decide("north", {"north": at, "south": FRESH}, NOW, holds={"south": ac.HOLD}).action == "stay"
    # a weekly reset that has passed empties the account in use, so it is not held any more
    passed = {"session": (20.0, NOW + 3 * H), "weekly": (85.0, NOW - H)}
    assert ac.decide("north", {"north": passed, "south": FRESH}, NOW, holds=HOLDS).action == "stay"


def test_decide_never_moves_a_held_account_to_one_at_its_own_share():
    north = {"session": (20.0, NOW + 3 * H), "weekly": (85.0, NOW + 60 * H)}
    south_at = {"session": (5.0, NOW + 3 * H), "weekly": (80.0, NOW + 70 * H)}
    south_under = {"session": (5.0, NOW + 3 * H), "weekly": (79.9, NOW + 70 * H)}
    d = ac.decide("north", {"north": north, "south": south_at}, NOW, holds=HOLDS)
    assert d.action == "stay" and "no other account is under its own share" in d.reason
    assert ac.decide("north", {"north": north, "south": south_under}, NOW, holds=HOLDS).account == "south"
    # two held accounts: neither moves to the other, so the sessions never swing back and forth
    south_held = {"session": (5.0, NOW + 3 * H), "weekly": (88.0, NOW + 70 * H)}
    assert ac.decide("north", {"north": north, "south": south_held}, NOW, holds=HOLDS).action == "stay"
    assert ac.decide("south", {"north": north, "south": south_held}, NOW, holds=HOLDS).action == "stay"
    # a target held from a share above the floor still has to be under the floor
    near_floor = {"session": (5.0, NOW + 3 * H), "weekly": (90.0, NOW + 70 * H)}
    high = {"north": ac.HOLD, "south": 95.0}
    assert ac.decide("north", {"north": north, "south": near_floor}, NOW, holds=high).action == "stay"
    # the most weekly room first, as for a switch at the stop
    east = {"session": (30.0, NOW + 3 * H), "weekly": (10.0, NOW + 70 * H)}
    d = ac.decide("north", {"north": north, "south": south_under, "east": east}, NOW, holds={**HOLDS, "east": ac.HOLD})
    assert (d.action, d.account) == ("switch", "east")


def test_decide_takes_no_held_switch_to_an_unknown_blocked_or_not_yet_account():
    north = {"session": (20.0, NOW + 3 * H), "weekly": (85.0, NOW + 60 * H)}
    assert ac.decide("north", {"north": north, "south": None}, NOW, holds=HOLDS).action == "stay"
    session_full = {"session": (98.0, NOW + 3 * H), "weekly": (10.0, NOW + 70 * H)}
    assert ac.decide("north", {"north": north, "south": session_full}, NOW, holds=HOLDS).action == "stay"
    session_usable = {"session": (97.9, NOW + 3 * H), "weekly": (10.0, NOW + 70 * H)}
    assert ac.decide("north", {"north": north, "south": session_usable}, NOW, holds=HOLDS).account == "south"
    d = ac.decide("north", {"north": north, "south": FRESH}, NOW, holds=HOLDS, not_yet=["south"])
    assert d.action == "stay"


def test_decide_at_the_stop_works_as_before_when_holds_are_given():
    # the account in use is spent at its stop: a target under the floor is taken as before, even one
    # at or above its own hold, since the alternative is to pause every session
    spent = {"session": (20.0, NOW + 3 * H), "weekly": (98.0, NOW + 60 * H)}
    south = {"session": (5.0, NOW + 3 * H), "weekly": (85.0, NOW + 70 * H)}
    with_holds = ac.decide("north", {"north": spent, "south": south}, NOW, holds=HOLDS)
    without = ac.decide("north", {"north": spent, "south": south}, NOW)
    assert (with_holds.action, with_holds.account) == (without.action, without.account) == ("switch", "south")


def test_decide_replays_an_afternoon_held_on_one_account_after_the_other_reset():
    # The account in use read 96% of its weekly limit, under its stop of 98%, while every session on it
    # was being held back; the other account had just reset and read 0%, with a weekly stop of its own
    # at 90%. The stop rule alone kept the sessions on the first account.
    first = {"session": (40.0, NOW + 2 * H), "weekly": (96.0, NOW + 66 * H)}
    second = {"session": (None, None), "weekly": (0.0, NOW + 168 * H)}
    usages, limits = {"first": first, "second": second}, {"second": {"weekly": 90.0}}
    assert ac.decide("first", usages, NOW, limits=limits).action == "stay"
    held = {"first": ac.HOLD, "second": ac.HOLD}
    d = ac.decide("first", usages, NOW, limits=limits, holds=held)
    assert (d.action, d.account) == ("switch", "second")
    # and on the next reading, from the second account, nothing moves the sessions back
    after = {"first": first, "second": {"session": (2.0, NOW + 5 * H), "weekly": (1.0, NOW + 168 * H)}}
    assert ac.decide("second", after, NOW, limits=limits, holds=held).action == "stay"


def test_burn_adds_each_accounts_rises_over_the_window_from_where_it_began():
    # in use: 80 before the window, then 81 and 82 inside it; the other sat at 97 all along
    rows = {"north": [(82.0, NOW - 1 * H), (80.0, NOW - 5 * H), (81.0, NOW - 2 * H)],
            "south": [(97.0, NOW - 10 * H)]}
    assert ac.burn(rows, NOW) == pytest.approx(2 / 3)
    # a reading taken exactly at the window's start is where the window began
    assert ac.burn({"north": [(80.0, NOW - 3 * H), (83.0, NOW - 1 * H)]}, NOW) == pytest.approx(1.0)
    # a fall is a reset and spends nothing; the rise after it does
    assert ac.burn({"north": [(95.0, NOW - 4 * H), (2.0, NOW - 2 * H), (5.0, NOW - 1 * H)]}, NOW) == pytest.approx(1.0)
    # a reading after now is not part of the window
    assert ac.burn({"north": [(80.0, NOW - 4 * H), (90.0, NOW + 1 * H)]}, NOW) == 0.0
    # an account with nothing that old adds only the rises between its own readings in the window
    rows["east"] = [(10.0, NOW - 2 * H), (13.0, NOW - 1 * H)]
    assert ac.burn(rows, NOW) == pytest.approx(5 / 3)


def test_burn_is_unknown_when_no_account_covers_the_window():
    # one minute short of the window's start is not old enough, and a pace from part of it is a guess
    assert ac.burn({"north": [(80.0, NOW - 3 * H + dt.timedelta(minutes=1)), (82.0, NOW - 1 * H)]}, NOW) is None
    assert ac.burn({}, NOW) is None and ac.burn({"north": []}, NOW) is None


def _week(share: float, resets_in: float) -> dict:
    return {"session": (10.0, NOW + 2 * H), "weekly": (share, NOW + resets_in * H)}


def _wk(share, resets=NOW + 60 * H, session=10.0):
    return {"session": (session, NOW + 3 * H), "weekly": (share, resets)}


def test_level_rises_at_each_point_before_the_last_accounts_own_stop():
    # the other account is past the floor, so only the one in use has room left
    gone = _wk(92.0)
    stops = {"north": {"weekly": 90.0}, "south": {"weekly": 98.0}}
    for share, want in ((64.9, 0), (65.0, 1), (79.9, 1), (80.0, 2), (86.9, 2), (87.0, 3), (95.0, 3)):
        lv = ac.level("north", {"north": _wk(share), "south": gone}, NOW, holds=HOLDS, limits=stops)
        assert lv.level == want, (share, lv)
    for share, want in ((72.9, 0), (73.0, 1), (88.0, 2), (95.0, 3)):
        lv = ac.level("south", {"south": _wk(share), "north": _wk(91.0)}, NOW, holds=HOLDS, limits=stops)
        assert lv.level == want, (share, lv)
    lv = ac.level("north", {"north": _wk(80.0), "south": gone}, NOW, holds=HOLDS, limits=stops)
    assert lv.left == 10.0 and lv.counted == ("north",) and "level 2" in lv.reason


def test_level_adds_the_room_of_an_account_with_no_hold_that_a_switch_at_the_stop_still_reaches():
    stops = {"north": {"weekly": 90.0}, "south": {"weekly": 98.0}}
    # no holds, so south under the floor is switched to at north's stop, and its room counts
    lv = ac.level("north", {"north": _wk(85.0), "south": _wk(85.0)}, NOW, limits=stops)
    assert (lv.level, lv.left, lv.counted) == (1, 18.0, ("north", "south"))
    # near miss: an account at the floor is never switched to, so its room is not counted
    lv = ac.level("north", {"north": _wk(85.0), "south": _wk(90.0)}, NOW, limits=stops)
    assert (lv.level, lv.left, lv.counted) == (2, 5.0, ("north",))
    lv = ac.level("north", {"north": _wk(85.0), "south": _wk(89.9)}, NOW, limits=stops)
    assert lv.left == pytest.approx(13.1) and lv.counted == ("north", "south")


def test_level_counts_the_account_in_use_alone_once_every_other_is_past_its_hold():
    stops = {"north": {"weekly": 98.0}, "south": {"weekly": 90.0}}
    # south is past its hold though under the floor, so it is room kept back and adds nothing
    lv = ac.level("north", {"north": _wk(89.0), "south": _wk(88.0)}, NOW, holds=HOLDS, limits=stops)
    assert (lv.level, lv.left, lv.counted) == (2, 9.0, ("north",))
    lv = ac.level("north", {"north": _wk(95.0), "south": _wk(88.0)}, NOW, holds=HOLDS, limits=stops)
    assert (lv.level, lv.left, lv.counted) == (3, 3.0, ("north",))
    # so the marks fall at the account in use's own stop minus the points, 73, 88 and 95 for a stop of 98
    for share, want in ((72.9, 0), (73.0, 1), (87.9, 1), (88.0, 2), (94.9, 2), (95.0, 3)):
        lv = ac.level("north", {"north": _wk(share), "south": _wk(80.0)}, NOW, holds=HOLDS, limits=stops)
        assert lv.level == want, (share, lv)
    # near miss: south under its hold with its session spent is not moved to, and its weekly room counts
    lv = ac.level("north", {"north": _wk(89.0), "south": _wk(70.0, session=99.0)}, NOW, holds=HOLDS,
                  limits=stops)
    assert (lv.level, lv.left, lv.counted, lv.to) == (0, 29.0, ("north", "south"), None)
    # a hold higher than the floor still stops at the floor, which decide never switches past
    lv = ac.level("north", {"north": _wk(89.0), "south": _wk(90.0)}, NOW, holds={"south": 95.0},
                  limits=stops)
    assert lv.counted == ("north",)


def test_level_is_zero_while_another_account_is_under_its_own_share():
    lv = ac.level("north", {"north": _wk(85.0), "south": _wk(79.9)}, NOW, holds=HOLDS)
    assert (lv.level, lv.to) == (0, "south") and "south has room" in lv.reason
    # an account in use still under its hold is not moved, so its own room is counted
    lv = ac.level("north", {"north": _wk(70.0), "south": _wk(10.0)}, NOW, holds=HOLDS)
    assert (lv.level, lv.to, lv.counted) == (0, None, ("north", "south"))
    # another account whose session limit is spent has no room now, so nothing moves to it
    lv = ac.level("north", {"north": _wk(85.0), "south": _wk(10.0, session=99.0)}, NOW, holds=HOLDS)
    assert (lv.to, lv.counted) == (None, ("north", "south"))
    lv = ac.level("north", {"north": _wk(96.0), "south": _wk(10.0, session=99.0)}, NOW, holds=HOLDS,
                  limits={"north": {"weekly": 98.0}})
    assert (lv.level, lv.left, lv.to) == (0, 90.0, None)   # 2 points on north and 88 on south (stop 98)
    # a weekly reset that has passed empties the other account
    assert ac.level("north", {"north": _wk(85.0), "south": _wk(95.0, NOW - H)}, NOW, holds=HOLDS).level == 0
    # an account in use that is not held is never moved at the hold, so its room is counted instead
    lv = ac.level("north", {"north": _wk(85.0), "south": _wk(10.0)}, NOW, holds={"south": ac.HOLD})
    assert (lv.level, lv.left, lv.to) == (0, 101.0, None)


def test_level_agrees_with_decide_on_when_the_sessions_move_at_the_hold():
    stops = {"north": {"weekly": 98.0}}
    for mine in (70.0, ac.HOLD, 85.0, 96.0):
        for share in (10.0, 79.9, 80.0, 85.0, 89.9, 90.0):
            for session in (5.0, 99.0):
                usages = {"north": _wk(mine), "south": _wk(share, session=session)}
                d = ac.decide("north", usages, NOW, holds=HOLDS, limits=stops)
                want = d.account if d.action == "switch" else None
                got = ac.level("north", usages, NOW, holds=HOLDS, limits=stops).to
                assert got == want, (mine, share, session, d)


def test_level_counts_no_room_on_an_unknown_or_not_yet_account_and_says_so():
    lv = ac.level("north", {"north": _wk(90.0), "south": None}, NOW, holds=HOLDS)
    assert (lv.level, lv.left) == (2, 8.0) and "south not counted, since its usage is unknown" in lv.reason
    lv = ac.level("north", {"north": _wk(90.0), "south": _wk(10.0)}, NOW, holds=HOLDS, not_yet=["south"])
    assert (lv.level, lv.left, lv.counted) == (2, 8.0, ("north",))
    lv = ac.level("north", {"north": None, "south": _wk(10.0)}, NOW, holds=HOLDS)
    assert lv.level is None and "north's weekly usage is unknown" in lv.reason
    assert ac.level("north", {"north": _wk(90.0)}, NOW, points=(50.0, 5.0)).level == 1


def test_pace_holds_only_when_the_room_cannot_cover_the_burn_until_the_next_reset():
    # in use at 80% of a week stopped at 90, four days from its reset; the other at 97% of its 98,
    # nine hours from its reset. With a margin of 5 the room is 5 points (90 - 5 - 80) and 0.
    usages = {"north": _week(80.0, 96), "south": _week(97.0, 9)}
    limits = {"north": {"weekly": 90.0}}
    p = ac.pace(usages, NOW, burn=0.5, limits=limits)
    assert (p.hold, p.room, p.until) == (False, 5.0, NOW + 9 * H)
    assert p.need == pytest.approx(4.5) and "south's weekly reset" in p.reason and "within the room" in p.reason
    assert p.left == {"north": 20.0, "south": 3.0} and p.resets["north"] == NOW + 96 * H
    # the near miss on each side of 5 points over 9 hours (0.5556 an hour)
    assert ac.pace(usages, NOW, burn=0.55, limits=limits).hold is False
    over = ac.pace(usages, NOW, burn=0.56, limits=limits)
    assert over.hold is True and over.need == pytest.approx(5.04) and "more than the room" in over.reason
    # nothing spent holds nothing
    assert ac.pace(usages, NOW, burn=0.0, limits=limits).hold is False


def test_pace_counts_every_account_and_none_the_sessions_cannot_move_to():
    usages = {"north": _week(50.0, 96), "south": _week(40.0, 30)}
    p = ac.pace(usages, NOW, burn=3.0)
    assert p.room == pytest.approx((98 - 5 - 50) + (98 - 5 - 40)) and p.until == NOW + 30 * H
    assert p.hold is False and p.need == pytest.approx(90.0)
    # south refused the sessions, so its room is not theirs now, and 43 points do not last 30 hours at 3
    assert ac.pace(usages, NOW, burn=3.0, not_yet=["south"]).hold is True
    # a reset that has passed empties the share it ended, and the next one ahead is the soonest
    passed = {"north": _week(95.0, -1), "south": _week(40.0, 30)}
    p = ac.pace(passed, NOW, burn=1.0)
    assert p.left["north"] == 100.0 and p.until == NOW + 30 * H


def test_pace_holds_nothing_on_a_guess():
    usages = {"north": _week(80.0, 96), "south": _week(97.0, 9)}
    p = ac.pace(usages, NOW, burn=None)
    assert p.hold is None and "not known" in p.reason
    p = ac.pace({**usages, "south": None}, NOW, burn=1.0)
    assert p.hold is None and "south's weekly usage is unknown" in p.reason
    p = ac.pace({**usages, "south": {"session": (5.0, NOW + H), "weekly": (None, None)}}, NOW, burn=1.0)
    assert p.hold is None
    p = ac.pace({"north": {"weekly": (80.0, None)}}, NOW, burn=1.0)
    assert p.hold is None and "no weekly reset ahead" in p.reason


def _own(fable=None, opus=None, weekly=40.0, resets=NOW + 60 * H, **more):
    u = {"session": (10.0, NOW + 3 * H), "weekly": (weekly, resets), **more}
    if fable is not None:
        u["weekly/fable"] = (fable, resets)
    if opus is not None:
        u["weekly/opus"] = (opus, resets)
    return u


FABLE, OPUS, SONNET = "claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6"
LADDER = [FABLE, OPUS, SONNET]


def test_model_row_is_the_limit_scoped_to_that_model_and_to_nothing_else():
    u = _own(fable=55.0, opus=20.0)
    assert ac.model_row(u, FABLE) == ("weekly/fable", 55.0, NOW + 60 * H)
    assert ac.model_row(u, FABLE + "[1m]") == ("weekly/fable", 55.0, NOW + 60 * H), "a context suffix is the same model"
    assert ac.model_row(u, OPUS) == ("weekly/opus", 20.0, NOW + 60 * H)
    assert ac.model_row(u, SONNET) is None, "another model's row binds nothing"
    # a row named with the version binds it too, and the fullest of several is the one returned
    both = _own(fable=55.0, **{"weekly/fable-5.2": (70.0, NOW + 60 * H)})
    assert ac.model_row(both, FABLE) == ("weekly/fable-5.2", 70.0, NOW + 60 * H)
    assert ac.model_row(_own(**{"weekly/fable-5.1": (70.0, NOW + 60 * H)}), FABLE) is None, "another version is another model"
    # another version stays another model when its numbers are among the model's own, in any place or order
    for name, model in (("weekly/opus-6", OPUS), ("weekly/opus-5", "claude-opus-4-5"),
                        ("weekly/haiku-5", "claude-haiku-4-5"), ("weekly/fable-2.5", FABLE)):
        assert ac.model_row(_own(**{name: (95.0, NOW + 60 * H)}), model) is None, (name, model)
    # and a session stays on a model with room beside such a row, where the row would have moved it away
    beside = _own(opus=20.0, **{"weekly/opus-6": (95.0, NOW + 60 * H)})
    assert ac.model_for([OPUS, SONNET], beside, NOW, current=OPUS).model == OPUS
    # the row of a model's family and first number binds it, since those are its first words
    assert ac.model_row(_own(**{"weekly/opus-5": (70.0, NOW + 60 * H)}), OPUS) == ("weekly/opus-5", 70.0, NOW + 60 * H)
    # near misses: a surface, a scope that names no model, numbers alone, a limit the account does not report
    for name in ("weekly/cowork", "weekly/claude", "weekly/5", "weekly/claude-code"):
        assert ac.model_row(_own(**{name: (99.0, NOW + 60 * H)}), FABLE) is None, name
    assert ac.model_row(_own(**{"weekly/fable": (None, None)}), FABLE) is None
    assert ac.model_row(None, FABLE) is None and ac.model_row({}, FABLE) is None


def test_same_model_reads_an_alias_and_a_suffix_as_the_model_and_a_version_as_another():
    assert ac.same_model("sonnet", SONNET) and ac.same_model(SONNET, "sonnet")
    assert ac.same_model(FABLE + "[1m]", FABLE) and ac.same_model(OPUS, OPUS)
    assert not ac.same_model("claude-opus-5-5", OPUS), "two versions of one family"
    assert not ac.same_model("opus", SONNET) and not ac.same_model(FABLE, OPUS)
    assert not ac.same_model(None, FABLE) and not ac.same_model("", "") and not ac.same_model("claude", FABLE)


def test_model_level_rises_at_each_point_before_the_models_own_stop():
    for share, want, full in ((64.9, 0, False), (65.0, 1, False), (79.9, 1, False), (80.0, 2, False), (86.9, 2, False),
                              (87.0, 3, False), (89.9, 3, False), (90.0, 3, True), (100.0, 3, True)):
        lv = ac.model_level(_own(fable=share), FABLE, NOW)
        assert (lv.level, lv.full) == (want, full), (share, lv)
    lv = ac.model_level(_own(fable=80.0), FABLE, NOW)
    assert (lv.used, lv.left, lv.row, lv.resets) == (80.0, 10.0, "weekly/fable", NOW + 60 * H) and "level 2" in lv.reason
    # the week's own share plays no part: only the model's row is read
    assert ac.model_level(_own(fable=10.0, weekly=97.0), FABLE, NOW).level == 0
    # a stop of the caller's own moves every step with it
    assert [ac.model_level(_own(fable=s), FABLE, NOW, stop=60.0).level for s in (34.9, 35.0, 50.0, 57.0)] == [0, 1, 2, 3]
    assert ac.model_level(_own(fable=60.0), FABLE, NOW, stop=60.0).full


def test_model_level_reads_a_passed_reset_as_empty_and_says_what_it_cannot_know():
    gone = ac.model_level(_own(fable=100.0, resets=NOW - H), FABLE, NOW)
    assert (gone.level, gone.full, gone.used) == (0, False, 0.0), "the reset has passed, so the limit is empty"
    assert ac.model_level(_own(fable=100.0, resets=NOW + H), FABLE, NOW).full, "the near miss: the reset is still ahead"
    none = ac.model_level(_own(opus=99.0), FABLE, NOW)
    assert (none.level, none.full, none.used, none.left, none.row) == (0, False, None, None, None)
    assert "no limit of its own" in none.reason
    for unknown in (None, {}):
        lv = ac.model_level(unknown, FABLE, NOW)
        assert lv.level is None and not lv.full and "unknown" in lv.reason


def test_model_for_is_the_first_model_of_the_ladder_under_its_own_stop():
    c = ac.model_for(LADDER, _own(fable=50.0), NOW)
    assert (c.model, c.passed, c.known) == (FABLE, (), True)
    c = ac.model_for(LADDER, _own(fable=90.0), NOW)
    assert (c.model, c.passed) == (OPUS, (FABLE,)) and "weekly/fable is at 90%" in c.reason
    assert ac.model_for(LADDER, _own(fable=89.9), NOW).model == FABLE, "the near miss: a tenth under the stop"
    c = ac.model_for(LADDER, _own(fable=95.0, opus=92.0), NOW)
    assert (c.model, c.passed) == (SONNET, (FABLE, OPUS)), "a model with no limit of its own always has room"
    # each model's own stop, when the caller names one
    assert ac.model_for(LADDER, _own(fable=70.0), NOW, stops={FABLE: 60.0}).model == OPUS
    assert ac.model_for(LADDER, _own(fable=70.0), NOW, stops={OPUS: 60.0}).model == FABLE


def test_model_for_says_when_no_model_is_left_and_when_it_cannot_tell():
    full = _own(fable=95.0, opus=92.0, **{"weekly/sonnet": (90.0, NOW + 60 * H)})
    c = ac.model_for(LADDER, full, NOW)
    assert (c.model, c.known, c.passed) == (None, True, (FABLE, OPUS, SONNET)) and "every model" in c.reason
    for unknown in (None, {}):
        c = ac.model_for(LADDER, unknown, NOW)
        assert (c.model, c.known) == (None, False), "unknown usage chooses nothing, so nothing moves"
    c = ac.model_for([], _own(fable=10.0), NOW)
    assert c.model is None and "names no model" in c.reason


def test_model_for_goes_back_to_a_model_only_with_room_to_spare_or_after_its_reset():
    # a session that left the first model at its stop stays where it is while that limit is within the margin
    for share, want in ((89.0, OPUS), (85.1, OPUS), (85.0, FABLE), (40.0, FABLE)):
        c = ac.model_for(LADDER, _own(fable=share), NOW, current=OPUS)
        assert c.model == want, (share, c)
    assert "less than 5 points under its stop" in ac.model_for(LADDER, _own(fable=89.0), NOW, current=OPUS).reason
    # the session already on that model is not moved off it under the stop, and one on no ladder model has no margin
    assert ac.model_for(LADDER, _own(fable=89.0), NOW, current=FABLE).model == FABLE
    assert ac.model_for(LADDER, _own(fable=89.0), NOW, current="claude-haiku-5-5").model == FABLE
    assert ac.model_for(LADDER, _own(fable=89.0), NOW).model == FABLE
    # an alias or a suffix on the current model is that model
    assert ac.model_for(LADDER, _own(fable=89.0), NOW, current="opus").model == OPUS
    assert ac.model_for(LADDER, _own(fable=89.0), NOW, current=OPUS + "[1m]").model == OPUS
    # after the limit's reset the session goes back, whatever the last reading said
    assert ac.model_for(LADDER, _own(fable=100.0, resets=NOW - H), NOW, current=OPUS).model == FABLE
    assert ac.model_for(LADDER, _own(fable=100.0, resets=NOW + H), NOW, current=OPUS).model == OPUS
    # two steps down: back to the middle model while the first is still full
    c = ac.model_for(LADDER, _own(fable=95.0, opus=50.0), NOW, current=SONNET)
    assert (c.model, c.passed) == (OPUS, (FABLE,))
    assert ac.model_for(LADDER, _own(fable=95.0, opus=88.0), NOW, current=SONNET).model == SONNET
    # a margin of the caller's own
    assert ac.model_for(LADDER, _own(fable=89.0), NOW, current=OPUS, back=0.0).model == FABLE


# when the sessions move next: `decide` asked at each moment where its answer can change
RULE = {"limits": {"north": {"weekly": 90.0}}, "holds": {"north": 80.0, "south": 80.0}}
SOON, LATER = NOW + 43 * H, NOW + 145 * H
MINUTE = dt.timedelta(minutes=1)


def week(share, resets, session=None):
    return {"session": session or (None, None), "weekly": (share, resets)}


def test_next_switch_is_the_reset_at_which_decide_says_switch_and_not_a_minute_before():
    usages = {"north": week(89, LATER), "south": week(99, SOON)}
    assert ac.decide("north", usages, SOON - MINUTE, **RULE).action == "stay"
    assert ac.decide("north", usages, SOON, **RULE).account == "south"
    for now in (NOW, SOON - MINUTE):
        assert ac.next_switch("north", usages, now, settings=RULE) == ac.NextSwitch(SOON, "south")
    # from its reset on the reading of the other account is from the week before, so it names nothing
    assert ac.next_switch("north", usages, SOON, settings=RULE) is None


def test_next_switch_names_nothing_when_the_account_in_use_resets_first():
    assert ac.next_switch("north", {"north": week(89, SOON), "south": week(99, LATER)}, NOW, settings=RULE) is None
    assert ac.next_switch("north", {"north": week(89, SOON), "south": week(99, SOON)}, NOW, settings=RULE) is None
    just = {"north": week(89, SOON), "south": week(99, SOON - MINUTE)}
    assert ac.next_switch("north", just, NOW, settings=RULE) == ac.NextSwitch(SOON - MINUTE, "south")


def test_next_switch_with_room_on_both_waits_for_the_pace_and_says_that_it_is_an_estimate():
    usages = {"north": week(40, LATER), "south": week(20, LATER)}
    assert ac.next_switch("north", usages, NOW, settings=RULE) is None              # standing still, it stays
    assert ac.next_switch("north", usages, NOW, burn=0, settings=RULE) is None
    assert ac.next_switch("north", usages, NOW, burn=4, settings=RULE) == ac.NextSwitch(NOW + 10 * H, "south", True)
    # 40 points at a quarter of a point an hour take longer than the week lasts
    assert ac.next_switch("north", usages, NOW, burn=0.25, settings=RULE) is None
    # the other account is full until its own reset, and by then the one in use is past its hold
    usages["south"] = week(99, SOON)
    assert ac.next_switch("north", usages, NOW, burn=4, settings=RULE) == ac.NextSwitch(SOON, "south", True)
    # with no hold only the stop counts, and then an account over the hold still takes the sessions
    assert ac.next_switch("north", {"north": week(80, LATER), "south": week(85, LATER)}, NOW, burn=2,
                          settings={"limits": RULE["limits"]}) == ac.NextSwitch(NOW + 5 * H, "south", True)


def test_next_switch_makes_no_time_from_what_is_unknown_or_from_a_week_that_has_passed():
    held = week(89, LATER)
    for other in (None, {}, week(99, NOW - MINUTE), week(99, None)):
        assert ac.next_switch("north", {"north": held, "south": other}, NOW, burn=4, settings=RULE) is None
    for mine in (None, week(None, LATER), week(89, None), week(89, NOW)):
        assert ac.next_switch("north", {"north": mine, "south": week(99, SOON)}, NOW, burn=4, settings=RULE) is None


def test_next_switch_says_nothing_of_a_switch_that_is_due_now():
    usages = {"north": week(89, LATER), "south": week(10, SOON)}
    assert ac.decide("north", usages, NOW, **RULE).action == "switch"
    assert ac.next_switch("north", usages, NOW, burn=4, settings=RULE) is None


def test_next_switch_counts_the_session_reset_of_the_account_in_use():
    # its session limit is full and opens in half an hour, so decide waits for that and switches there, past its hold
    half, usages = NOW + 30 * MINUTE, {"north": week(88, LATER), "south": week(32, SOON)}
    usages["north"]["session"] = (100.0, half)
    assert ac.decide("north", usages, NOW, **RULE).action == "pause"
    assert ac.decide("north", usages, half, **RULE).account == "south"
    assert ac.next_switch("north", usages, NOW, settings=RULE) == ac.NextSwitch(half, "south")
    # the near miss: under its hold it goes on by itself once the session opens
    usages["north"]["weekly"] = (79.0, LATER)
    assert ac.next_switch("north", usages, NOW, settings=RULE) is None


def test_next_switch_counts_a_session_reset_and_an_account_not_to_be_used_yet():
    full = week(10, LATER, session=(100, NOW + 2 * H))
    usages = {"north": week(89, LATER), "south": full}
    assert ac.next_switch("north", usages, NOW, settings=RULE) == ac.NextSwitch(NOW + 2 * H, "south")
    # one that refused the sessions is no target now, and its own reset ends that
    usages["south"] = week(10, SOON)
    assert ac.next_switch("north", usages, NOW, not_yet=["south"], settings=RULE) == ac.NextSwitch(SOON, "south")


def test_next_switch_follows_settings_that_change_at_a_known_time():
    usages = {"north": week(92, LATER), "south": week(95, LATER + 9 * H)}
    ends = NOW + 6 * H
    wide = {"limits": {"north": {"weekly": 98.0}}, "holds": {"north": 98.0, "south": 98.0}, "floor": 98.0}

    def at(moment):
        return wide if moment < ends else RULE | {"floor": 98.0, "holds": {"north": 80.0, "south": 98.0}}
    assert ac.next_switch("north", usages, NOW, settings=at) is None                # nobody named the change
    assert ac.next_switch("north", usages, NOW, settings=at, moments=[ends]) == ac.NextSwitch(ends, "south")
